import functools
import json
import math
import os
import shutil
import socket
import subprocess
import threading
import time
import traceback
from datetime import datetime, timezone
from typing import Any

from dotenv import load_dotenv
from rq import Retry, get_current_job

from cluster_config import (
    REDIS_URL,
    RQ_YOUTUBE_QUEUE_NAME,
    RQ_TELEGRAM_QUEUE_NAME,
    RQ_TRANSCRIPT_QUEUE_NAME,
    SHARED_STORAGE_ROOT,
    TASK_HEARTBEAT_SECONDS,
    TASKS_ROOT,
    TRANSCRIPTION_CHUNK_RETRIES,
    TRANSCRIPTION_CHUNK_RETRY_DELAY_SECONDS,
    TRANSCRIPTION_CHUNK_SECONDS,
    TRANSCRIPTION_DISTRIBUTED_ENABLED,
    TRANSCRIPTION_MIN_DISTRIBUTED_SECONDS,
)
from asr_routing import DEFAULT_WHISPER_MODEL, asr_engine_for_language, normalize_language
from media_urls import is_youtube_url
from downloader import detect_language, download_media, get_media_duration, transcribe_with_whisper
from task_store import TaskStore
import url_guard
import youtube_egress

load_dotenv()

store = TaskStore()
_redis_target = __import__("urllib.parse").parse.urlparse(REDIS_URL)
url_guard.install([(_redis_target.hostname, _redis_target.port or 6379)])
# Shown in task logs and the per-chunk progress UI.
NODE_NAME = os.getenv("NODE_DISPLAY_NAME", "").strip() or socket.gethostname()
TERMINAL_TASK_STATUSES = {"cancelled", "failed", "completed"}
# The default lives on the shared volume, so every worker writes to one log
# regardless of the node that processed the download. An explicit environment
# variable may still override the location.
DOWNLOAD_LINKS_LOG_PATH = os.path.abspath(
    os.getenv("DOWNLOAD_LINKS_LOG_PATH", os.path.join(SHARED_STORAGE_ROOT, "download_links.log"))
)


def log_event(task_id: str, message: str) -> None:
    line = f"[{task_id}] {message}"
    print(line, flush=True)
    store.append_log(task_id, line)


def with_task_heartbeat(func):
    """Refresh the task while the RQ job runs.

    The thread lives inside the job process, so a crashed or killed worker
    still stops heartbeating and the API watchdog marks the task failed.
    """

    @functools.wraps(func)
    def wrapper(task_id: str, *args, **kwargs):
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(TASK_HEARTBEAT_SECONDS):
                try:
                    store.touch_task(task_id)
                except Exception as exc:
                    print(f"[{task_id}] heartbeat failed: {exc}", flush=True)

        thread = threading.Thread(target=beat, daemon=True, name=f"heartbeat-{task_id}")
        thread.start()
        try:
            return func(task_id, *args, **kwargs)
        finally:
            stop.set()
            thread.join(timeout=5)

    return wrapper


def current_job_retries_left() -> int:
    job = get_current_job()
    return int(getattr(job, "retries_left", None) or 0) if job else 0


