import builtins
import hashlib
import json
import os
import shutil
import threading
import time
import unicodedata
import uuid

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, send_file

from cluster_config import (
    APP_PORT,
    REDIS_URL,
    CLEANUP_INTERVAL_SECONDS,
    DEFAULT_VIDEO_QUALITY,
    ENABLE_SAVE_ON_SERVER,
    FILE_EXPIRATION_SECONDS,
    INSPECT_CACHE_TTL_SECONDS,
    INSPECT_MAX_CONCURRENCY,
    MIN_FREE_DISK_GB,
    RECONCILE_INTERVAL_SECONDS,
    RQ_DEFAULT_QUEUE_NAME,
    RQ_PORNHUB_QUEUE_NAME,
    RQ_TELEGRAM_QUEUE_NAME,
    RQ_TRANSCRIPT_QUEUE_NAME,
    RQ_YOUTUBE_QUEUE_NAME,
    SHARED_STORAGE_ROOT,
    TASK_QUEUE_TIMEOUT_SECONDS,
    TASK_STALL_TIMEOUT_SECONDS,
    TASKS_ROOT,
    TELEGRAM_PUBLICATION_TIMEOUT_SECONDS,
)
from asr_routing import DEFAULT_WHISPER_MODEL, FAST_ENGINES, normalize_language, normalize_whisper_model
from media_urls import is_pornhub_url, is_youtube_url
from task_store import RQ_WAITING_STATUSES, TaskStore
import abuse_guard
import batch
import url_guard
from public_view import public_task


def safe_print(*args, **kwargs):
    try:
        builtins.print(*args, **kwargs)
    except UnicodeEncodeError:
        safe_args = [str(arg).encode("ascii", errors="replace").decode("ascii") for arg in args]
        builtins.print(*safe_args, **kwargs)


print = safe_print
load_dotenv()

_redis_target = __import__("urllib.parse").parse.urlparse(REDIS_URL)
url_guard.install([(_redis_target.hostname, _redis_target.port or 6379)])

app = Flask(__name__)
# Uploads larger than this are refused before they reach the disk.
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", 1024 ** 3))
UPLOAD_CHUNK_BYTES = max(256 * 1024, int(os.getenv("UPLOAD_CHUNK_BYTES", 4 * 1024 * 1024)))
UPLOAD_CONCURRENCY = max(1, min(6, int(os.getenv("UPLOAD_CONCURRENCY", 5))))
UPLOAD_SESSION_TTL_SECONDS = 3600
_win_write_lock = threading.Lock()
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
app.secret_key = os.getenv("FLASK_SECRET_KEY") or os.urandom(32)
store = TaskStore()
_inspect_semaphore = threading.BoundedSemaphore(INSPECT_MAX_CONCURRENCY)


def is_valid_task_id(task_id: str) -> bool:
    try:
        parsed = uuid.UUID(str(task_id))
    except (ValueError, AttributeError, TypeError):
        return False
    return str(parsed) == str(task_id).lower()


def log_event(scope: str, message: str) -> None:
    print(f"[{scope}] {message}")


def summarize_headers() -> str:
    interesting = ["Host", "Content-Type", "Content-Length", "Accept-Language", "User-Agent", "X-Forwarded-For", "X-Real-IP"]
    parts = []
    for key in interesting:
        value = request.headers.get(key)
        if value:
            parts.append(f"{key}={value}")
    return ", ".join(parts) if parts else "no-interesting-headers"


def task_dir(task_id: str) -> str:
    return os.path.join(TASKS_ROOT, task_id)


def remove_active_marker(task_id: str) -> None:
    """Allow terminal tasks to expire from the shared task directory."""
    try:
        os.remove(os.path.join(task_dir(task_id), ".active"))
    except FileNotFoundError:
        pass
    except OSError as exc:
        log_event("cleanup", f"failed to remove active marker task_id={task_id}: {exc}")


def is_waiting_for_worker(task: dict) -> bool:
    """True when the task's next step is still sitting in an RQ queue.

    Queue waits are not stalls: with busy workers a job can legitimately wait
    much longer than TASK_STALL_TIMEOUT_SECONDS before any worker updates it.
    """
    if task.get("status") == "queued":
        job_id = task.get("rq_job_id")
        # The job ID is written right after enqueue; without it the task is
        # still being created (an upload can take a while). If it never got a
        # job the watchdog fails it after the normal stall timeout.
        if not job_id:
            return False
        return store.get_job_status(job_id) in RQ_WAITING_STATUSES
    if task.get("processing_mode") in ("distributed", batch.BATCH_MODE):
        for chunk in task.get("chunks", []):
            if chunk.get("status") in {"queued", "processing"} and store.get_job_status(chunk.get("rq_job_id")) in RQ_WAITING_STATUSES:
                return True
    return False


def mark_stalled_task_failed(task_id: str, task: dict, now: float, waiting: bool = False) -> None:
    updated_at = int(task.get("updated_at", 0) or 0)
    stalled_for = max(0, int(now) - updated_at)
    if waiting:
        error = f"No worker picked up the task for {stalled_for}s (queue timeout: {TASK_QUEUE_TIMEOUT_SECONDS}s)"
        current_status = "Task failed: no worker is consuming its queue."
        store.cancel_job(task.get("rq_job_id"))
        for chunk in task.get("chunks", []):
            if chunk.get("status") in {"queued", "processing"}:
                store.cancel_job(chunk.get("rq_job_id"))
    else:
        error = f"Task stopped updating for {stalled_for}s (watchdog timeout: {TASK_STALL_TIMEOUT_SECONDS}s)"
        current_status = "Task failed: worker stopped reporting progress."
    store.set_status(task_id, "failed", error=error, current_status=current_status)
    store.append_log(task_id, f"[{task_id}] {error}; marked failed by watchdog")
    remove_active_marker(task_id)
    # Retain the error response for the normal expiration period instead of
    # deleting the task directory in the same cleanup pass.
    try:
        os.utime(task_dir(task_id), None)
    except OSError as exc:
        log_event("cleanup", f"failed to refresh stalled task directory task_id={task_id}: {exc}")
    log_event("watchdog", f"marked stalled task failed task_id={task_id} stalled_for={stalled_for}s")


def reconcile_distributed_task(task_id: str, force: bool = False) -> dict | None:
    task = store.get_task(task_id)
    if not task or task.get("processing_mode") != "distributed" or task.get("status") != "processing":
        return task
    if not force and not store.should_reconcile(task_id, RECONCILE_INTERVAL_SECONDS):
        return task
    changed = False
    for chunk in task.get("chunks", []):
        chunk_status = chunk.get("status")
        if chunk_status not in {"queued", "processing"}:
            continue
        job_id = chunk.get("rq_job_id")
        # Chunks are saved before their jobs are enqueued. A progress request
        # can observe that brief interval on another API node, so a missing ID
        # means "still being queued", not "job disappeared".
        if not job_id:
            continue
        rq_status = store.get_job_status(job_id)
        if rq_status in {"failed", "stopped", "canceled"}:
            store.update_chunk(
                task_id,
                chunk["chunk_id"],
                status="failed",
                error=f"RQ job entered terminal state: {rq_status}",
                last_status=f"RQ terminal state: {rq_status}",
            )
            changed = True
            continue
        if rq_status is None and int(chunk.get("updated_at", 0) or 0) < int(time.time()) - 120:
            store.update_chunk(
                task_id,
                chunk["chunk_id"],
                status="failed",
                error="RQ job disappeared from Redis",
                last_status="RQ job disappeared from Redis",
            )
            changed = True
    if not changed:
        summary = store.summarize_chunks(task_id)
        if summary["count"] > 0 and summary["completed"] == summary["count"] and summary["failed"] == 0:
            try:
                if store.redis.set(f"phd:task:{task_id}:finalize-enqueued", "1", nx=True, ex=60):
                    store.enqueue("worker.try_finalize_distributed_transcription", task_id, queue_name=RQ_TRANSCRIPT_QUEUE_NAME)
                    store.append_log(task_id, f"[{task_id}] Re-enqueued finalization for completed chunks")
            except Exception as exc:
                log_event("reconcile", f"failed to re-enqueue finalization task_id={task_id}: {exc}")
        return task
    summary = store.summarize_chunks(task_id)
    if summary["failed"] > 0:
        failed_ids = [chunk["chunk_id"] for chunk in store.get_chunks(task_id) if chunk.get("status") == "failed"]
        store.set_status(
            task_id,
            "failed",
            progress=summary["progress"],
            chunk_summary=summary,
            current_status=f"Distributed transcription failed on chunks: {', '.join(failed_ids)}",
            error=f"Distributed transcription failed on chunks: {', '.join(failed_ids)}",
        )
    else:
        store.update_task(
            task_id,
            progress=summary["progress"],
            chunk_summary=summary,
            current_status=(
                f"Distributed transcription: {summary['completed']}/{summary['count']} chunks complete, "
                f"{summary['processing']} processing, {summary['queued']} queued"
            ),
        )
    return store.get_task(task_id)


def calculate_eta(task: dict | None) -> int | None:
    if not task or task.get("status") != "processing":
        return None
    total_duration = float(task.get("total_duration", 0) or 0)
    progress = float(task.get("progress", 0) or 0)
    if total_duration <= 0 or progress <= 0 or progress >= 100 or task.get("download_type") != "transcript":
        return None
    # Processing seconds per second of audio on one worker, measured on the
    # cluster's CPUs.
    if task.get("asr_engine") in FAST_ENGINES:
        factor = 0.12
    elif task.get("model_size") == "small":
        factor = 0.6
    elif task.get("model_size") == "turbo":
        factor = 1.4
    else:
        factor = 1.5
    remaining_video_sec = total_duration * (1 - progress / 100.0)
    return max(1, int(remaining_video_sec * factor / 60))


def expire_stuck_telegram_publication(task_id: str, task: dict, now: float) -> bool:
    """Fail a publication nobody consumed, so its retained file can expire."""
    if task.get("status") != "completed" or str(task.get("telegram_status") or "") not in {"queued", "processing"}:
        return False
    waited = max(0, int(now) - int(task.get("updated_at", 0) or 0))
    if waited <= TELEGRAM_PUBLICATION_TIMEOUT_SECONDS:
        return False
    error = f"Telegram publication was not picked up for {waited}s (timeout: {TELEGRAM_PUBLICATION_TIMEOUT_SECONDS}s)"
    store.cancel_job(task.get("telegram_job_id"))
    store.update_task(task_id, telegram_status="failed", telegram_error=error)
    store.append_log(task_id, f"[{task_id}] {error}")
    log_event("watchdog", f"telegram publication timed out task_id={task_id} waited={waited}s")
    return True


def run_cleanup_pass() -> None:
    # Every gunicorn process on every API node runs this; the short-lived
    # Redis lock lets only one of them do the work per pass.
    if not store.acquire_global_lock("cleanup", max(1, CLEANUP_INTERVAL_SECONDS - 1)):
        return
    os.makedirs(TASKS_ROOT, exist_ok=True)
    now = time.time()
    for item in os.listdir(TASKS_ROOT):
        item_path = os.path.join(TASKS_ROOT, item)
        try:
            if store.redis.exists(f"phd:upload:{item}"):
                log_event("cleanup", f"skip active chunked upload upload_id={item}")
                continue
            task = store.get_task(item)
            if task and expire_stuck_telegram_publication(item, task, now):
                remove_active_marker(item)
                task = store.get_task(item) or task
            if task and task.get("status") in {"queued", "processing"}:
                updated_at = int(task.get("updated_at", 0) or 0)
                if now - updated_at > TASK_STALL_TIMEOUT_SECONDS:
                    waiting = is_waiting_for_worker(task)
                    limit = TASK_QUEUE_TIMEOUT_SECONDS if waiting else TASK_STALL_TIMEOUT_SECONDS
                    if now - updated_at > limit:
                        mark_stalled_task_failed(item, task, now, waiting=waiting)
                        continue
                log_event("cleanup", f"skip active task_id={item} status={task.get('status')}")
                continue
            # The marker only protects a file that a pending Telegram
            # publication still needs. Any other leftover marker (failed,
            # cancelled, completed without a publication) would pin the
            # directory forever, so drop it and let the file expire.
            pending_publication = (
                task is not None
                and task.get("status") == "completed"
                and str(task.get("telegram_status") or "") in {"queued", "processing"}
            )
            if pending_publication:
                log_event("cleanup", f"skip task_id={item} because its Telegram publication is pending")
                continue
            if os.path.isdir(item_path) and os.path.exists(os.path.join(item_path, ".active")):
                remove_active_marker(item)
            # Speaker-labelled transcripts wait for the user to name the speakers.
            expiration = max(FILE_EXPIRATION_SECONDS, 3600) if task and task.get("speakers") else FILE_EXPIRATION_SECONDS
            if task and task.get("processing_mode") == batch.BATCH_MODE:
                # Episodes are fetched one by one, give the user time.
                expiration = max(FILE_EXPIRATION_SECONDS, batch.BATCH_FILE_EXPIRATION_SECONDS)
            if now - os.path.getmtime(item_path) <= expiration:
                continue
            if os.path.isdir(item_path):
                shutil.rmtree(item_path, ignore_errors=True)
            elif os.path.isfile(item_path):
                os.remove(item_path)
            if task:
                store.delete_task(item)
            log_event("cleanup", f"deleted expired task_id={item} path={item_path}")
        except Exception as exc:
            log_event("cleanup", f"error while deleting {item_path}: {exc}")

    staging_root = _upload_staging_root()
    if os.path.isdir(staging_root):
        for item in os.listdir(staging_root):
            item_path = os.path.join(staging_root, item)
            try:
                if store.redis.exists(_upload_key(item)):
                    continue
                if now - os.path.getmtime(item_path) <= UPLOAD_SESSION_TTL_SECONDS:
                    continue
                if os.path.isdir(item_path):
                    shutil.rmtree(item_path, ignore_errors=True)
                elif os.path.isfile(item_path):
                    os.remove(item_path)
                log_event("cleanup", f"deleted stale upload staging upload_id={item}")
            except Exception as exc:
                log_event("cleanup", f"error while deleting staging {item_path}: {exc}")