def log_download_link(url: str, file_path: str) -> bool:
    """Append the source URL and the resulting file name to the download log."""
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    filename = os.path.basename(file_path)
    try:
        with open(DOWNLOAD_LINKS_LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(f"{timestamp}\t{filename}\t{url}\n")
        return True
    except OSError as exc:
        print(f"Failed to write download links log {DOWNLOAD_LINKS_LOG_PATH}: {exc}", flush=True)
        return False


def format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def friendly_status(task: dict, raw_msg: str) -> str:
    is_ru = bool(task.get("is_russian"))
    if "[Speakers]" in raw_msg:
        return "Разделение по говорящим..." if is_ru else "Separating speakers..."
    if "Detecting language" in raw_msg:
        return "Определение языка..." if is_ru else "Detecting language..."
    if "Initializing" in raw_msg or "Whisper AI" in raw_msg:
        return "Инициализация ИИ..." if is_ru else "Initializing AI..."
    if "Transcribing" in raw_msg:
        return "Распознавание текста..." if is_ru else "Transcribing text..."
    if "Transcription complete" in raw_msg:
        return "Завершено" if is_ru else "Complete"
    if "[download]" in raw_msg:
        return "Загрузка медиа..." if is_ru else "Downloading media..."
    if "[ffmpeg]" in raw_msg or "[ExtractAudio]" in raw_msg or "audio file" in raw_msg:
        return "Подготовка аудио..." if is_ru else "Preparing audio..."
    return raw_msg


def should_distribute(duration: float) -> bool:
    return (
        TRANSCRIPTION_DISTRIBUTED_ENABLED
        and duration >= TRANSCRIPTION_MIN_DISTRIBUTED_SECONDS
        and TRANSCRIPTION_CHUNK_SECONDS > 0
    )


def live_transcription_workers() -> int:
    """How many live workers consume the transcript queue right now."""
    from rq import Worker

    try:
        return sum(
            1
            for worker in Worker.all(connection=store.rq_redis)
            if RQ_TRANSCRIPT_QUEUE_NAME in worker.queue_names()
        )
    except Exception:
        return 0


def adaptive_chunk_seconds(
    total_duration: float, workers: int, configured: int = TRANSCRIPTION_CHUNK_SECONDS
) -> int:
    """Chunk length that spreads one task over the live transcription workers.

    A fixed 10-minute target leaves most of the cluster idle on long audio, so
    aim at duration / workers while keeping at least a minute per chunk and
    never exceeding the configured target.
    """
    if configured <= 0 or workers <= 1 or total_duration <= 0:
        return configured
    return max(60, min(configured, -(-int(total_duration) // workers)))


def task_chunks_dir(task_id: str) -> str:
    return os.path.join(TASKS_ROOT, task_id, "chunks")


def task_parts_dir(task_id: str) -> str:
    return os.path.join(TASKS_ROOT, task_id, "parts")


def distributed_output_path(task_id: str, file_path: str) -> str:
    base_name = os.path.splitext(os.path.basename(file_path))[0]
    return os.path.join(TASKS_ROOT, task_id, f"{base_name}_transcript.txt")


def get_task_status(task_id: str) -> str:
    task = store.get_task(task_id) or {}
    return str(task.get("status") or "")


def is_task_terminal(task_id: str) -> bool:
    return get_task_status(task_id) in TERMINAL_TASK_STATUSES


def update_distributed_progress(task_id: str) -> None:
    if is_task_terminal(task_id):
        return
    summary = store.summarize_chunks(task_id)
    if summary["count"] <= 0:
        return
    status = (
        f"Distributed transcription: {summary['completed']}/{summary['count']} chunks complete, "
        f"{summary['processing']} processing, {summary['queued']} queued"
    )
    store.update_task(
        task_id,
        progress=summary["progress"],
        chunk_summary=summary,
        current_status=status,
    )


def update_from_callback(task_id: str, info: dict) -> None:
    task = store.get_task(task_id) or {}
    if info["type"] == "progress":
        store.set_progress(task_id, info.get("percentage", 0), info)
    elif info["type"] == "status":
        raw_msg = info["msg"]
        store.append_log(task_id, raw_msg)
        store.update_task(task_id, current_status=friendly_status(task, raw_msg))


def update_chunk_from_callback(task_id: str, chunk_id: str, info: dict) -> None:
    task = store.get_task(task_id) or {}
    chunk = store.get_chunk(task_id, chunk_id) or {}
    prefix = f"[chunk {chunk.get('index', '?')}]"
    if info["type"] == "progress":
        percentage = round(float(info.get("percentage", 0)), 2)
        store.update_chunk(task_id, chunk_id, progress=percentage, details=info)
        update_distributed_progress(task_id)
    elif info["type"] == "status":
        raw_msg = info["msg"]
        store.append_log(task_id, f"{prefix} {raw_msg}")
        store.update_chunk(task_id, chunk_id, last_status=raw_msg)
        store.update_task(task_id, current_status=friendly_status(task, raw_msg))


def check_cancel(task_id: str) -> bool:
    status = get_task_status(task_id)
    cancelled = status == "cancelled" or store.is_cancelled(task_id)
    if cancelled:
        log_event(task_id, f"Cancellation signal received by worker. status={status}")
    return cancelled


def ensure_active_marker(task_dir: str) -> str:
    active_marker = os.path.join(task_dir, ".active")
    with open(active_marker, "w", encoding="utf-8") as handle:
        handle.write("active")
    return active_marker


def remove_active_marker(active_marker: str) -> None:
    try:
        if os.path.exists(active_marker):
            os.remove(active_marker)
    except Exception:
        pass


def enqueue_telegram_publication(task_id: str, file_path: str) -> None:
    job = store.enqueue(
        "worker.publish_telegram_video",
        task_id,
        file_path,
        queue_name=RQ_TELEGRAM_QUEUE_NAME,
    )
    store.update_task(task_id, telegram_status="queued", telegram_job_id=job.id, telegram_queue_name=job.origin)
    log_event(task_id, f"Telegram publication queued rq_job_id={job.id} queue={job.origin}")


class _TelegramUploadCancelled(Exception):
    pass


def publish_telegram_video(task_id: str, file_path: str) -> None:
    """Send a completed PornHub download on the dedicated Telegram worker."""
    task = store.get_task(task_id)
    active_marker = os.path.join(TASKS_ROOT, task_id, ".active")
    if not task:
        raise RuntimeError(f"Task not found: {task_id}")
    if task.get("status") == "cancelled" or store.is_cancelled(task_id):
        store.update_task(task_id, telegram_status="cancelled", telegram_details={})
        log_event(task_id, "Telegram publication skipped because the task was cancelled")
        remove_active_marker(active_marker)
        return
    is_russian = bool(task.get("is_russian"))
    store.update_task(
        task_id,
        telegram_status="processing",
        telegram_progress=0,
        telegram_details={},
        telegram_worker_node=NODE_NAME,
        current_status="Подготовка видео для Telegram..." if is_russian else "Preparing video for Telegram...",
    )
    log_event(task_id, f"Telegram publication started worker_node={NODE_NAME} file={file_path}")
    upload_started_at: float | None = None
    last_update = 0.0
    last_pct = -1

    def on_progress(sent_bytes: int, total_bytes: int) -> None:
        nonlocal upload_started_at, last_update, last_pct
        if store.is_cancelled(task_id):
            raise _TelegramUploadCancelled()
        total = max(1, int(total_bytes or 0))
        sent = max(0, min(int(sent_bytes or 0), total))
        now = time.monotonic()
        if upload_started_at is None:
            upload_started_at = now
            if sent <= 0:
                return
        pct = round((sent / total) * 100.0, 1)
        if sent < total and (now - last_update) < 0.8 and (int(pct) - last_pct) < 2:
            return
        last_update = now
        last_pct = int(pct)
        elapsed = max(0.1, now - upload_started_at)
        sent_mb = sent / (1024 * 1024)
        total_mb = total / (1024 * 1024)
        speed_mb = sent_mb / elapsed
        status_text = (
            f"Отправка в Telegram: {int(round(pct))}% ({sent_mb:.1f} / {total_mb:.1f} МБ · {speed_mb:.1f} МБ/с)"
            if is_russian
            else f"Sending to Telegram: {int(round(pct))}% ({sent_mb:.1f} / {total_mb:.1f} MB · {speed_mb:.1f} MB/s)"
        )
        store.update_task(
            task_id,
            telegram_progress=pct,
            telegram_details={
                "speed": f"{speed_mb:.1f} MB/s",
                "downloaded": f"{sent_mb:.1f} MB",
                "total": f"{total_mb:.1f} MB",
            },
            current_status=status_text,
        )

    try:
        from telegram_sender import publish_video

        message_id = publish_video(
            file_path,
            progress_callback=on_progress,
            log_callback=lambda msg: log_event(task_id, msg),
        )
        store.update_task(
            task_id,
            telegram_status="completed",
            telegram_progress=100,
            telegram_details={},
            telegram_message_id=message_id,
            telegram_error=None,
            current_status="Видео отправлено в Telegram" if is_russian else "Video sent to Telegram",
        )
        log_event(task_id, f"Telegram publication completed message_id={message_id}")
    except _TelegramUploadCancelled:
        store.update_task(task_id, telegram_status="cancelled", telegram_details={})
        log_event(task_id, "Telegram publication cancelled during upload")
    except Exception as exc:
        store.update_task(task_id, telegram_status="failed", telegram_error=str(exc), telegram_details={})
        log_event(task_id, f"Telegram publication failed: {exc}")
        log_event(task_id, traceback.format_exc())
    finally:
        remove_active_marker(active_marker)


def write_final_transcript(output_path: str, segments: list[dict[str, Any]], structured: bool) -> None:
    """Plain transcript in paragraphs (one timestamp per paragraph when structured)."""
    from diarization import build_plain_paragraphs

    with open(output_path, "w", encoding="utf-8") as handle:
        handle.write(build_plain_paragraphs(segments, structured))


def remarks_enabled(task: dict) -> bool:
    return bool(task.get("diarize")) and bool(task.get("remarks"))


def speaker_settings(task: dict) -> tuple[bool, int | None]:
    raw = str(task.get("num_speakers") or "").strip()
    return bool(task.get("diarize")), (int(raw) if raw.isdigit() and int(raw) > 0 else None)


def chunk_embeddings_path(chunk: dict) -> str:
    return str(chunk["segments_path"]).replace(".segments.json", ".speakers.npz")


def write_speaker_transcript(task_id: str, task: dict, output_path: str, segments: list[dict[str, Any]], sources: list, structured: bool) -> None:
    """Write the speaker-labelled transcript, or a plain one if that fails."""
    _, num_speakers = speaker_settings(task)
    store.update_task(task_id, current_status=friendly_status(task, "[Speakers]"))
    try:
        from diarization import diarize_transcript

        speakers = diarize_transcript(segments, sources, output_path, structured, num_speakers,
                                      russian=bool(task.get("is_russian")), remarks=remarks_enabled(task))
    except Exception as exc:
        log_event(task_id, f"speaker separation failed, writing plain transcript: {exc}")
        log_event(task_id, traceback.format_exc())
        write_final_transcript(output_path, segments, structured)
        return
    # Renaming always starts from this copy, so names can be changed again.
    raw_path = os.path.join(os.path.dirname(output_path), ".speakers_raw.txt")
    shutil.copyfile(output_path, raw_path)
    suggestions = []
    try:
        from speaker_names import suggest_names

        with open(output_path, "r", encoding="utf-8") as handle:
            suggestions = suggest_names(handle.read())
    except Exception as exc:
        log_event(task_id, f"speaker name suggestions failed: {exc}")
    store.update_task(task_id, speakers=speakers, speaker_raw_path=raw_path, speaker_suggestions=suggestions)
    log_event(task_id, "speakers " + ", ".join(f"{s['label']} {s['share']}%" for s in speakers))
    if suggestions:
        log_event(task_id, "speaker names from the text: " + ", ".join(f"{s['id']}={s['name']}" for s in suggestions))


def split_audio_into_chunks(task_id: str, source_path: str, total_duration: float) -> list[dict[str, Any]]:
    chunks_dir = task_chunks_dir(task_id)
    parts_dir = task_parts_dir(task_id)
    os.makedirs(chunks_dir, exist_ok=True)
    os.makedirs(parts_dir, exist_ok=True)
    workers = live_transcription_workers()
    chunk_seconds = adaptive_chunk_seconds(total_duration, workers)
    log_event(task_id, f"split_audio chunk_seconds={chunk_seconds} live_workers={workers}")
    pattern = os.path.join(chunks_dir, "chunk_%03d.wav")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        source_path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "segment",
        "-segment_time",
        str(chunk_seconds),
        "-c:a",
        "pcm_s16le",
        pattern,
    ]
    log_event(task_id, f"split_audio ffmpeg_cmd={' '.join(cmd)}")
    expected_parts = max(1, math.ceil(total_duration / chunk_seconds)) if chunk_seconds else 1
    log_event(task_id, f"split_audio started: cutting the recording into about {expected_parts} parts")
    store.update_task(task_id, current_status=f"Splitting audio into parts... 0/{expected_parts}")
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stop = threading.Event()

    def watch_parts():
        last = -1
        while not stop.wait(5):
            try:
                done = sum(1 for name in os.listdir(chunks_dir) if name.lower().endswith(".wav"))
            except OSError:
                done = 0
            if done != last:
                last = done
                message = f"Splitting audio into parts... {done}/{expected_parts}"
                log_event(task_id, message)
                store.update_task(task_id, current_status=message)

    watcher = threading.Thread(target=watch_parts, daemon=True)
    watcher.start()
    try:
        stdout, stderr = process.communicate()
    finally:
        stop.set()
    if process.returncode != 0:
        raise RuntimeError(f"ffmpeg split failed: {(stderr or stdout or '').strip()}")
    log_event(task_id, f"split_audio completed stdout_len={len(stdout or '')} stderr_len={len(stderr or '')}")

    chunk_files = sorted(
        os.path.join(chunks_dir, name)
        for name in os.listdir(chunks_dir)
        if name.lower().endswith(".wav")
    )
    if not chunk_files:
        raise RuntimeError("ffmpeg split produced no chunks")

    chunks: list[dict[str, Any]] = []
    offset = 0.0
    for index, chunk_path in enumerate(chunk_files):
        duration = get_media_duration(chunk_path)
        if duration <= 0:
            duration = max(0.0, min(float(chunk_seconds), total_duration - offset))
        chunk_id = f"chunk-{index:03d}"
        chunk_meta = {
            "chunk_id": chunk_id,
            "index": index,
            "path": chunk_path,
            "duration": duration,
            "offset": offset,
            "status": "queued",
            "progress": 0.0,
            "worker_node": None,
            "segments_path": os.path.join(parts_dir, f"{chunk_id}.segments.json"),
            "transcript_path": os.path.join(parts_dir, f"{chunk_id}.txt"),
        }
        chunks.append(chunk_meta)
        log_event(task_id, f"prepared {chunk_id} offset={offset:.2f}s duration={duration:.2f}s path={chunk_path}")
        offset += duration
    return chunks


def resolve_task_language(task_id: str, file_path: str) -> str:
    """Return the task's language, detecting it once per task when it is "auto".

    Detection runs on the whole source before it is split, so every chunk of a
    distributed job uses the same language and the same engine.
    """
    task = store.get_task(task_id) or {}
    language = normalize_language(task.get("language"))
    if language == "auto":
        detected = normalize_language(task.get("detected_language"))
        if detected == "auto":
            def report(message: str) -> None:
                store.append_log(task_id, message)
                store.update_task(task_id, current_status=message)

            store.update_task(task_id, current_status=friendly_status(task, "Detecting language"))
            try:
                detected, probability, candidates = detect_language(file_path, progress=report)
                top = ", ".join(f"{code} {prob:.2f}" for code, prob in candidates)
                log_event(task_id, f"detected language={detected} probability={probability:.2f} candidates=[{top}]")
                store.update_task(task_id, detected_language=detected, detected_language_probability=round(probability, 2))
            except Exception as exc:
                log_event(task_id, f"language detection failed, Whisper will detect per segment: {exc}")
                detected = "auto"
        language = detected
    engine = asr_engine_for_language(language)
    store.update_task(task_id, asr_engine=engine, asr_language=language)
    log_event(task_id, f"asr routing language={language} engine={engine}")
    return language


def run_single_transcription(task_id: str, file_path: str, structured: bool, model_size: str, server_only: bool) -> str:
    duration = get_media_duration(file_path)
    store.update_task(task_id, total_duration=duration, processing_mode="single")
    language = resolve_task_language(task_id, file_path)
    transcript_path = distributed_output_path(task_id, file_path)
    log_event(task_id, f"single_transcription duration={duration}s transcript_path={transcript_path}")
    task = store.get_task(task_id) or {}
    diarize, _ = speaker_settings(task)
    embeddings_path = os.path.join(os.path.dirname(transcript_path), ".speakers.npz") if diarize else None
    segments = transcribe_with_whisper(
        audio_path=file_path,
        output_path=transcript_path,
        structured=structured,
        model_size=model_size,
        total_duration=duration,
        progress_callback=lambda info: update_from_callback(task_id, info),
        check_cancel=lambda: check_cancel(task_id),
        language=language,
        return_segments=True,
        diarize=diarize,
        embeddings_path=embeddings_path,
        tone=remarks_enabled(task),
    )
    if diarize:
        write_speaker_transcript(task_id, task, transcript_path, segments, [(0.0, embeddings_path)], structured)
    else:
        # The streaming output has one line per recognised phrase; rewrite it
        # as paragraphs.
        write_final_transcript(transcript_path, segments, structured)
    final_path = transcript_path
    if server_only:
        server_path = os.path.join(os.path.dirname(transcript_path), "[SERVER] " + os.path.basename(transcript_path))
        os.replace(transcript_path, server_path)
        final_path = server_path
    return final_path


def enqueue_distributed_transcription(task_id: str, file_path: str, structured: bool, model_size: str, server_only: bool) -> None:
    total_duration = get_media_duration(file_path)
    output_path = distributed_output_path(task_id, file_path)
    store.update_task(
        task_id,
        total_duration=total_duration,
        processing_mode="distributed",
        distributed_output_path=output_path,
        source_file=file_path,
        structured=structured,
        model_size=model_size,
        server_only=server_only,
    )
    log_event(task_id, f"distributed_transcription duration={total_duration:.2f}s chunk_target={TRANSCRIPTION_CHUNK_SECONDS}")
    resolve_task_language(task_id, file_path)
    chunks = split_audio_into_chunks(task_id, file_path, total_duration)
    store.save_chunks(task_id, chunks)
    store.update_task(task_id, total_chunks=len(chunks))
    update_distributed_progress(task_id)
    for chunk in chunks:
        job = store.enqueue(
            "worker.process_transcription_chunk",
            task_id,
            chunk["chunk_id"],
            queue_name=RQ_TRANSCRIPT_QUEUE_NAME,
            # No retry interval: interval-based retries become "scheduled" RQ
            # jobs that only run on workers started with --with-scheduler.
            # The back-off sleep happens in the failing job instead.
            retry=Retry(max=TRANSCRIPTION_CHUNK_RETRIES) if TRANSCRIPTION_CHUNK_RETRIES > 0 else None,
        )
        store.update_chunk(task_id, chunk["chunk_id"], rq_job_id=job.id, queue_name=job.origin)
        log_event(task_id, f"enqueued {chunk['chunk_id']} rq_job_id={job.id} queue={job.origin}")
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
            log_event(task_id, f"deleted source file after chunk split path={file_path}")
    except Exception as exc:
        log_event(task_id, f"warning failed to delete source file path={file_path}: {exc}")


def finalize_distributed_transcription(task_id: str) -> None:
    task = store.get_task(task_id)
    if not task:
        return
    if str(task.get("status") or "") in TERMINAL_TASK_STATUSES:
        return
    chunks = task.get("chunks", [])
    if not chunks:
        return
    if any(chunk.get("status") == "failed" for chunk in chunks):
        failed_chunks = [chunk["chunk_id"] for chunk in chunks if chunk.get("status") == "failed"]
        raise RuntimeError(f"Chunk transcription failed: {', '.join(failed_chunks)}")
    if any(chunk.get("status") != "completed" for chunk in chunks):
        return

    all_segments: list[dict[str, Any]] = []
    for chunk in chunks:
        segments_path = chunk.get("segments_path")
        if not segments_path or not os.path.exists(segments_path):
            raise RuntimeError(f"Missing segments file for {chunk.get('chunk_id')}")
        with open(segments_path, "r", encoding="utf-8") as handle:
            rel_segments = json.load(handle)
        offset = float(chunk.get("offset", 0) or 0)
        for segment in rel_segments:
            entry = {
                "start": offset + float(segment.get("start", 0) or 0),
                "end": offset + float(segment.get("end", 0) or 0),
                "text": str(segment.get("text", "")).strip(),
            }
            if segment.get("words"):
                entry["words"] = [{"t": offset + float(w["t"]), "w": w["w"]} for w in segment["words"]]
            if segment.get("tone"):
                entry["tone"] = segment["tone"]
            all_segments.append(entry)

    output_path = str(task.get("distributed_output_path") or distributed_output_path(task_id, str(task.get("source_file") or "result")))
    if task.get("diarize"):
        sources = [(float(chunk.get("offset", 0) or 0), chunk_embeddings_path(chunk)) for chunk in chunks]
        write_speaker_transcript(task_id, task, output_path, all_segments, sources, bool(task.get("structured", True)))
    else:
        write_final_transcript(output_path, all_segments, bool(task.get("structured", True)))
    final_path = output_path
    if task.get("server_only"):
        server_path = os.path.join(os.path.dirname(output_path), "[SERVER] " + os.path.basename(output_path))
        os.replace(output_path, server_path)
        final_path = server_path
    store.set_status(task_id, "completed", filename=final_path, progress=100, error=None, current_status="Transcription complete.")
    log_event(task_id, f"distributed completed filename={final_path} segments={len(all_segments)}")
    remove_active_marker(os.path.join(TASKS_ROOT, task_id, ".active"))


def try_finalize_distributed_transcription(task_id: str) -> None:
    """Finalize once all chunks are done, re-checking once after releasing the lock.

    Without the re-check, two final chunks completing simultaneously can race:
    the lock holder sees one chunk still processing and exits, while the second
    chunk fails to acquire the lock and also exits, leaving the task stuck.
    """
    for _ in range(2):
        if not store.acquire_lock(task_id, "finalize"):
            return
        try:
            finalize_distributed_transcription(task_id)
        finally:
            store.release_lock(task_id, "finalize")
        task = store.get_task(task_id)
        if not task or str(task.get("status") or "") in TERMINAL_TASK_STATUSES:
            return
        chunks = task.get("chunks") or []
        if not chunks or any(chunk.get("status") != "completed" for chunk in chunks):
            return


@with_task_heartbeat
def process_uploaded_transcription(task_id: str, file_path: str, structured: bool = True, model_size: str = DEFAULT_WHISPER_MODEL, server_only: bool = False) -> None:
    store.set_status(task_id, "processing", worker_node=NODE_NAME)
    log_event(task_id, f"process_uploaded_transcription worker_node={NODE_NAME} file_path={file_path}")
    task_dir = os.path.dirname(file_path)
    active_marker = ensure_active_marker(task_dir)
    try:
        duration = get_media_duration(file_path)
        store.update_task(task_id, total_duration=duration)
        if should_distribute(duration):
            enqueue_distributed_transcription(task_id, file_path, structured, model_size, server_only)
            log_event(task_id, f"task switched to distributed mode chunks_dir={task_chunks_dir(task_id)}")
            return
        final_path = run_single_transcription(task_id, file_path, structured, model_size, server_only)
        remove_active_marker(active_marker)
        if os.path.exists(file_path):
            os.remove(file_path)
        store.set_status(task_id, "completed", filename=final_path, progress=100, server_only=server_only, error=None)
        log_event(task_id, f"completed filename={final_path}")
    except Exception as exc:
        store.set_status(task_id, "failed", error=str(exc))
        log_event(task_id, f"failed: {exc}")
        log_event(task_id, traceback.format_exc())
        remove_active_marker(active_marker)


def process_uploaded_video(task_id: str, file_path: str, server_only: bool = True) -> None:
    """Publish a browser-uploaded video to Telegram without re-encoding it."""
    store.set_status(task_id, "processing", worker_node=NODE_NAME)
    task_dir = os.path.dirname(file_path)
    active_marker = ensure_active_marker(task_dir)
    log_event(task_id, f"process_uploaded_video worker_node={NODE_NAME} file_path={file_path}")
    try:
        if not os.path.isfile(file_path):
            raise RuntimeError("Uploaded video file is missing")
        store.set_status(
            task_id,
            "completed",
            filename=file_path,
            progress=100,
            server_only=server_only,
            error=None,
            current_status="Video uploaded. Sending to Telegram...",
        )
        enqueue_telegram_publication(task_id, file_path)
        log_event(task_id, f"uploaded video ready for Telegram publication filename={file_path}")
    except Exception as exc:
        store.set_status(task_id, "failed", error=str(exc))
        log_event(task_id, f"uploaded video failed: {exc}")
        log_event(task_id, traceback.format_exc())
        remove_active_marker(active_marker)


@with_task_heartbeat
def process_transcription_chunk(task_id: str, chunk_id: str) -> None:
    chunk = store.get_chunk(task_id, chunk_id)
    if not chunk:
        raise RuntimeError(f"Chunk not found: {chunk_id}")
    task_status = get_task_status(task_id)
    if task_status == "cancelled":
        store.update_chunk(task_id, chunk_id, status="cancelled", last_status="Skipped because parent task is cancelled.", worker_node=NODE_NAME)
        log_event(task_id, f"chunk skipped chunk_id={chunk_id}: parent task cancelled")
        return
    if task_status == "failed":
        store.update_chunk(task_id, chunk_id, status="failed", error="Skipped because parent task already failed.", last_status="Parent task already failed.", worker_node=NODE_NAME)
        log_event(task_id, f"chunk skipped chunk_id={chunk_id}: parent task already failed")
        return
    if task_status == "completed":
        store.update_chunk(task_id, chunk_id, status="completed", last_status="Skipped because parent task already completed.", worker_node=NODE_NAME)
        log_event(task_id, f"chunk skipped chunk_id={chunk_id}: parent task already completed")
        return
    store.update_chunk(task_id, chunk_id, status="processing", progress=0.0, worker_node=NODE_NAME)
    update_distributed_progress(task_id)
    log_event(task_id, f"process_transcription_chunk chunk_id={chunk_id} worker_node={NODE_NAME} path={chunk.get('path')}")
    parent_task = store.get_task(task_id) or {}
    try:
        segments = transcribe_with_whisper(
            audio_path=str(chunk["path"]),
            output_path=str(chunk["transcript_path"]),
            structured=False,
            model_size=str(parent_task.get("model_size", DEFAULT_WHISPER_MODEL)),
            # Resolved once for the whole task; never re-detected per chunk.
            language=str(parent_task.get("asr_language") or parent_task.get("language") or "auto"),
            total_duration=float(chunk.get("duration", 0) or 0),
            progress_callback=lambda info: update_chunk_from_callback(task_id, chunk_id, info),
            check_cancel=lambda: check_cancel(task_id),
            return_segments=True,
            diarize=bool(parent_task.get("diarize")),
            embeddings_path=chunk_embeddings_path(chunk) if parent_task.get("diarize") else None,
            tone=remarks_enabled(parent_task),
        )
        with open(str(chunk["segments_path"]), "w", encoding="utf-8") as handle:
            json.dump(segments, handle, ensure_ascii=False)
        store.update_chunk(
            task_id,
            chunk_id,
            status="completed",
            progress=100.0,
            worker_node=NODE_NAME,
            segment_count=len(segments),
        )
        log_event(task_id, f"chunk completed chunk_id={chunk_id} segments={len(segments)} worker_node={NODE_NAME}")
        update_distributed_progress(task_id)
        if check_cancel(task_id):
            store.update_chunk(task_id, chunk_id, status="cancelled", last_status="Chunk finished after task cancellation.", worker_node=NODE_NAME)
            update_distributed_progress(task_id)
            return
        if get_task_status(task_id) == "failed":
            log_event(task_id, f"skip finalize for chunk_id={chunk_id}: parent task already failed")
            return
        try:
            try_finalize_distributed_transcription(task_id)
        except Exception as exc:
            log_event(task_id, f"finalize attempt deferred after chunk_id={chunk_id}: {exc}")
            log_event(task_id, traceback.format_exc())
    except Exception as exc:
        if check_cancel(task_id):
            store.update_chunk(task_id, chunk_id, status="cancelled", error=str(exc), worker_node=NODE_NAME)
            log_event(task_id, f"chunk cancelled chunk_id={chunk_id}: {exc}")
            update_distributed_progress(task_id)
            return
        retries_left = current_job_retries_left()
        if retries_left > 0 and get_task_status(task_id) not in TERMINAL_TASK_STATUSES:
            # RQ will requeue this chunk; keep the parent task alive.
            store.update_chunk(
                task_id,
                chunk_id,
                status="queued",
                progress=0.0,
                error=str(exc),
                last_status=f"Attempt failed on {NODE_NAME}; retrying ({retries_left} left)",
                worker_node=NODE_NAME,
            )
            log_event(task_id, f"chunk attempt failed chunk_id={chunk_id} retries_left={retries_left}: {exc}")
            log_event(task_id, traceback.format_exc())
            update_distributed_progress(task_id)
            if TRANSCRIPTION_CHUNK_RETRY_DELAY_SECONDS:
                time.sleep(TRANSCRIPTION_CHUNK_RETRY_DELAY_SECONDS)
            raise
        store.update_chunk(task_id, chunk_id, status="failed", error=str(exc), worker_node=NODE_NAME)
        store.set_status(task_id, "failed", error=f"Chunk {chunk_id} failed: {exc}")
        log_event(task_id, f"chunk failed chunk_id={chunk_id}: {exc}")
        log_event(task_id, traceback.format_exc())
        update_distributed_progress(task_id)
        remove_active_marker(os.path.join(TASKS_ROOT, task_id, ".active"))
        raise


# --- YouTube bot-check failover --------------------------------------------
# YouTube sometimes starts answering one server's IP with "Sign in to confirm
# you're not a bot". That node marks itself blocked for a while and hands the
# job back to the YouTube queue, so a node YouTube still accepts takes it.
YOUTUBE_BLOCK_TTL_SECONDS = int(os.getenv("YOUTUBE_BLOCK_TTL_SECONDS", 6 * 3600))
YOUTUBE_MAX_HANDOFFS = int(os.getenv("YOUTUBE_MAX_HANDOFFS", 4))
HOST_KEY = socket.gethostname()


def is_youtube_bot_check(exc: Exception) -> bool:
    text = str(exc).lower()
    return "not a bot" in text and ("confirm you" in text or "rejected this server" in text)


def youtube_block_key(host: str) -> str:
    return f"phd:youtube-blocked:{host}"


def egress_block_key(name: str) -> str:
    return f"phd:youtube-egress-blocked:{name}"


def egress_blocked(name: str) -> bool:
    """Another job found this exit (a tunnel or the node itself) blocked."""
    try:
        return bool(store.redis.exists(egress_block_key(name)))
    except Exception:
        return False


def mark_egress_blocked(name: str, reason: str) -> None:
    try:
        store.redis.set(egress_block_key(name), f"{reason}@{int(time.time())}", ex=YOUTUBE_BLOCK_TTL_SECONDS)
    except Exception as exc:
        print(f"Failed to mark YouTube egress {name} blocked: {exc}", flush=True)


def record_egress_event(task_id: str, name: str, status: str, reason: str) -> None:
    """Persist an egress verdict reported by downloader."""
    if status == "blocked":
        mark_egress_blocked(name, reason)
        log_event(task_id, f"YouTube egress {name} blocked ({reason}); skipping it for {YOUTUBE_BLOCK_TTL_SECONDS // 3600} h")
    elif status == "down":
        log_event(task_id, f"YouTube egress {name} unreachable ({reason or 'down'})")
    elif status == "ok":
        log_event(task_id, f"YouTube egress {name} accepted the download")


def youtube_blocked(host: str = HOST_KEY) -> bool:
    try:
        return bool(store.redis.exists(youtube_block_key(host)))
    except Exception:
        return False


def mark_youtube_blocked(task_id: str) -> None:
    store.redis.set(youtube_block_key(HOST_KEY), str(int(time.time())), ex=YOUTUBE_BLOCK_TTL_SECONDS)
    # Also remember the direct exit, so this node's own address is skipped even
    # when NODE_DISPLAY_NAME differs from the RQ hostname.
    mark_egress_blocked(NODE_NAME, "bot-check")
    log_event(task_id, f"YouTube bot check on {NODE_NAME}; this node skips YouTube for {YOUTUBE_BLOCK_TTL_SECONDS // 3600} h")


def other_youtube_node_available() -> bool:
    """Another live worker on the YouTube queue whose node is not blocked."""
    from rq import Worker

    try:
        for worker in Worker.all(connection=store.rq_redis):
            if worker.hostname == HOST_KEY or youtube_blocked(worker.hostname):
                continue
            if RQ_YOUTUBE_QUEUE_NAME in worker.queue_names():
                return True
    except Exception:
        pass
    return False


def hand_off_youtube(task_id: str, func: str, *args, chunk_id: str | None = None, skip: bool = False, **kwargs) -> bool:
    """Put the job back on the YouTube queue for another node. False if not possible.

    skip=True: this node is known to be blocked and has not tried. It waits a
    little first so that a free node, not this one again, picks the job up.
    """
    task = store.get_task(task_id) or {}
    counter = "youtube_skips" if skip else "youtube_handoffs"
    limit = 240 if skip else YOUTUBE_MAX_HANDOFFS
    count = int(task.get(counter) or 0)
    if count >= limit or not other_youtube_node_available():
        return False
    if skip:
        time.sleep(15)
    store.update_task(task_id, **{counter: count + 1})
    job = store.enqueue(func, task_id, *args, queue_name=RQ_YOUTUBE_QUEUE_NAME, **kwargs)
    if chunk_id:
        store.update_chunk(task_id, chunk_id, status="queued", progress=0, rq_job_id=job.id, worker_node=None,
                           last_status=f"YouTube blocked {NODE_NAME}; handed to another server")
    else:
        store.set_status(task_id, "queued", rq_job_id=job.id, queue_name=job.origin, progress=0, error=None,
                         current_status=f"YouTube blocked {NODE_NAME}; handed to another server")
    log_event(task_id, f"handed YouTube job to another node rq_job_id={job.id}")
    return True


@with_task_heartbeat
def process_playlist_item(task_id: str, chunk_id: str) -> None:
    """Download one episode of a playlist/series task."""
    import batch

    task = store.get_task(task_id) or {}
    chunk = store.get_chunk(task_id, chunk_id) or {}
    if not task or not chunk:
        return
    if task.get("status") in TERMINAL_TASK_STATUSES or store.is_cancelled(task_id):
        store.update_chunk(task_id, chunk_id, status="cancelled", last_status="Task already finished or cancelled.")
        batch.refresh(store, task_id)
        return
    if chunk.get("status") in batch.ITEM_TERMINAL:
        return
    url = chunk["url"]
    if is_youtube_url(url) and youtube_blocked() and hand_off_youtube(task_id, "worker.process_playlist_item", chunk_id, chunk_id=chunk_id, skip=True):
        return
    store.update_chunk(task_id, chunk_id, status="processing", worker_node=NODE_NAME, error=None, progress=0)
    try:
        url_guard.check_public_url(url)
    except url_guard.BlockedURL as exc:
        store.update_chunk(task_id, chunk_id, status="failed", error=str(exc))
        batch.refresh(store, task_id)
        return
    log_event(task_id, f"playlist item {chunk.get('index')} worker_node={NODE_NAME} url={url}")
    items_dir = os.path.join(TASKS_ROOT, task_id, "items")
    os.makedirs(items_dir, exist_ok=True)
    last_update = [0.0]

    def on_progress(info: dict) -> None:
        if info.get("type") == "progress":
            now = time.time()
            if now - last_update[0] < 1.0 and float(info.get("percentage") or 0) < 100:
                return
            last_update[0] = now
            store.update_chunk(task_id, chunk_id, progress=round(float(info.get("percentage") or 0), 1),
                               details={k: info.get(k) for k in ("speed", "downloaded", "total", "eta")})
            batch.refresh(store, task_id)
        elif info.get("type") == "status":
            store.update_chunk(task_id, chunk_id, last_status=info.get("msg"))
            if str(info.get("msg", "")).startswith(("ERROR", "WARNING")):
                store.append_log(task_id, f"[{chunk.get('index')}] {info.get('msg')}")

    width = len(str(task.get("total_chunks") or 99))
    prefix = f"{int(chunk.get('index') or 0):0{max(2, width)}d}. "
    try:
        filename = download_media(
            url,
            output_path=items_dir,
            quality=str(task.get("quality") or "720"),
            media_type=str(task.get("download_type") or "video"),
            structured=bool(task.get("structured", True)),
            progress_callback=on_progress,
            check_cancel=lambda: store.is_cancelled(task_id),
            audio_language=task.get("audio_language") or None,
            filename_prefix=prefix,
            egress_blocked=egress_blocked,
            egress_event=lambda name, status, reason: record_egress_event(task_id, name, status, reason),
        )
        if not filename or not os.path.exists(filename):
            raise RuntimeError("Download finished without output file")
        if task.get("server_only"):
            server_path = os.path.join(os.path.dirname(filename), "[SERVER] " + os.path.basename(filename))
            os.replace(filename, server_path)
            filename = server_path
        store.update_chunk(task_id, chunk_id, status="completed", progress=100, filename=filename,
                           size=os.path.getsize(filename), last_status="Done")
        log_download_link(url, filename)
        log_event(task_id, f"playlist item {chunk.get('index')} completed filename={filename}")
    except Exception as exc:
        if isinstance(exc, youtube_egress.YouTubeEgressError):
            # Every egress this node has failed: the exits that answered were
            # already recorded through egress_event; let another node try.
            if exc.all_blocked:
                mark_youtube_blocked(task_id)
            if hand_off_youtube(task_id, "worker.process_playlist_item", chunk_id, chunk_id=chunk_id):
                return
        elif is_youtube_url(url) and is_youtube_bot_check(exc):
            mark_youtube_blocked(task_id)
            if hand_off_youtube(task_id, "worker.process_playlist_item", chunk_id, chunk_id=chunk_id):
                return
        cancelled = store.is_cancelled(task_id) or "cancelled" in str(exc).lower()
        store.update_chunk(task_id, chunk_id, status="cancelled" if cancelled else "failed", error=str(exc)[:500])
        log_event(task_id, f"playlist item {chunk.get('index')} {'cancelled' if cancelled else 'failed'}: {exc}")
    finally:
        batch.refresh(store, task_id)


@with_task_heartbeat
def process_remote_media(task_id: str, url: str, quality: str = "720", download_type: str = "video", structured: bool = True, model_size: str = DEFAULT_WHISPER_MODEL, server_only: bool = False) -> None:
    job_kwargs = dict(quality=quality, download_type=download_type, structured=structured,
                      model_size=model_size, server_only=server_only)
    if is_youtube_url(url) and youtube_blocked() and hand_off_youtube(task_id, "worker.process_remote_media", url, skip=True, **job_kwargs):
        return
    if check_cancel(task_id):
        # Cancelled while the job was in the queue: do not report it as running.
        store.set_status(task_id, "cancelled", error="Task cancelled by user")
        log_event(task_id, "cancelled before the download started")
        return
    store.set_status(task_id, "processing", worker_node=NODE_NAME)
    task_dir = os.path.join(TASKS_ROOT, task_id)
    os.makedirs(task_dir, exist_ok=True)
    active_marker = ensure_active_marker(task_dir)
    log_event(task_id, f"process_remote_media worker_node={NODE_NAME} url={url} type={download_type} task_dir={task_dir}")

    def update_metadata(info: dict) -> None:
        updates: dict[str, Any] = {}
        if info.get("duration"):
            updates["total_duration"] = info["duration"]
        if info.get("title"):
            updates["title"] = " ".join(str(info["title"]).split())[:200]
        if updates:
            store.update_task(task_id, **updates)
        if "total_duration" in updates:
            log_event(task_id, f"source duration={updates['total_duration']}s")

    try:
        url_guard.check_public_url(url)
        effective_type = "audio" if download_type == "transcript" else download_type
        effective_quality = "128" if download_type == "transcript" else quality
        filename = download_media(
            url,
            output_path=task_dir,
            quality=effective_quality,
            media_type=effective_type,
            structured=structured,
            model_size=model_size,
            progress_callback=lambda info: update_from_callback(task_id, info),
            metadata_callback=update_metadata,
            check_cancel=lambda: check_cancel(task_id),
            audio_language=(store.get_task(task_id) or {}).get("audio_language") or None,
            egress_blocked=egress_blocked,
            egress_event=lambda name, status, reason: record_egress_event(task_id, name, status, reason),
            # Whisper decodes the container itself; the MP3 step costs minutes
            # on a multi-hour recording and shows no progress at all.
            transcode_audio=(download_type != "transcript"),
        )
        if not filename or not os.path.exists(filename):
            raise RuntimeError("Download finished without output file")

        if download_type == "transcript":
            # The download reached 100%; the recognition stages report their
            # own progress and must not inherit the finished download's speed.
            store.update_task(task_id, progress=0.0, details={})
            duration = get_media_duration(filename)
            if should_distribute(duration):
                enqueue_distributed_transcription(task_id, filename, structured, model_size, server_only)
                log_event(task_id, f"remote transcript switched to distributed mode source={filename}")
                return
            final_path = run_single_transcription(task_id, filename, structured, model_size, server_only)
            remove_active_marker(active_marker)
            try:
                os.remove(filename)
            except Exception:
                pass
            store.set_status(task_id, "completed", filename=final_path, progress=100, server_only=server_only, error=None)
            log_event(task_id, f"completed filename={final_path}")
            return

        final_path = filename
        if server_only:
            server_path = os.path.join(os.path.dirname(filename), "[SERVER] " + os.path.basename(filename))
            os.replace(filename, server_path)
            final_path = server_path
        store.set_status(task_id, "completed", filename=final_path, progress=100, server_only=server_only, error=None)
        if not log_download_link(url, final_path):
            log_event(task_id, f"warning: failed to write download link log path={DOWNLOAD_LINKS_LOG_PATH}")
        log_event(task_id, f"completed filename={final_path}")
        if (store.get_task(task_id) or {}).get("publish_to_telegram"):
            enqueue_telegram_publication(task_id, final_path)
        else:
            remove_active_marker(active_marker)
    except Exception as exc:
        if isinstance(exc, youtube_egress.YouTubeEgressError):
            # Every egress this node has failed: the exits that answered were
            # already recorded through egress_event; let another node try.
            if exc.all_blocked:
                mark_youtube_blocked(task_id)
            if hand_off_youtube(task_id, "worker.process_remote_media", url, **job_kwargs):
                return
        elif is_youtube_url(url) and is_youtube_bot_check(exc):
            mark_youtube_blocked(task_id)
            if hand_off_youtube(task_id, "worker.process_remote_media", url, **job_kwargs):
                return
        store.set_status(task_id, "cancelled" if store.is_cancelled(task_id) else "failed", error=str(exc))
        log_event(task_id, f"failed: {exc}")
        log_event(task_id, traceback.format_exc())
        remove_active_marker(active_marker)


def cleanup_expired_task(task_id: str) -> None:
    task_dir = os.path.join(TASKS_ROOT, task_id)
    if os.path.isdir(task_dir):
        shutil.rmtree(task_dir, ignore_errors=True)
    store.delete_task(task_id)