def cleanup_downloads() -> None:
    while True:
        try:
            run_cleanup_pass()
        except Exception as exc:
            log_event("cleanup", f"loop failure: {exc}")
        time.sleep(CLEANUP_INTERVAL_SECONDS)


cleanup_thread = threading.Thread(target=cleanup_downloads, daemon=True, name="shared-cleanup")
cleanup_thread.start()


def normalize_filename(raw_name: str, content_type: str | None = None) -> str:
    # Werkzeug's secure_filename transliterates non-ASCII characters to
    # underscores.  The filename is later used as the Telegram caption, so
    # preserve Unicode while rejecting path separators and control characters.
    orig_filename = os.path.basename((raw_name or "").replace("\\", "/"))
    orig_filename = unicodedata.normalize("NFKC", orig_filename)
    orig_filename = "".join("_" if ord(char) < 32 or char in '<>:"/\\|?*' else char for char in orig_filename)
    orig_filename = orig_filename.strip(". ")
    if not orig_filename:
        orig_filename = "uploaded_file"
    _, ext = os.path.splitext(orig_filename)
    if ext:
        return orig_filename
    mime_map = {
        "audio/x-m4a": ".m4a",
        "audio/m4a": ".m4a",
        "audio/mp4": ".m4a",
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/ogg": ".ogg",
        "audio/aac": ".aac",
        "audio/flac": ".flac",
        "video/mp4": ".mp4",
        "video/quicktime": ".mov",
        "video/x-matroska": ".mkv",
    }
    if orig_filename.lower() in ["m4a", "mp3", "mp4", "wav", "ogg", "aac", "flac", "avi", "mkv", "mov"]:
        return "uploaded_file." + orig_filename.lower()
    if content_type in mime_map:
        return orig_filename + mime_map[content_type]
    return orig_filename


def normalize_uploaded_filename(file) -> str:
    return normalize_filename(file.filename or "", file.content_type)


def is_video_filename_or_type(raw_name: str, content_type: str | None = None) -> bool:
    extension = os.path.splitext(raw_name or "")[1].lower()
    return bool(content_type and content_type.startswith("video/")) or extension in {".mp4", ".mov", ".mkv", ".avi", ".webm"}


def is_uploaded_video_file(file) -> bool:
    if not file:
        return False
    return is_video_filename_or_type(file.filename or "", file.content_type)


@app.after_request
def keep_out_of_search(response):
    # A private tool: nothing here should be indexed, cached by search
    # engines or leak its address through the Referer header.
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "object-src 'none'; "
        "form-action 'self'"
    )
    return response


@app.route("/robots.txt")
def robots_txt():
    return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")


@app.errorhandler(413)
def upload_too_large(_error):
    gigabytes = MAX_UPLOAD_BYTES / 1024 ** 3
    return jsonify({"error": f"Файл больше {gigabytes:g} ГБ. / The file is larger than {gigabytes:g} GB."}), 413


@app.before_request
def refuse_banned_clients():
    if request.endpoint in (None, "static", "health"):
        return None
    try:
        if abuse_guard.is_banned(store.redis, abuse_guard.client_ip(request)):
            return jsonify({"error": "Access denied"}), 403
    except Exception as exc:
        log_event("HTTP", f"ban check skipped due to Redis error: {exc}")
    return None


def _free_disk_gb(path: str) -> float | None:
    try:
        usage = shutil.disk_usage(path)
        return round(usage.free / (1024 ** 3), 2)
    except OSError:
        return None


def _cookie_health() -> dict | None:
    cookie_file = os.getenv("YT_DLP_COOKIE_FILE", "").strip()
    if not cookie_file:
        return None
    status_path = os.path.join(os.path.dirname(cookie_file) or ".", "status.json")
    if not os.path.isfile(status_path):
        return None
    try:
        with open(status_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        updated_at = int(data.get("updated_at") or 0)
        return {
            "ok": bool(data.get("check_ok")),
            "signed_in": bool(data.get("signed_in")),
            "age_seconds": max(0, int(time.time()) - updated_at) if updated_at else None,
        }
    except Exception:
        return None


@app.route("/health")
def health():
    """Readiness for a load balancer or a monitoring probe: queue, storage, disk and workers."""
    redis_ok = False
    try:
        redis_ok = bool(store.redis.ping())
    except Exception:
        pass
    storage_ok = os.path.isdir(SHARED_STORAGE_ROOT) and os.access(SHARED_STORAGE_ROOT, os.W_OK)
    storage_free = _free_disk_gb(SHARED_STORAGE_ROOT) if storage_ok else None
    tmp_dir = os.getenv("PHD_DOWNLOAD_TMP_DIR") or "/var/tmp/phd-downloads"
    tmp_free = _free_disk_gb(tmp_dir) if os.path.isdir(tmp_dir) else None
    low_disk = any(val is not None and val < MIN_FREE_DISK_GB for val in (storage_free, tmp_free))
    workers = {}
    if redis_ok:
        workers = store.get_queue_worker_counts({
            "default": RQ_DEFAULT_QUEUE_NAME,
            "transcript": RQ_TRANSCRIPT_QUEUE_NAME,
            "youtube": RQ_YOUTUBE_QUEUE_NAME,
            "pornhub": RQ_PORNHUB_QUEUE_NAME,
            "telegram": RQ_TELEGRAM_QUEUE_NAME,
        })
    ok = redis_ok and storage_ok
    payload = {
        "status": "ok" if ok else "degraded",
        "redis": redis_ok,
        "storage": storage_ok,
        "disk": {
            "storage_free_gb": storage_free,
            "tmp_free_gb": tmp_free,
            "low_disk": low_disk,
        },
        "workers": workers,
    }
    cookie_status = _cookie_health()
    if cookie_status is not None:
        payload["cookies"] = cookie_status
    return jsonify(payload), 200 if ok else 503


@app.route("/")
def index():
    return render_template(
        "index.html",
        max_upload_bytes=MAX_UPLOAD_BYTES,
        enable_save_on_server=ENABLE_SAVE_ON_SERVER,
        default_quality=DEFAULT_VIDEO_QUALITY,
    )


def _upload_key(upload_id: str) -> str:
    return f"phd:upload:{upload_id}"


def _upload_chunks_key(upload_id: str) -> str:
    return f"phd:upload_chunks:{upload_id}"


def _upload_staging_root() -> str:
    return os.getenv("PHD_UPLOAD_TMP_DIR") or os.path.join(
        os.getenv("PHD_DOWNLOAD_TMP_DIR") or "/var/tmp/phd-downloads",
        "uploads",
    )


def _is_inside_dir(root_dir: str, path: str) -> bool:
    try:
        root_abs = os.path.abspath(root_dir)
        path_abs = os.path.abspath(path)
        return os.path.commonpath([root_abs, path_abs]) == root_abs
    except ValueError:
        return False


def _is_valid_staging_dir(staging_dir: str) -> bool:
    staging_root = _upload_staging_root()
    if os.path.abspath(staging_dir) in {os.path.abspath(staging_root), os.path.abspath(TASKS_ROOT)}:
        return False
    return _is_inside_dir(staging_root, staging_dir) or _is_inside_dir(TASKS_ROOT, staging_dir)


def _write_chunk_at(path: str, offset: int, data: bytes) -> None:
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o644)
    try:
        view = memoryview(data)
        if hasattr(os, "pwrite"):
            written = 0
            while written < len(view):
                n = os.pwrite(fd, view[written:], offset + written)
                if n <= 0:
                    raise OSError("Short pwrite while saving upload chunk")
                written += n
        else:
            with _win_write_lock:
                os.lseek(fd, offset, os.SEEK_SET)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError("Short write while saving upload chunk")
                    written += n
    finally:
        os.close(fd)


def _sum_contiguous_chunks(chunks_map: dict, total_size: int) -> tuple[bool, int]:
    ranges: list[tuple[int, int]] = []
    for raw_offset, raw_len in (chunks_map or {}).items():
        try:
            off_s = raw_offset.decode("utf-8") if isinstance(raw_offset, (bytes, bytearray)) else str(raw_offset)
            len_s = raw_len.decode("utf-8") if isinstance(raw_len, (bytes, bytearray)) else str(raw_len)
            off = int(off_s)
            length = int(len_s)
        except (TypeError, ValueError):
            return False, 0
        if off < 0 or length <= 0 or off + length > total_size:
            return False, 0
        ranges.append((off, off + length))
    if not ranges:
        return False, 0
    ranges.sort()
    total_unique = 0
    merged_start, merged_end = ranges[0]
    for start, end in ranges[1:]:
        if start <= merged_end:
            if end > merged_end:
                merged_end = end
        else:
            total_unique += merged_end - merged_start
            merged_start, merged_end = start, end
    total_unique += merged_end - merged_start
    is_complete = (ranges[0][0] == 0 and merged_end == total_size and total_unique == total_size)
    return is_complete, total_unique


@app.route("/upload/init", methods=["POST"])
def upload_init():
    client = abuse_guard.client_ip(request)
    if abuse_guard.over_limit(store.redis, "start", client):
        return jsonify({"error": "Слишком много запросов, попробуйте позже. / Too many requests, try again later."}), 429
    if abuse_guard.active_tasks_exceeded(store.redis, client, store):
        return jsonify({"error": "Слишком много активных задач одновременно, дождитесь завершения текущих. / Too many active tasks, please wait for current ones to finish."}), 429
    payload = request.get_json(silent=True) or {}
    raw_name = str(payload.get("filename") or "")
    content_type = str(payload.get("content_type") or "") or None
    try:
        size = int(payload.get("size") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid file size"}), 400
    if size <= 0:
        return jsonify({"error": "Empty file"}), 400
    if size > MAX_UPLOAD_BYTES:
        gigabytes = MAX_UPLOAD_BYTES / 1024 ** 3
        return jsonify({"error": f"Файл больше {gigabytes:g} ГБ. / The file is larger than {gigabytes:g} GB."}), 413

    download_type = str(payload.get("download_type") or "transcript")
    publish_to_telegram = bool(payload.get("publish_to_telegram", False))
    is_video = is_video_filename_or_type(raw_name, content_type)
    if publish_to_telegram and not (is_video and download_type == "video"):
        return jsonify({"error": "Telegram publishing is available only for single videos"}), 400
    if download_type != "transcript" and not publish_to_telegram:
        return jsonify({"error": "Uploaded files are supported only for transcription or Telegram video publishing"}), 400

    structured = bool(payload.get("structured", True))
    model_size = normalize_whisper_model(payload.get("model_size", DEFAULT_WHISPER_MODEL))
    language = normalize_language(payload.get("language", "auto"))
    diarize = bool(payload.get("diarize", False)) and download_type == "transcript"
    remarks = bool(payload.get("remarks", False)) and diarize
    try:
        num_speakers = int(payload.get("num_speakers")) if payload.get("num_speakers") not in (None, "") else None
    except (TypeError, ValueError):
        num_speakers = None
    if num_speakers is not None and not 1 <= num_speakers <= 20:
        num_speakers = None
    ui_language = str(payload.get("ui_language") or "").lower()
    is_russian = ui_language.startswith("ru") if ui_language else request.headers.get("Accept-Language", "").strip().lower().startswith("ru")
    server_only = bool(payload.get("server_only", False)) or publish_to_telegram

    upload_id = str(uuid.uuid4())
    os.makedirs(task_dir(upload_id), exist_ok=True)
    with open(os.path.join(task_dir(upload_id), ".active"), "w", encoding="utf-8") as handle:
        handle.write("active")
    filename = normalize_filename(raw_name, content_type)
    file_path = os.path.join(task_dir(upload_id), filename)
    staging_dir = os.path.join(_upload_staging_root(), upload_id)
    try:
        os.makedirs(staging_dir, exist_ok=True)
        staging_path = os.path.join(staging_dir, filename)
        with open(staging_path, "wb"):
            pass
    except OSError as exc:
        log_event("upload", f"local staging unavailable upload_id={upload_id}, falling back to shared storage: {exc}")
        staging_dir = task_dir(upload_id)
        staging_path = file_path
        with open(staging_path, "wb"):
            pass
    meta = {
        "upload_id": upload_id,
        "client": client,
        "filename": filename,
        "file_path": file_path,
        "staging_dir": staging_dir,
        "staging_path": staging_path,
        "chunk_size": UPLOAD_CHUNK_BYTES,
        "content_type": content_type,
        "size": size,
        "received": 0,
        "download_type": download_type,
        "structured": structured,
        "model_size": model_size,
        "language": language,
        "is_russian": is_russian,
        "diarize": diarize,
        "remarks": remarks,
        "num_speakers": num_speakers,
        "server_only": server_only,
        "publish_to_telegram": publish_to_telegram,
    }
    store.redis.delete(_upload_chunks_key(upload_id))
    store.redis.set(_upload_key(upload_id), json.dumps(meta, ensure_ascii=False), ex=UPLOAD_SESSION_TTL_SECONDS)
    log_event("upload", f"init upload_id={upload_id} filename={filename} size={size} client={client} staging={staging_dir}")
    return jsonify({
        "upload_id": upload_id,
        "chunk_size": UPLOAD_CHUNK_BYTES,
        "concurrency": UPLOAD_CONCURRENCY,
    })


@app.route("/upload/chunk/<upload_id>", methods=["POST"])
def upload_chunk(upload_id: str):
    if not is_valid_task_id(upload_id):
        return jsonify({"error": "Upload not found"}), 404
    raw_meta = store.redis.get(_upload_key(upload_id))
    if not raw_meta:
        return jsonify({"error": "Upload session expired or not found"}), 404
    meta = json.loads(raw_meta)
    try:
        offset = int(request.args.get("offset", -1))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid chunk offset"}), 400
    data = request.get_data(cache=False)
    if len(data) <= 0:
        return jsonify({"error": "Empty chunk"}), 400
    max_chunk = int(meta.get("chunk_size") or UPLOAD_CHUNK_BYTES)
    if len(data) > max_chunk + 1024:
        return jsonify({"error": "Chunk is too large"}), 413
    total_size = int(meta["size"])
    if offset < 0 or offset + len(data) > total_size:
        return jsonify({"error": "Chunk exceeds declared file size"}), 400
    staging_path = str(meta.get("staging_path") or meta["file_path"])
    staging_dir = str(meta.get("staging_dir") or task_dir(upload_id))
    if not _is_valid_staging_dir(staging_dir) or not _is_inside_dir(staging_dir, staging_path):
        return jsonify({"error": "Invalid upload path"}), 400

    try:
        os.makedirs(os.path.dirname(staging_path), exist_ok=True)
        _write_chunk_at(staging_path, offset, data)
    except OSError as exc:
        log_event("upload", f"write error upload_id={upload_id}: {exc}")
        return jsonify({"error": "Failed to write chunk"}), 500

    chunks_key = _upload_chunks_key(upload_id)
    store.redis.hset(chunks_key, str(offset), str(len(data)))
    store.redis.expire(chunks_key, UPLOAD_SESSION_TTL_SECONDS)
    store.redis.expire(_upload_key(upload_id), UPLOAD_SESSION_TTL_SECONDS)
    vals = store.redis.hvals(chunks_key) or []
    received = 0
    for raw_val in vals:
        try:
            s = raw_val.decode("utf-8") if isinstance(raw_val, (bytes, bytearray)) else str(raw_val)
            received += int(s)
        except (TypeError, ValueError):
            continue
    received = min(total_size, received)
    return jsonify({"received": received, "offset": offset, "length": len(data)})


@app.route("/upload/complete/<upload_id>", methods=["POST"])
def upload_complete(upload_id: str):
    if not is_valid_task_id(upload_id):
        return jsonify({"error": "Upload not found"}), 404
    raw_meta = store.redis.get(_upload_key(upload_id))
    if not raw_meta:
        return jsonify({"error": "Upload session expired or not found"}), 404
    meta = json.loads(raw_meta)
    total_size = int(meta["size"])
    file_path = str(meta["file_path"])
    staging_path = str(meta.get("staging_path") or file_path)
    staging_dir = str(meta.get("staging_dir") or task_dir(upload_id))
    if not is_inside_task(upload_id, file_path):
        return jsonify({"error": "Invalid upload path"}), 400
    if not _is_valid_staging_dir(staging_dir) or not _is_inside_dir(staging_dir, staging_path):
        return jsonify({"error": "Invalid upload path"}), 400
    if not os.path.isfile(staging_path):
        return jsonify({"error": "Uploaded file is missing"}), 400
    actual_size = os.path.getsize(staging_path)
    chunks_map = store.redis.hgetall(_upload_chunks_key(upload_id)) or {}
    is_complete, unique_received = _sum_contiguous_chunks(chunks_map, total_size)
    if not is_complete or actual_size != total_size:
        return jsonify({
            "error": "Upload is incomplete",
            "received": unique_received,
            "expected": total_size,
        }), 400

    if not store.redis.delete(_upload_key(upload_id)):
        return jsonify({"error": "Upload already completed or expired"}), 409
    store.redis.delete(_upload_chunks_key(upload_id))

    if os.path.abspath(staging_path) != os.path.abspath(file_path):
        t0 = time.monotonic()
        part_path = file_path + ".part"
        try:
            os.makedirs(os.path.dirname(file_path), exist_ok=True)
            with open(staging_path, "rb") as src, open(part_path, "wb") as dst:
                shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
            os.replace(part_path, file_path)
            elapsed = time.monotonic() - t0
            log_event("upload", f"staged->shared upload_id={upload_id} size={actual_size} elapsed={elapsed:.2f}s")
        except OSError as exc:
            try:
                if os.path.exists(part_path):
                    os.remove(part_path)
            except OSError:
                pass
            log_event("upload", f"copy to shared storage failed upload_id={upload_id}: {exc}")
            return jsonify({"error": "Failed to store uploaded file"}), 500
        finally:
            if _is_inside_dir(_upload_staging_root(), staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)

    task = {
        "status": "queued",
        "progress": 0,
        "filename": None,
        "source_name": meta["filename"],
        "error": None,
        "details": {},
        "server_only": bool(meta["server_only"]),
        "is_russian": bool(meta["is_russian"]),
        "structured": bool(meta["structured"]),
        "model_size": meta["model_size"],
        "language": meta["language"],
        "diarize": bool(meta["diarize"]),
        "remarks": bool(meta["remarks"]),
        "num_speakers": meta["num_speakers"],
        "download_type": meta["download_type"],
        "url": None,
        "quality": DEFAULT_VIDEO_QUALITY,
        "audio_language": None,
        "worker_node": None,
        "publish_to_telegram": bool(meta["publish_to_telegram"]),
        "telegram_status": "requested" if meta["publish_to_telegram"] else "not_requested",
    }
    store.save_task(upload_id, task)
    abuse_guard.register_active_task(store.redis, meta.get("client") or abuse_guard.client_ip(request), upload_id)
    store.append_log(upload_id, f"[{upload_id}] Chunked upload completed filename={meta['filename']} size={actual_size} bytes")
    try:
        if meta["publish_to_telegram"]:
            job = store.enqueue(
                "worker.process_uploaded_video",
                upload_id,
                file_path,
                queue_name=RQ_TELEGRAM_QUEUE_NAME,
                server_only=True,
            )
        else:
            job = store.enqueue(
                "worker.process_uploaded_transcription",
                upload_id,
                file_path,
                queue_name=RQ_TRANSCRIPT_QUEUE_NAME,
                structured=bool(meta["structured"]),
                model_size=meta["model_size"],
                server_only=bool(meta["server_only"]),
            )
        store.update_task(upload_id, rq_job_id=job.id, queue_name=job.origin)
        store.append_log(upload_id, f"[{upload_id}] Enqueued rq_job_id={job.id} queue={job.origin}")
        return jsonify({"task_id": upload_id})
    except Exception as exc:
        log_event("upload", f"complete enqueue failed upload_id={upload_id}: {exc}")
        try:
            store.set_status(upload_id, "failed", error=f"Could not queue the task: {exc}",
                             current_status="Task failed: the queue is unavailable.")
            remove_active_marker(upload_id)
        except Exception:
            pass
        message = ("Сервер очереди временно недоступен, попробуйте ещё раз через минуту."
                   if meta.get("is_russian") else "The task queue is temporarily unavailable, please try again in a minute.")
        return jsonify({"error": message}), 503


@app.route("/upload/abort/<upload_id>", methods=["POST"])
def upload_abort(upload_id: str):
    if not is_valid_task_id(upload_id):
        return jsonify({"error": "Upload not found"}), 404
    raw_meta = store.redis.get(_upload_key(upload_id))
    staging_dir = os.path.join(_upload_staging_root(), upload_id)
    if raw_meta:
        try:
            meta = json.loads(raw_meta)
            candidate = str(meta.get("staging_dir") or "")
            if candidate and _is_inside_dir(_upload_staging_root(), candidate):
                staging_dir = candidate
        except (TypeError, ValueError):
            pass
    store.redis.delete(_upload_key(upload_id))
    store.redis.delete(_upload_chunks_key(upload_id))
    if _is_inside_dir(_upload_staging_root(), staging_dir):
        shutil.rmtree(staging_dir, ignore_errors=True)
    if not store.get_task(upload_id):
        shutil.rmtree(task_dir(upload_id), ignore_errors=True)
    return jsonify({"success": True})


@app.route("/start", methods=["POST"])
def start_download():
    client = abuse_guard.client_ip(request)
    if abuse_guard.over_limit(store.redis, "start", client):
        log_event("HTTP", f"POST /start rate limited client={client}")
        return jsonify({"error": "Слишком много запросов, попробуйте позже. / Too many requests, try again later."}), 429
    if abuse_guard.active_tasks_exceeded(store.redis, client, store):
        log_event("HTTP", f"POST /start active task limit reached client={client}")
        return jsonify({"error": "Слишком много активных задач одновременно, дождитесь завершения текущих. / Too many active tasks, please wait for current ones to finish."}), 429
    log_event("HTTP", f"POST /start remote_addr={request.remote_addr} is_json={request.is_json} headers=[{summarize_headers()}]")
    if request.is_json:
        url = request.json.get("url")
        file = None
        quality = request.json.get("quality", DEFAULT_VIDEO_QUALITY)
        download_type = request.json.get("download_type", "video")
        structured = request.json.get("structured", True)
        model_size = request.json.get("model_size", DEFAULT_WHISPER_MODEL)
        language = request.json.get("language", "auto")
        diarize = request.json.get("diarize", False)
        remarks = request.json.get("remarks", False)
        num_speakers = request.json.get("num_speakers")
        server_only = request.json.get("server_only", False)
        publish_to_telegram = request.json.get("publish_to_telegram", False)
        items = request.json.get("items") or []
        audio_language = request.json.get("audio_language") or None
    else:
        url = request.form.get("url")
        file = request.files.get("file")
        quality = request.form.get("quality", DEFAULT_VIDEO_QUALITY)
        download_type = request.form.get("download_type", "video")
        structured = request.form.get("structured", "true").lower() == "true"
        model_size = request.form.get("model_size", DEFAULT_WHISPER_MODEL)
        language = request.form.get("language", "auto")
        diarize = request.form.get("diarize", "false").lower() == "true"
        remarks = request.form.get("remarks", "false").lower() == "true"
        num_speakers = request.form.get("num_speakers")
        server_only = request.form.get("server_only", "false").lower() == "true"
        publish_to_telegram = request.form.get("publish_to_telegram", "false").lower() == "true"
        items = []
        audio_language = request.form.get("audio_language") or None

    publish_to_telegram = bool(publish_to_telegram)
    audio_language = "".join(ch for ch in str(audio_language or "") if ch.isalnum() or ch == "-")[:20] or None
    items = [item for item in items if isinstance(item, dict) and str(item.get("url") or "").startswith(("http://", "https://"))]
    if items and download_type not in ("video", "audio", "subtitles"):
        return jsonify({"error": "Playlists can be downloaded as video, audio or subtitles"}), 400
    if len(items) > batch.MAX_BATCH_ITEMS:
        return jsonify({"error": f"Too many videos selected (max {batch.MAX_BATCH_ITEMS})"}), 400
    model_size = normalize_whisper_model(model_size)
    # The page reports its own interface language so labels written by the
    # worker ("Спикер"/"Speaker") match the page; otherwise use the browser's
    # first preferred language.
    ui_language = str((request.json if request.is_json else request.form).get("ui_language") or "").lower()
    if ui_language:
        is_russian = ui_language.startswith("ru")
    else:
        is_russian = request.headers.get("Accept-Language", "").strip().lower().startswith("ru")
    language = normalize_language(language)
    diarize = bool(diarize) and download_type == "transcript"
    remarks = bool(remarks) and diarize
    try:
        num_speakers = int(num_speakers) if num_speakers not in (None, "") else None
    except (TypeError, ValueError):
        num_speakers = None
    if num_speakers is not None and not 1 <= num_speakers <= 20:
        num_speakers = None
    is_remote_video = bool(url) and not file and not items and download_type == "video"
    is_uploaded_video = is_uploaded_video_file(file) and download_type == "video"
    if publish_to_telegram and not (is_remote_video or is_uploaded_video):
        return jsonify({"error": "Telegram publishing is available only for single videos"}), 400
    # Telegram needs the server-side file as its upload source.  Do not also
    # redirect the browser to download the completed video.
    if publish_to_telegram:
        server_only = True

    log_event("HTTP", f"Parsed start payload url_present={bool(url)} file_present={bool(file)} quality={quality} download_type={download_type} structured={structured} model_size={model_size} language={language} server_only={server_only} publish_to_telegram={publish_to_telegram}")
    if not url and not file and not items:
        return jsonify({"error": "URL or File is required"}), 400
    try:
        for link in ([url] if url and not file else []) + [item["url"] for item in items]:
            url_guard.check_public_url(link)
    except url_guard.BlockedURL as exc:
        log_event("HTTP", f"rejected link from {client}: {exc}")
        if abuse_guard.note_rejected(store.redis, client):
            log_event("HTTP", f"banned {client} for {abuse_guard.BAN_SECONDS}s after repeated refused links")
        return jsonify({"error": ("Эта ссылка не поддерживается: " if is_russian else "This link is not supported: ") + str(exc)}), 400
    if file and download_type != "transcript" and not publish_to_telegram:
        return jsonify({"error": "Uploaded files are supported only for transcription or Telegram video publishing"}), 400

    task_id = str(uuid.uuid4())
    os.makedirs(task_dir(task_id), exist_ok=True)
    with open(os.path.join(task_dir(task_id), ".active"), "w", encoding="utf-8") as handle:
        handle.write("active")

    task = {
        "status": "queued",
        "progress": 0,
        "filename": None,
        "error": None,
        "details": {},
        "server_only": server_only,
        "is_russian": is_russian,
        "structured": structured,
        "model_size": model_size,
        "language": language,
        "diarize": diarize,
        "remarks": remarks,
        "num_speakers": num_speakers,
        "download_type": download_type,
        "url": url,
        "quality": quality,
        "audio_language": audio_language,
        "worker_node": None,
        "publish_to_telegram": publish_to_telegram,
        "telegram_status": "requested" if publish_to_telegram else "not_requested",
    }
    store.save_task(task_id, task)
    abuse_guard.register_active_task(store.redis, client, task_id)
    store.append_log(task_id, f"[{task_id}] Task created on API node remote_addr={client}")

    try:
        if items:
            return start_batch(task_id, items, request.remote_addr)
        return enqueue_start(task_id, url, file, quality, download_type, structured, model_size, server_only, publish_to_telegram)
    except Exception as exc:
        # Without this the task stayed "queued" with no job behind it and
        # failed only after the 3-hour queue timeout.
        log_event("HTTP", f"start failed task_id={task_id}: {exc}")
        try:
            store.set_status(task_id, "failed", error=f"Could not queue the task: {exc}",
                             current_status="Task failed: the queue is unavailable.")
            remove_active_marker(task_id)
        except Exception:
            pass
        message = ("Сервер очереди временно недоступен, попробуйте ещё раз через минуту."
                   if is_russian else "The task queue is temporarily unavailable, please try again in a minute.")
        return jsonify({"error": message}), 503


def enqueue_start(task_id, url, file, quality, download_type, structured, model_size, server_only, publish_to_telegram):
    if file:
        filename = normalize_uploaded_filename(file)
        file_path = os.path.join(task_dir(task_id), filename)
        store.update_task(task_id, source_name=filename)
        store.append_log(task_id, f"[{task_id}] Saving uploaded file filename={filename} content_type={file.content_type} content_length={request.content_length}")
        file.save(file_path)
        saved_size = os.path.getsize(file_path) if os.path.exists(file_path) else -1
        store.append_log(task_id, f"[{task_id}] Uploaded file saved path={file_path} size={saved_size} bytes")
        if publish_to_telegram:
            job = store.enqueue(
                "worker.process_uploaded_video",
                task_id,
                file_path,
                queue_name=RQ_TELEGRAM_QUEUE_NAME,
                server_only=True,
            )
        else:
            job = store.enqueue(
                "worker.process_uploaded_transcription",
                task_id,
                file_path,
                queue_name=RQ_TRANSCRIPT_QUEUE_NAME,
                structured=structured,
                model_size=model_size,
                server_only=server_only,
            )
    else:
        if is_youtube_url(url):
            # Includes YouTube transcripts: the download must run on a node
            # YouTube accepts; long transcriptions are still split into chunks
            # on the transcript queue.
            queue_name = RQ_YOUTUBE_QUEUE_NAME
        elif download_type == "transcript":
            queue_name = RQ_TRANSCRIPT_QUEUE_NAME
        elif is_pornhub_url(url):
            queue_name = RQ_PORNHUB_QUEUE_NAME
        else:
            queue_name = RQ_DEFAULT_QUEUE_NAME
        job = store.enqueue(
            "worker.process_remote_media",
            task_id,
            url,
            queue_name=queue_name,
            quality=quality,
            download_type=download_type,
            structured=structured,
            model_size=model_size,
            server_only=server_only,
        )
    store.update_task(task_id, rq_job_id=job.id, queue_name=job.origin)
    store.append_log(task_id, f"[{task_id}] Enqueued rq_job_id={job.id} queue={job.origin}")
    return jsonify({"task_id": task_id})


def queue_for_url(url: str, download_type: str) -> str:
    if is_youtube_url(url):
        return RQ_YOUTUBE_QUEUE_NAME
    if download_type == "transcript":
        return RQ_TRANSCRIPT_QUEUE_NAME
    if is_pornhub_url(url):
        return RQ_PORNHUB_QUEUE_NAME
    return RQ_DEFAULT_QUEUE_NAME


def start_batch(task_id: str, items: list, remote_addr: str):
    """One parent task, one RQ job per selected episode."""
    chunks = []
    for number, item in enumerate(items):
        chunks.append({
            "chunk_id": f"item-{number:03d}",
            "index": int(item.get("index") or number + 1),
            "title": " ".join(str(item.get("title") or "").split())[:200],
            "url": str(item["url"]),
            "duration": item.get("duration"),
            "status": "queued",
            "progress": 0,
        })
    store.save_chunks(task_id, chunks)
    store.update_task(task_id, status="processing", processing_mode=batch.BATCH_MODE, total_chunks=len(chunks),
                      playlist_title=" ".join(str((request.get_json(silent=True) or {}).get("playlist_title") or "").split())[:200])
    task = store.get_task(task_id) or {}
    for chunk in chunks:
        job = store.enqueue(
            "worker.process_playlist_item",
            task_id,
            chunk["chunk_id"],
            queue_name=queue_for_url(chunk["url"], str(task.get("download_type") or "video")),
        )
        store.update_chunk(task_id, chunk["chunk_id"], rq_job_id=job.id, queue_name=job.origin)
    store.append_log(task_id, f"[{task_id}] Playlist task: {len(chunks)} videos enqueued from {remote_addr}")
    batch.refresh(store, task_id)
    return jsonify({"task_id": task_id})


@app.route("/inspect", methods=["POST"])
def inspect_link():
    """Playlist episodes and audio tracks of a link, for the page to offer a choice."""
    url = str((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not url.startswith(("http://", "https://")) or is_pornhub_url(url):
        return jsonify({"kind": "unknown"})
    client = abuse_guard.client_ip(request)
    if abuse_guard.over_limit(store.redis, "inspect", client):
        return jsonify({"kind": "unknown"})
    try:
        url_guard.check_public_url(url)
    except url_guard.BlockedURL:
        abuse_guard.note_rejected(store.redis, client)
        return jsonify({"kind": "unknown"})
    cache_key = f"phd:inspect:{hashlib.sha256(url.encode('utf-8')).hexdigest()}"
    if INSPECT_CACHE_TTL_SECONDS > 0:
        try:
            cached = store.redis.get(cache_key)
            if cached:
                return jsonify(json.loads(cached))
        except Exception:
            pass
    if not _inspect_semaphore.acquire(blocking=False):
        return jsonify({"kind": "unknown", "error": "busy"}), 429
    try:
        from media_inspect import inspect_url

        result = inspect_url(url)
        if INSPECT_CACHE_TTL_SECONDS > 0 and isinstance(result, dict) and result.get("kind") != "unknown":
            try:
                store.redis.set(cache_key, json.dumps(result, ensure_ascii=False), ex=INSPECT_CACHE_TTL_SECONDS)
            except Exception:
                pass
        return jsonify(result)
    except Exception as exc:
        log_event("inspect", f"failed url={url}: {exc}")
        return jsonify({"kind": "unknown", "error": str(exc)[:300]})
    finally:
        _inspect_semaphore.release()


@app.route("/progress/<task_id>")
def get_progress(task_id: str):
    if not is_valid_task_id(task_id):
        return jsonify({"error": "Task not found"}), 404
    task = reconcile_distributed_task(task_id)
    if task and task.get("processing_mode") == batch.BATCH_MODE:
        task = batch.reconcile(store, task_id)
    if not task:
        log_event("HTTP", f"GET /progress/{task_id} -> 404 task not found")
        return jsonify({"error": "Task not found"}), 404
    eta = calculate_eta(task)
    if eta is not None:
        task["eta_minutes"] = eta
    log_event(task_id, f"GET /progress status={task.get('status')} progress={task.get('progress')} filename={task.get('filename')} error={task.get('error')}")
    return jsonify(public_task(task, task_id))


@app.route("/cancel/<task_id>", methods=["POST"])
def cancel_task(task_id: str):
    if not is_valid_task_id(task_id):
        return jsonify({"error": "Task not found"}), 404
    client = abuse_guard.client_ip(request)
    if abuse_guard.over_limit(store.redis, "cancel", client):
        return jsonify({"error": "Too many requests"}), 429
    task = store.get_task(task_id) or {}
    if store.cancel_task(task_id):
        # A queued job must leave the queue too, otherwise its worker starts
        # later and overwrites the cancelled status with "processing".
        store.cancel_job(task.get("rq_job_id"))
        store.cancel_job(task.get("telegram_job_id"))
        for chunk in task.get("chunks") or []:
            store.cancel_job(chunk.get("rq_job_id"))
            if chunk.get("status") in {"queued", "processing"}:
                store.update_chunk(task_id, chunk["chunk_id"], status="cancelled", last_status="Task cancelled by user")
        remove_active_marker(task_id)
        store.append_log(task_id, f"[{task_id}] Task cancelled via HTTP")
        return jsonify({"success": True})
    log_event("HTTP", f"POST /cancel/{task_id} -> 404 task not found")
    return jsonify({"error": "Task not found"}), 404


@app.route("/speakers/<task_id>", methods=["POST"])
def rename_task_speakers(task_id: str):
    """Rewrite the transcript with the given speaker names."""
    from diarization import rename_speakers

    if not is_valid_task_id(task_id):
        return jsonify({"error": "Transcript with speakers not found"}), 404
    client = abuse_guard.client_ip(request)
    if abuse_guard.over_limit(store.redis, "speakers", client):
        return jsonify({"error": "Too many requests"}), 429
    task = store.get_task(task_id)
    if not task or task.get("status") != "completed" or not task.get("speaker_raw_path") or not task.get("filename"):
        return jsonify({"error": "Transcript with speakers not found"}), 404
    if not is_inside_task(task_id, task["speaker_raw_path"]) or not is_inside_task(task_id, task["filename"]):
        return jsonify({"error": "Transcript with speakers not found"}), 404
    payload = request.get_json(silent=True) or {}
    names = {}
    for key, value in (payload.get("names") or {}).items():
        name = " ".join(str(value or "").split())[:60]
        if str(key).isdigit() and name:
            names[int(key)] = name.replace(":", " ")
    try:
        with open(task["speaker_raw_path"], "r", encoding="utf-8") as handle:
            raw = handle.read()
        temp_path = task["filename"] + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            handle.write(rename_speakers(raw, names))
        os.replace(temp_path, task["filename"])
    except OSError as exc:
        return jsonify({"error": f"Could not update transcript: {exc}"}), 500
    store.update_task(task_id, speaker_names={str(k): v for k, v in names.items()})
    store.append_log(task_id, f"[{task_id}] Speaker names applied: {names}")
    return jsonify({"success": True})


@app.route("/get_file/<task_id>")
def get_file(task_id: str):
    if not is_valid_task_id(task_id):
        return "File not ready or task not found", 404
    task = store.get_task(task_id)
    item_id = request.args.get("item")
    if task and item_id:
        chunk = store.get_chunk(task_id, item_id) or {}
        path = chunk.get("filename")
        if chunk.get("status") == "completed" and path and os.path.exists(path) and is_inside_task(task_id, path):
            return send_file(path, as_attachment=True)
        return "File not ready or task not found", 404
    if (
        not task
        or task.get("status") != "completed"
        or not task.get("filename")
        or not os.path.exists(task["filename"])
        or not is_inside_task(task_id, task["filename"])
    ):
        log_event("HTTP", f"GET /get_file/{task_id} -> 404 status={task.get('status') if task else None} filename={task.get('filename') if task else None}")
        return "File not ready or task not found", 404
    return send_file(task["filename"], as_attachment=True)


def is_inside_task(task_id: str, path: str) -> bool:
    root = os.path.realpath(task_dir(task_id))
    return os.path.realpath(path).startswith(root + os.sep)


class _ZipSink:
    """Write-only stream for zipfile that hands out what was written."""

    def __init__(self):
        self.parts = []
        self.position = 0

    def write(self, data):
        self.parts.append(bytes(data))
        self.position += len(data)
        return len(data)

    def flush(self):
        pass

    def take(self):
        data = b"".join(self.parts)
        self.parts = []
        return data


@app.route("/get_zip/<task_id>")
def get_zip(task_id: str):
    """All downloaded episodes as one ZIP, streamed without a temporary file."""
    import zipfile
    from urllib.parse import quote

    if not is_valid_task_id(task_id):
        return "Task not found", 404
    client = abuse_guard.client_ip(request)
    if abuse_guard.over_limit(store.redis, "zip", client):
        return "Too many requests", 429
    task = store.get_task(task_id)
    if not task or task.get("processing_mode") != batch.BATCH_MODE:
        return "Task not found", 404
    paths = [c["filename"] for c in task.get("chunks") or []
             if c.get("status") == "completed" and c.get("filename") and os.path.exists(c["filename"])
             and is_inside_task(task_id, c["filename"])]
    if not paths:
        return "Nothing downloaded yet", 404

    def generate():
        sink = _ZipSink()
        used_names: dict[str, int] = {}
        with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for path in paths:
                base = os.path.basename(path)
                count = used_names.get(base, 0)
                used_names[base] = count + 1
                if count:
                    stem, ext = os.path.splitext(base)
                    entry_name = f"{stem} ({count + 1}){ext}"
                else:
                    entry_name = base
                with open(path, "rb") as source, archive.open(entry_name, "w", force_zip64=True) as target:
                    while True:
                        block = source.read(1024 * 1024)
                        if not block:
                            break
                        target.write(block)
                        yield sink.take()
        yield sink.take()

    name = " ".join(str(task.get("playlist_title") or "playlist").split())[:80] or "playlist"
    name = "".join("_" if ch in '<>:"/\\|?*' else ch for ch in name) + ".zip"
    return Response(generate(), mimetype="application/zip", headers={
        "Content-Disposition": f"attachment; filename=playlist.zip; filename*=UTF-8''{quote(name)}",
    })


if __name__ == "__main__":
    os.makedirs(TASKS_ROOT, exist_ok=True)
    os.makedirs(SHARED_STORAGE_ROOT, exist_ok=True)
    app.run(debug=False, use_reloader=False, host="0.0.0.0", port=APP_PORT)
