import yt_dlp
import sys
import os
import traceback
import time
import threading
from dotenv import load_dotenv
import builtins

from asr_routing import (
    DEFAULT_WHISPER_MODEL,
    LANG_DETECT_WHISPER_MODEL,
    asr_engine_for_language,
    normalize_language,
    normalize_whisper_model,
)
from media_urls import is_threads_url, is_youtube_url, pornhub_domain
import youtube_egress

def safe_print(*args, **kwargs):
    try:
        builtins.print(*args, **kwargs)
    except UnicodeEncodeError:
        safe_args = [
            str(arg).encode('ascii', errors='replace').decode('ascii')
            for arg in args
        ]
        builtins.print(*safe_args, **kwargs)

print = safe_print

# Load environment variables
load_dotenv()
try:
    from yt_dlp.networking.impersonate import ImpersonateTarget
    import curl_cffi
except ImportError:
    ImpersonateTarget = None

def get_media_duration(file_path):
    """Get media duration in seconds using ffprobe."""
    import subprocess
    try:
        cmd = [
            'ffprobe', 
            '-v', 'error', 
            '-show_entries', 'format=duration', 
            '-of', 'default=noprint_wrappers=1:nokey=1', 
            file_path
        ]
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True, startupinfo=startupinfo)
        duration_str = result.stdout.strip()
        if duration_str:
            return float(duration_str)
    except Exception as e:
        print(f"Error getting duration with ffprobe: {e}")
    return 0.0

ASR_ONNX_MODELS = {
    'gigaam': os.getenv('ASR_GIGAAM_MODEL', 'gigaam-v4-e2e-rnnt'),
    'parakeet': os.getenv('ASR_PARAKEET_MODEL', 'nemo-parakeet-tdt-0.6b-v3'),
}
# Parakeet's full-precision weights need about 2.4 GB of RAM, so it defaults to
# int8; GigaAM is small enough to run in full precision.
ASR_ONNX_QUANTIZATION = {
    'gigaam': os.getenv('ASR_GIGAAM_QUANTIZATION', '').strip() or None,
    'parakeet': os.getenv('ASR_PARAKEET_QUANTIZATION', 'int8').strip() or None,
}


def asr_cpu_threads():
    threads_env = os.getenv('WHISPER_CPU_THREADS')
    return int(threads_env) if threads_env and threads_env.isdigit() else 2


def _clock(seconds):
    """Short human readable duration: 4:06:29 or 12:05."""
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def _heartbeat(label, progress, stop_event, interval=10.0):
    """Report that a slow step is still running where ffmpeg gives no progress."""
    import threading

    started = time.monotonic()

    def run():
        while not stop_event.wait(interval):
            if not progress:
                return
            try:
                progress(f"{label} ({int(time.monotonic() - started)}s elapsed)")
            except Exception:
                return

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _decode_audio_progress(audio_path, total_duration=0, progress_callback=None, check_cancel=None):
    """Decode audio to 16 kHz mono float32 with a visible progress line.

    faster_whisper's decode_audio() runs ffmpeg silently, so a multi-hour
    recording spends minutes in "Preparing audio..." without one update.
    """
    import subprocess
    import threading
    import numpy as np

    def report(message):
        if progress_callback:
            progress_callback({'type': 'status', 'msg': message})

    cmd = [
        'ffmpeg', '-nostdin', '-threads', '0', '-i', str(audio_path), '-vn',
        '-f', 'f32le', '-ac', '1', '-ar', '16000', '-loglevel', 'error',
        '-progress', 'pipe:2', '-',
    ]
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    total = float(total_duration or 0)
    last_report = [0.0]
    stderr_tail = []

    def read_progress():
        for raw in process.stderr:
            line = raw.decode('utf-8', 'replace').strip()
            if not line:
                continue
            if line.startswith('out_time_us='):
                try:
                    position = int(line.split('=', 1)[1]) / 1_000_000
                except (ValueError, IndexError):
                    continue
                now = time.monotonic()
                if now - last_report[0] < 2.0:
                    continue
                last_report[0] = now
                if total > 0:
                    report(f"Preparing audio: {_clock(position)} / {_clock(total)}")
                else:
                    report(f"Preparing audio... {_clock(position)} decoded")
            else:
                stderr_tail.append(line)
                if len(stderr_tail) > 20:
                    stderr_tail.pop(0)

    reader = threading.Thread(target=read_progress, daemon=True)
    reader.start()
    buffer = bytearray()
    try:
        while True:
            block = process.stdout.read(1 << 20)
            if not block:
                break
            buffer.extend(block)
            if check_cancel and check_cancel():
                process.kill()
                raise Exception("Transcription cancelled by user")
        process.wait()
    finally:
        try:
            process.stdout.close()
        except OSError:
            pass
    reader.join(timeout=1)
    if process.returncode != 0:
        detail = stderr_tail[-1] if stderr_tail else f"exit code {process.returncode}"
        raise RuntimeError(f"ffmpeg could not decode the audio: {detail}")
    return np.frombuffer(buffer, dtype=np.float32)


def detect_language(audio_path, max_seconds=300, progress=None):
    """Detect the spoken language with Whisper from the start of the media.

    Returns (language, probability, top_candidates). ``progress`` receives
    status strings so the UI is not silent while the model loads.
    """
    import subprocess
    import tempfile
    import threading
    from faster_whisper import WhisperModel
    from faster_whisper.audio import decode_audio

    def report(message):
        if progress:
            progress(message)

    fd, sample_path = tempfile.mkstemp(prefix='langdetect-', suffix='.wav')
    os.close(fd)
    try:
        report("Detecting language: extracting a 5-minute sample...")
        subprocess.run(
            ['ffmpeg', '-y', '-v', 'error', '-i', audio_path, '-t', str(max_seconds), '-vn', '-ac', '1', '-ar', '16000', sample_path],
            check=True, capture_output=True, timeout=300,
        )
        report("Detecting language: decoding the sample...")
        samples = decode_audio(sample_path, sampling_rate=16000)
    finally:
        try:
            os.remove(sample_path)
        except OSError:
            pass
    report("Detecting language: loading the Whisper model...")
    stop = threading.Event()
    _heartbeat("Detecting language: still loading the model", report, stop)
    try:
        model = WhisperModel(LANG_DETECT_WHISPER_MODEL, device='cpu', compute_type='int8', cpu_threads=asr_cpu_threads())
    finally:
        stop.set()
    report("Detecting language: analysing the sample...")
    stop = threading.Event()
    _heartbeat("Detecting language: still analysing the sample", report, stop)
    try:
        language, probability, candidates = model.detect_language(samples, vad_filter=True, language_detection_segments=4)
    finally:
        stop.set()
    return language, float(probability), [(code, float(prob)) for code, prob in candidates[:3]]


def _onnx_asr_segments(engine, audio, cpu_threads, timestamps=False):
    """Yield segments (start, end, text) from GigaAM or Parakeet via ONNX Runtime."""
    import onnx_asr
    import onnxruntime as rt

    options = rt.SessionOptions()
    options.intra_op_num_threads = cpu_threads
    options.inter_op_num_threads = 1
    model = onnx_asr.load_model(ASR_ONNX_MODELS[engine], quantization=ASR_ONNX_QUANTIZATION[engine], sess_options=options)
    vad = onnx_asr.load_vad('silero', sess_options=options)
    adapter = model.with_vad(vad, max_speech_duration_s=25)
    if timestamps:
        adapter = adapter.with_timestamps()
    # batch_size=1: padding segments to a common length makes CPU inference
    # about three times slower than recognising them one by one.
    return adapter.recognize(audio, sample_rate=16000, batch_size=1)


def _segment_words(segment):
    """Words with absolute start times, used to split speaker turns."""
    words = getattr(segment, 'words', None)
    if words:  # faster-whisper with word_timestamps
        return [{'t': float(w.start), 'w': w.word.strip()} for w in words if w.word.strip()]
    tokens = getattr(segment, 'tokens', None)
    stamps = getattr(segment, 'timestamps', None)
    if tokens and stamps and len(tokens) == len(stamps) and isinstance(tokens[0], str):
        # onnx-asr: sub-word tokens, a leading space starts a word; times
        # are relative to the segment.
        result = []
        for token, stamp in zip(tokens, stamps):
            if not result or token.startswith(' '):
                result.append({'t': float(segment.start) + float(stamp), 'w': token.strip()})
            else:
                result[-1]['w'] += token
        return [w for w in result if w['w']]
    text = (segment.text or '').strip()
    return [{'t': float(segment.start), 'w': text}] if text else []


def transcribe_with_whisper(audio_path, output_path, structured=True, model_size='small', total_duration=0, progress_callback=None, check_cancel=None, return_segments=False, language=None, diarize=False, embeddings_path=None, tone=False):
    """Transcribe an audio file.

    Russian goes to GigaAM, Parakeet's European languages to Parakeet and
    everything else (including Belarusian) to Whisper. `language` is an ISO
    code or "auto"; `model_size` only applies to the Whisper engine.
    """
    def status(msg):
        print(msg)
        if progress_callback:
            progress_callback({'type': 'status', 'msg': msg})

    status("Preparing audio...")

    from faster_whisper import WhisperModel
    from faster_whisper.audio import decode_audio
    import numpy as np
    import logging
    import threading
    import queue
    import time

    # Configure faster_whisper logger capture to send logs to the client
    fw_logger = logging.getLogger("faster_whisper")
    original_level = fw_logger.level
    fw_logger.setLevel(logging.INFO)

    class TaskLogHandler(logging.Handler):
        def __init__(self, callback):
            super().__init__()
            self.callback = callback
        def emit(self, record):
            try:
                msg = self.format(record)
                if self.callback:
                    self.callback({'type': 'status', 'msg': f"[Whisper] {msg}"})
            except:
                pass

    handler = TaskLogHandler(progress_callback)
    handler.setFormatter(logging.Formatter('%(message)s'))
    fw_logger.addHandler(handler)

    try:
        language = normalize_language(language)
        if language == 'auto':
            status("Detecting language...")
            try:
                language, probability, candidates = detect_language(audio_path, progress=status)
                top = ", ".join(f"{code} {prob:.2f}" for code, prob in candidates)
                status(f"[ASR] Detected language '{language}' with probability {probability:.2f} ({top})")
            except Exception as e:
                status(f"[ASR] Language detection failed, Whisper will detect it itself: {e}")
        engine = asr_engine_for_language(language)

        # Load and decode audio to 16000Hz mono float32
        try:
            audio_samples = _decode_audio_progress(
                audio_path,
                total_duration=total_duration,
                progress_callback=progress_callback,
                check_cancel=check_cancel,
            )

            # Check peak amplitude and auto-amplify if too quiet
            peak = np.max(np.abs(audio_samples)) if len(audio_samples) > 0 else 0.0
            if 0.0 < peak < 0.15:
                scale = 0.8 / peak
                audio_samples = audio_samples * scale
                status(f"Auto-amplified quiet audio in-memory by factor of {scale:.2f} (+{20 * np.log10(scale):.1f} dB)")
        except Exception as e:
            status(f"Error preparing audio, falling back to original file path: {e}")
            audio_samples = audio_path

        if check_cancel and check_cancel():
            raise Exception("Transcription cancelled before model init")

        cpu_threads = asr_cpu_threads()
        segments = None
        if engine != 'whisper':
            try:
                status(f"Initializing ASR model: engine={engine}, model={ASR_ONNX_MODELS[engine]}, language={language}, threads={cpu_threads}")
                segments = _onnx_asr_segments(engine, audio_samples, cpu_threads, timestamps=diarize)
            except Exception as e:
                status(f"WARNING: {engine} is unavailable ({e}); falling back to Whisper")
                engine = 'whisper'
        if engine == 'whisper':
            whisper_model = normalize_whisper_model(model_size)
            status(f"Initializing Whisper Model: size={whisper_model}, language={language}, threads={cpu_threads}, compute=int8")
            model = WhisperModel(whisper_model, device="cpu", compute_type="int8", cpu_threads=cpu_threads)
            segments, _ = model.transcribe(audio_samples, beam_size=5, vad_filter=True, language=None if language == 'auto' else language, word_timestamps=diarize)

        if check_cancel and check_cancel():
            raise Exception("Transcription cancelled after model init")

        status(f"Transcribing audio with {engine} (Voice Activity Detection enabled)...")
        status("[ASR] Transcription iterator created, waiting for first segment...")

        segment_queue = queue.Queue()
        worker_error = []
        worker_done = threading.Event()

        def collect_segments():
            try:
                for segment in segments:
                    segment_queue.put(segment)
            except Exception as exc:
                worker_error.append(exc)
            finally:
                worker_done.set()

        worker = threading.Thread(target=collect_segments, daemon=True)
        worker.start()

        segments_data = []
        with open(output_path, "w", encoding="utf-8") as f:
            first_segment = True
            last_logged_percent = -1.0
            first_segment_seen = False
            wait_started_at = time.monotonic()
            last_heartbeat_at = wait_started_at
            while True:
                try:
                    segment = segment_queue.get(timeout=5)
                except queue.Empty:
                    now = time.monotonic()
                    if worker_done.is_set():
                        break
                    if progress_callback and now - last_heartbeat_at >= 15:
                        elapsed = int(now - wait_started_at)
                        progress_callback({
                            'type': 'status',
                            'msg': f"[ASR] Still processing, no segments emitted yet ({elapsed}s elapsed)"
                                if not first_segment_seen else
                                f"[ASR] Still processing remaining audio ({elapsed}s since transcription started)"
                        })
                        last_heartbeat_at = now
                    if check_cancel and check_cancel():
                        raise Exception("Transcription cancelled while waiting for ASR output")
                    continue

                if not first_segment_seen and progress_callback:
                    elapsed = int(time.monotonic() - wait_started_at)
                    progress_callback({'type': 'status', 'msg': f"[ASR] First segment received after {elapsed}s"})
                first_segment_seen = True
                text_part = (segment.text or "").strip()
                if text_part:
                    entry = {
                        'start': float(segment.start),
                        'end': float(segment.end),
                        'text': text_part,
                    }
                    if diarize:
                        entry['words'] = _segment_words(segment)
                    segments_data.append(entry)

                    if structured:
                        timestamp = f"[{int(segment.start // 60):02d}:{int(segment.start % 60):02d}] "
                        f.write(f"{timestamp}{text_part}\n")
                        if text_part.endswith(('.', '!', '?')):
                            f.write("\n")
                    else:
                        if not first_segment:
                            f.write(" ")
                        f.write(text_part)
                        first_segment = False

                # Send progress update based on audio duration
                if progress_callback and total_duration > 0:
                    percent = min(99.0, (segment.end / total_duration) * 100.0)
                    cur_min, cur_sec = int(segment.end // 60), int(segment.end % 60)
                    tot_min, tot_sec = int(total_duration // 60), int(total_duration % 60)
                    progress_callback({
                        'type': 'progress',
                        'percentage': percent,
                        'status_msg': f"Transcribing: {cur_min:02d}:{cur_sec:02d} / {tot_min:02d}:{tot_sec:02d}"
                    })
                    # Log progress to the text console if it changes by >= 1% or it's the first segment
                    if percent - last_logged_percent >= 1.0 or last_logged_percent < 0:
                        progress_callback({
                            'type': 'status',
                            'msg': f"Progress: {cur_min:02d}:{cur_sec:02d} / {tot_min:02d}:{tot_sec:02d} ({percent:.1f}%)"
                        })
                        last_logged_percent = percent

                if check_cancel and check_cancel():
                    print(f"Stopping transcription loop for user request")
                    raise Exception("Transcription cancelled by user")

            if worker_error:
                raise worker_error[0]

        if diarize and embeddings_path:
            if isinstance(audio_samples, np.ndarray):
                from diarization import compute_embeddings, save_embeddings
                try:
                    import segmentation
                    status("[Speakers] Finding speaker turns...")
                    result = segmentation.analyse(audio_samples, cpu_threads, check_cancel, status)
                    segmentation.save(embeddings_path, result)
                    status(f"[Speakers] Saved {len(result['embeddings'])} voice fingerprints")
                except Exception as exc:
                    if 'cancelled' in str(exc).lower():
                        raise
                    status(f"WARNING: speaker turn model failed ({exc}); using simple voice windows")
                    windows, embeddings = compute_embeddings(
                        audio_samples, [(s['start'], s['end']) for s in segments_data], cpu_threads, check_cancel, status)
                    save_embeddings(embeddings_path, windows, embeddings)
                    status(f"[Speakers] Saved {len(windows)} voice fingerprints")
            else:
                status("WARNING: audio could not be decoded in memory; speaker separation skipped")

        if tone and isinstance(audio_samples, np.ndarray):
            # Free the recognition model before loading the emotion model.
            segments = None
            model = None
            import gc
            gc.collect()
            from tone import segment_tones
            status("[Speakers] Listening to the tone of voice...")
            for entry, value in zip(segments_data, segment_tones(audio_samples, segments_data, cpu_threads, check_cancel, status)):
                entry['tone'] = value

        if progress_callback:
            progress_callback({'type': 'status', 'msg': "Transcription complete."})
    except Exception as e:
        if progress_callback:
            progress_callback({'type': 'status', 'msg': f"Transcription error: {str(e)}"})
        raise e
    finally:
        try:
            fw_logger.removeHandler(handler)
            fw_logger.setLevel(original_level)
        except:
            pass

    if return_segments:
        return segments_data
    return output_path

# YouTube adds AI-dubbed audio tracks (e.g. English over a Russian video) and a
# plain bitrate filter can pick one of them. Prefer the original track, without
# the dynamic-range-compressed (DRC) variant; other sites fall through.
ORIGINAL_AUDIO = '[format_note*=original][format_id!*=drc]'


def _has_site_extractor(url):
    """True when yt-dlp has a dedicated (non-generic) extractor for url."""
    try:
        from yt_dlp.extractor import gen_extractor_classes
        return any(ie.ie_key() != 'Generic' and ie.suitable(url) for ie in gen_extractor_classes())
    except Exception:
        return True


def _private_cookie_copy(path):
    import glob
    import shutil
    import tempfile

    folder = os.path.join(tempfile.gettempdir(), 'phd-cookies')
    os.makedirs(folder, mode=0o700, exist_ok=True)
    for old in glob.glob(os.path.join(folder, '*.txt')):
        try:
            if time.time() - os.path.getmtime(old) > 6 * 3600:
                os.remove(old)
        except OSError:
            pass
    copy = os.path.join(folder, f'{os.getpid()}.txt')
    try:
        shutil.copyfile(path, copy)
        os.chmod(copy, 0o600)
        return copy
    except OSError:
        return path


def _download_staging_dir():
    """Local scratch directory for one download.

    yt-dlp writes the media stream block by block; when the destination is the
    shared GlusterFS mount every block waits for the network filesystem and the
    transfer stalls for seconds at a time. Fetching into local scratch and
    copying the finished file once keeps the download smooth.
    """
    import shutil
    import tempfile

    root = os.getenv('PHD_DOWNLOAD_TMP_DIR') or '/var/tmp/phd-downloads'
    try:
        os.makedirs(root, mode=0o700, exist_ok=True)
        now = time.time()
        for name in os.listdir(root):
            stale = os.path.join(root, name)
            try:
                if now - os.path.getmtime(stale) > 24 * 3600:
                    shutil.rmtree(stale, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        root = None
    try:
        return tempfile.mkdtemp(prefix='phd-download-', dir=root)
    except OSError:
        return tempfile.mkdtemp(prefix='phd-download-')


def _move_staged_download(staging_dir, output_path, progress_callback=None, check_cancel=None):
    """Copy a finished download from local scratch into the task directory."""
    import shutil

    names = sorted(
        name for name in os.listdir(staging_dir)
        if os.path.isfile(os.path.join(staging_dir, name))
    )
    if not names:
        raise RuntimeError("Download finished without output file")

    total = sum(os.path.getsize(os.path.join(staging_dir, name)) for name in names)
    copied = 0
    started = time.monotonic()
    last_report = 0.0
    for name in names:
        src = os.path.join(staging_dir, name)
        dst = os.path.join(output_path, name)
        with open(src, 'rb') as read_from, open(dst, 'wb') as write_to:
            while True:
                if check_cancel and check_cancel():
                    raise Exception("Download cancelled by user")
                block = read_from.read(4 * 1024 * 1024)
                if not block:
                    break
                write_to.write(block)
                copied += len(block)
                now = time.monotonic()
                if progress_callback and now - last_report >= 5:
                    last_report = now
                    share = (copied / total * 100.0) if total else 0.0
                    progress_callback({
                        'type': 'status',
                        'msg': f"Moving the download to shared storage: {share:.0f}% "
                               f"({copied // 1048576} / {total // 1048576} MiB)",
                    })
        try:
            shutil.copystat(src, dst)
        except OSError:
            pass
        try:
            os.remove(src)
        except OSError:
            pass
    if progress_callback:
        progress_callback({
            'type': 'status',
            'msg': f"Download stored in shared storage ({total // 1048576} MiB in {int(time.monotonic() - started)}s)",
        })


def _is_geo_restricted(exc):
    """True when the extractor reports the video is blocked in this exit's country."""
    text = str(exc).lower()
    return any(marker in text for marker in (
        "geo restriction",
        "not available from your location",
        "not available in your country",
        "geo-blocked",
    ))


def _format_speed(bytes_per_second):
    """Render a byte rate like yt-dlp does (``2.51MiB/s``); None means unknown."""
    if bytes_per_second is None or bytes_per_second < 0:
        return 'N/A'
    value = float(bytes_per_second)
    for unit in ('B/s', 'KiB/s', 'MiB/s', 'GiB/s'):
        if value < 1024 or unit == 'GiB/s':
            return f"{value:.2f}{unit}"
        value /= 1024


def download_media(url, output_path='downloads', quality='720', media_type='video', structured=True, model_size='base', progress_callback=None, metadata_callback=None, check_cancel=None, audio_language=None, filename_prefix='', egress_blocked=None, egress_event=None, transcode_audio=True):
    """Download one URL.  ``egress_blocked``/``egress_event`` let a worker share
    YouTube block state between jobs (see ``youtube_egress``)."""
    if not os.path.exists(output_path):
        os.makedirs(output_path)

    import re
    def clean_vtt(vtt_path, structured=True):
        """Simple parser to convert VTT to clean text with optional timestamps."""
        import re
        clean_lines = []
        last_timestamp = ""
        
        try:
            with open(vtt_path, 'r', encoding='utf-8') as f:
                for line in f:
                    # Look for timestamp line: 00:00:05.120 --> 00:00:10.000
                    ts_match = re.search(r'(\d{2}):(\d{2}):(\d{2})\.\d{3} -->', line)
                    if ts_match:
                        h, m, s = ts_match.groups()
                        if int(h) > 0:
                            last_timestamp = f"[{h}:{m}:{s}] "
                        else:
                            last_timestamp = f"[{m}:{s}] "
                        continue

                    line = line.strip()
                    # Skip numeric lines and VTT headers
                    if not line or line.isdigit() or line.upper() == 'WEBVTT' or line.startswith('NOTE'):
                        continue
                    
                    # If we have a timestamp for this line, use it
                    if structured and last_timestamp:
                        clean_lines.append(f"{last_timestamp}{line}")
                        last_timestamp = "" # Use it once per block
                        # Add paragraph break if line ends with sentence terminator
                        if line.endswith(('.', '!', '?')):
                            clean_lines.append("")
                    elif not structured:
                        # Just append text
                        if clean_lines and not clean_lines[-1].endswith(' '):
                            clean_lines.append(" " + line)
                        else:
                            clean_lines.append(line)
                    else:
                        # Structured but no timestamp available for this line yet
                        clean_lines.append(line)

            return ("\n" if structured else " ").join(clean_lines)
        except Exception as e:
            return f"Error cleaning VTT: {e}"

    def strip_ansi(text):
        ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
        return ansi_escape.sub('', text)

    class YdlLogger:
        def debug(self, msg):
            if msg.startswith('[download]') and '%' in msg:
                return
            if progress_callback:
                progress_callback({'type': 'status', 'msg': strip_ansi(msg)})
        def warning(self, msg):
            if progress_callback:
                progress_callback({'type': 'status', 'msg': f"WARNING: {strip_ansi(msg)}"})
        def error(self, msg):
            print(f"yt-dlp ERROR: {msg}")
            if progress_callback:
                progress_callback({'type': 'status', 'msg': f"ERROR: {strip_ansi(msg)}"})

    # yt-dlp reports the gap between two progress callbacks as "speed"; with
    # several fragments in flight those gaps are uneven (35KiB/s one moment,
    # 3MiB/s the next), so the UI showed a rate that never matched reality.
    # Average the bytes over the last few seconds instead.
    speed_samples = {}
    speed_lock = threading.Lock()

    def smoothed_speed(d):
        downloaded = d.get('downloaded_bytes')
        if downloaded is None:
            return None
        now = time.monotonic()
        key = d.get('filename') or d.get('tmpfilename') or ''
        with speed_lock:
            samples = speed_samples.setdefault(key, [])
            samples.append((now, downloaded))
            while samples and now - samples[0][0] > 5.0:
                samples.pop(0)
            first_time, first_bytes = samples[0]
            elapsed = now - first_time
            if elapsed < 1.5 or downloaded < first_bytes:
                return None
            return (downloaded - first_bytes) / elapsed

    reported_meta = [False]

    def hook(d):
        if d['status'] == 'downloading':
            if metadata_callback and not reported_meta[0]:
                info_dict = d.get('info_dict') or {}
                meta_title = info_dict.get('title')
                meta_duration = info_dict.get('duration')
                if meta_title or meta_duration is not None:
                    reported_meta[0] = True
                    payload = {}
                    if meta_title:
                        payload['title'] = meta_title
                    if meta_duration is not None:
                        payload['duration'] = meta_duration
                    try:
                        metadata_callback(payload)
                    except Exception:
                        pass
            if progress_callback:
                # Extract details and strip ANSI codes
                p_str = strip_ansi(d.get('_percent_str', '0%')).replace('%', '').strip()
                try:
                    percentage = float(p_str)
                except ValueError:
                    percentage = 0.0

                smoothed = smoothed_speed(d)
                progress_info = {
                    'type': 'progress',
                    'percentage': percentage,
                    'speed': _format_speed(smoothed) if smoothed is not None else strip_ansi(d.get('_speed_str', 'N/A')),
                    'downloaded': strip_ansi(d.get('_downloaded_bytes_str', 'N/A')),
                    'total': strip_ansi(d.get('_total_bytes_str', d.get('_total_bytes_estimate_str', 'N/A'))),
                    'eta': strip_ansi(d.get('_eta_str', 'N/A'))
                }
                progress_callback(progress_info)
            
            if check_cancel and check_cancel():
                raise Exception("Download cancelled by user")

    configured_cookie_file = os.getenv('YT_DLP_COOKIE_FILE')
    cookie_file = configured_cookie_file or 'cookies.txt'
    cookies_browser = os.getenv('YT_DLP_COOKIES_BROWSER')
    # Comma-separated; yt-dlp uses the first available runtime. deno is its
    # preferred runtime, node is the fallback (yt-dlp needs node >= 22).
    js_runtimes = [item.strip() for item in os.getenv('YT_DLP_JS_RUNTIME', 'deno,node').split(',') if item.strip()]
    proxy = os.getenv('YT_DLP_PROXY')  # e.g. socks5://127.0.0.1:1080 or http://host:port
    # YouTube may answer the node's own IP with a bot check. deploy/phdownloader-yt-tunnel
    # provides SOCKS exits through other PHD nodes; download_media tries them in
    # order and falls over on a bot check, 403, 429 or a network timeout.
    fragment_concurrency_raw = os.getenv('YT_DLP_CONCURRENT_FRAGMENT_DOWNLOADS', '4')
    try:
        fragment_concurrency = int(fragment_concurrency_raw)
    except ValueError:
        fragment_concurrency = 4
    fragment_concurrency = max(1, min(fragment_concurrency, 32))

    active_cookie_file = cookie_file if cookie_file and os.path.exists(cookie_file) else None
    if active_cookie_file:
        # The cookie file is shared by all nodes and refreshed by the cookie
        # keeper; yt-dlp writes cookies back, so each job uses its own copy.
        active_cookie_file = _private_cookie_copy(active_cookie_file)
    if configured_cookie_file and not active_cookie_file:
        msg = f"WARNING: Configured cookie file is unavailable: {configured_cookie_file}. Continuing without cookies."
        print(msg)
        if progress_callback:
            progress_callback({'type': 'status', 'msg': msg})

    # Validate that the browser cookie DB actually exists before trying to use it
    # (fails on VPS/servers where the browser is not installed)
    active_cookies_browser = None
    if cookies_browser:
        import glob
        browser_paths = {
            'chrome': [
                os.path.expanduser('~/.config/google-chrome'),
                os.path.expanduser('~/.config/chromium'),
                os.path.expandvars('%LOCALAPPDATA%/Google/Chrome/User Data'),
            ],
            'firefox': [
                os.path.expanduser('~/.mozilla/firefox'),
                os.path.expandvars('%APPDATA%/Mozilla/Firefox/Profiles'),
            ],
            'chromium': [
                os.path.expanduser('~/.config/chromium'),
            ],
        }
        browser_key = cookies_browser.lower()
        paths_to_check = browser_paths.get(browser_key, [])
        browser_available = any(os.path.exists(p) for p in paths_to_check)
        if browser_available:
            active_cookies_browser = cookies_browser
            print(f"Using browser cookies from: {cookies_browser}")
        else:
            print(f"WARNING: Browser '{cookies_browser}' not found on this system, skipping browser cookies.")
            if progress_callback:
                progress_callback({'type': 'status', 'msg': f"WARNING: Browser '{cookies_browser}' not found, trying without browser cookies..."})

    is_youtube = is_youtube_url(url)
    ph_domain = pornhub_domain(url)
    is_ph = ph_domain is not None

    import shutil
    has_aria2 = shutil.which('aria2c') is not None
    # Googlevideo signed URLs can reject aria2c with HTTP 403. Use yt-dlp's
    # native downloader for all YouTube media; it retains the extractor's
    # headers and request handling. For other sites, aria2c remains useful for
    # direct HTTP files while native downloaders handle HLS/DASH fragments.
    # aria2c is a separate program and follows links/redirects outside
    # url_guard's socket check, so arbitrary sites use yt-dlp's own
    # downloader; aria2c stays for PornHub's fixed CDN only.
    use_aria2 = has_aria2 and is_ph
    if use_aria2:
        print("Using aria2c for direct HTTP downloads; native downloader for HLS/DASH streams")

    ydl_opts = {
        'external_downloader': {
            'default': 'aria2c',
            'm3u8': 'native',
            'dash': 'native',
        } if use_aria2 else None,
        'external_downloader_args': {
            'aria2c': ['-x', '16', '-s', '16', '-k', '1M', '--min-split-size=1M']
        } if use_aria2 else None,
        'noplaylist': True,
        'quiet': False,
        'logger': YdlLogger(),
        # HLS videos such as PornHub streams use the native fragment downloader;
        # aria2 cannot increase their transfer concurrency.
        'concurrent_fragment_downloads': fragment_concurrency,
        'retries': 30,
        'fragment_retries': 30,
        'retry_sleep_functions': {'http': lambda n: 5 * 2 ** n},
        'socket_timeout': 60,
        'nocontinue': False,
        'hls_prefer_native': True,
        'nocheckcertificate': os.getenv('YT_DLP_NO_CHECK_CERTIFICATE', 'false').lower() == 'true',
        'ignoreerrors': False,
        'log_t_steps': True,
        'extractor_args': {
            'youtube': {
                'skip': ['po_token'] if active_cookie_file or active_cookies_browser else []
            }
        } if is_youtube else (
            {
                'pornhub': {
                    'age_verified': ['1'],
                }
            } if is_ph else {}
        ),
        # curl_cffi (impersonation) opens its own sockets, outside url_guard's
        # check; use it only for the sites that need it.
        'impersonate': ImpersonateTarget.from_str('chrome') if ImpersonateTarget and (is_youtube or is_ph) else None,
        'http_headers': {
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'none',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
            'Referer': 'https://www.youtube.com/' if is_youtube else (f'https://www.{ph_domain}/' if is_ph else url),
        },
        'progress_hooks': [hook],
        'cookiesfrombrowser': (active_cookies_browser,) if active_cookies_browser and not active_cookie_file else None,
        'cookiefile': active_cookie_file,
        'js_runtimes': {runtime: {} for runtime in js_runtimes} or None,
        'remote_components': ['ejs:github'],
    }
    max_download_bytes = int(os.getenv('MAX_DOWNLOAD_BYTES', 4 * 1024 ** 3))
    if max_download_bytes > 0:
        ydl_opts['max_filesize'] = max_download_bytes

    # Audio track: the chosen dub (exact language, then the same base
    # language), otherwise the original track rather than an automatic dub.
    audio_prefs = [ORIGINAL_AUDIO]
    language = re.sub(r'[^A-Za-z0-9-]', '', str(audio_language or ''))
    if language:
        base = language.split('-')[0]
        audio_prefs = [f'[language={language}][format_id!*=drc]', f'[language^={base}][format_id!*=drc]', ORIGINAL_AUDIO]

    if media_type == 'audio':
        # Handle audio quality selection (bitrate)
        if quality and quality.isdigit():
            audio_bitrate = quality
        else:
            audio_bitrate = '192' # Default
            
        # Prefer quality up to the selected bitrate to save bandwidth
        ydl_opts['format'] = '/'.join(
            [alt for pref in audio_prefs for alt in (f'bestaudio[abr<={audio_bitrate}]{pref}', f'bestaudio{pref}')]
            + [f'bestaudio[abr<={audio_bitrate}]', 'bestaudio[ext=m4a]', 'bestaudio', 'best[height<=360]', 'best']
        )
        if transcode_audio:
            ydl_opts['postprocessors'] = [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': audio_bitrate,
            }]
        ydl_opts['outtmpl'] = os.path.join(output_path, '%(title)s_audio.%(ext)s')
    else:
        # Format mapping for better control
        if quality == 'best':
            format_str = '/'.join(
                [alt for pref in audio_prefs for alt in (f'bestvideo[ext=mp4]+bestaudio[ext=m4a]{pref}', f'bestvideo+bestaudio{pref}')]
                + ['bestvideo[ext=mp4]+bestaudio[ext=m4a]', 'bestvideo+bestaudio', 'best']
            )
        else:
            # Prefer MP4 video + M4A audio so yt-dlp does not fall back to a low progressive format.
            format_str = '/'.join(
                [alt for pref in audio_prefs for alt in (
                    f'bestvideo[ext=mp4][height<={quality}]+bestaudio[ext=m4a]{pref}',
                    f'bestvideo[height<={quality}]+bestaudio{pref}',
                )]
            ) + '/' + (
                f'bestvideo[ext=mp4][height<={quality}]+bestaudio[ext=m4a]/'
                f'bestvideo[height<={quality}]+bestaudio/'
                f'best[ext=mp4][height<={quality}]/best[height<={quality}]'
            )

        quality_suffix = f"_{quality}p" if quality != 'best' else "_best"
        ydl_opts['format'] = format_str
        ydl_opts['outtmpl'] = os.path.join(output_path, f'%(title)s{quality_suffix}.%(ext)s')
        ydl_opts['merge_output_format'] = 'mp4'

    if media_type == 'subtitles':
        # Prepare for subtitle extraction only
        ydl_opts['writesubtitles'] = True
        ydl_opts['writeautomaticsubtitles'] = True
        ydl_opts['subtitleslangs'] = ['ru', 'en']
        ydl_opts['skip_download'] = True
        ydl_opts['outtmpl'] = os.path.join(output_path, '%(title)s.%(ext)s')
    
    if media_type == 'transcript':
        # Prepare for whisper transcription - we need the audio; use low quality to save weight
        ydl_opts['format'] = '/'.join(
            [alt for pref in audio_prefs for alt in (f'bestaudio[abr<=64]{pref}', f'bestaudio{pref}')]
            + ['bestaudio[abr<=64]', 'bestaudio[ext=m4a]', 'bestaudio', 'best']
        )
        ydl_opts['postprocessors'] = [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'mp3',
            'preferredquality': '128',
        }]
        ydl_opts['outtmpl'] = os.path.join(output_path, '%(title)s_audio.%(ext)s')

    if filename_prefix:
        safe_prefix = str(filename_prefix).replace('%', '%%').replace('/', '_').replace('\\', '_')
        ydl_opts['outtmpl'] = ydl_opts['outtmpl'].replace('%(title)s', safe_prefix + '%(title)s')

    from_threads = is_threads_url(url)
    if from_threads:
        # yt-dlp has no Threads extractor: read the post ourselves and hand
        # yt-dlp the direct MP4 link with the post's title.
        from threads_extractor import resolve_threads_post
        post = resolve_threads_post(url, proxy=proxy)
        if len(post['video_urls']) > 1 and progress_callback:
            progress_callback({'type': 'status', 'msg': f"Threads post has {len(post['video_urls'])} videos; downloading the first one."})
        if progress_callback:
            progress_callback({'type': 'status', 'msg': f"[threads] {post['code']}: found video, title: {post['title']}"})
        if metadata_callback and post.get('title'):
            try:
                metadata_callback({'title': post['title']})
            except Exception:
                pass
        url = post['video_urls'][0]
        literal_title = post['title'].replace('%', '%%')
        ydl_opts['outtmpl'] = ydl_opts['outtmpl'].replace('%(title)s', literal_title)
        # A direct file has one format without height metadata, so the usual
        # height filters would reject it.
        ydl_opts['format'] = 'bestaudio/best' if media_type in ('audio', 'transcript') else 'best'
        ydl_opts['http_headers']['Referer'] = 'https://www.threads.com/'

    if not from_threads and not is_youtube and not is_ph and not _has_site_extractor(url):
        # No yt-dlp extractor for this site: look for a player the page
        # builds with JavaScript (stream address hidden in base64 etc.).
        from page_media import resolve
        found = resolve(url, proxy=proxy)
        if found:
            if progress_callback:
                progress_callback({'type': 'status', 'msg': f"[page] found the player's stream, title: {found['title']}"})
            if metadata_callback and found.get('title'):
                try:
                    metadata_callback({'title': found['title']})
                except Exception:
                    pass
            url = found['url']
            literal_title = found['title'].replace('%', '%%').replace('/', '_')
            ydl_opts['outtmpl'] = ydl_opts['outtmpl'].replace('%(title)s', literal_title)
            ydl_opts['http_headers']['Referer'] = found['referer']
            if media_type in ('audio', 'transcript'):
                ydl_opts['format'] = 'bestaudio/best'
            elif quality and quality != 'best':
                ydl_opts['format'] = f'best[height<={quality}]/best'
            else:
                ydl_opts['format'] = 'best'

    # Fetch into local scratch space and copy the finished files to
    # output_path once; yt-dlp never writes block by block to GlusterFS.
    staging_dir = _download_staging_dir()
    ydl_opts['outtmpl'] = os.path.join(staging_dir, os.path.basename(ydl_opts['outtmpl']))

    geo_fallback_egresses = []
    if is_youtube:
        egress_candidates = youtube_egress.load(blocked=egress_blocked)
    else:
        egress_candidates = [youtube_egress.Egress("direct", proxy)]
        try:
            geo_fallback_egresses = [
                item for item in youtube_egress.parse(os.getenv("YT_DLP_YOUTUBE_PROXIES", ""))
                if item.proxy != proxy
            ]
        except ValueError:
            geo_fallback_egresses = []

    info = None
    ydl_instance = None
    failures = {}
    last_error = ""
    geo_fallback_added = False
    index = 0
    while index < len(egress_candidates):
        egress = egress_candidates[index]
        is_last = index == len(egress_candidates) - 1
        ydl_opts['proxy'] = egress.proxy
        if egress.proxy and not youtube_egress.probe(egress.proxy):
            failures[egress.name] = "tunnel-down"
            last_error = f"{egress.label}: SOCKS tunnel is not listening"
            msg = f"YouTube egress {egress.label}: tunnel is down; trying the next egress" if is_youtube else f"Egress {egress.label}: tunnel is down; trying the next egress"
            print(msg)
            if progress_callback:
                progress_callback({'type': 'status', 'msg': msg})
            if egress_event and is_youtube:
                egress_event(egress.name, "down", "tunnel-down")
            index += 1
            continue
        if is_youtube and len(egress_candidates) > 1:
            msg = f"YouTube egress: {egress.label}"
            print(msg)
            if progress_callback:
                progress_callback({'type': 'status', 'msg': msg})
        elif not is_youtube and geo_fallback_added:
            msg = f"Geo-restriction fallback egress: {egress.label}"
            print(msg)
            if progress_callback:
                progress_callback({'type': 'status', 'msg': msg})
        retry_without_cookies = False
        fatal = False
        for attempt in range(3):
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    ydl_instance = ydl
                    requested_formats = info.get('requested_formats') or []
                    if requested_formats:
                        selected = "+".join(str(item.get("format_id")) for item in requested_formats if item.get("format_id"))
                    else:
                        selected = str(info.get("format_id") or "unknown")
                    msg = f"Selected format: {selected}, ext={info.get('ext')}"
                    print(msg)
                    if progress_callback:
                        progress_callback({'type': 'status', 'msg': msg})
                    break
            except Exception as e:
                error_str = str(e)
                lower_error = error_str.lower()
                reason = youtube_egress.blocked_reason(e) if is_youtube else None
                if reason:
                    # This exit is blocked: do not spend the remaining attempts
                    # on it, move to the next candidate right away.
                    failures[egress.name] = reason
                    last_error = f"{egress.label}: {reason}: {error_str}"
                    msg = f"YouTube egress {egress.label} answered {reason}; trying the next egress"
                    print(msg)
                    if progress_callback:
                        progress_callback({'type': 'status', 'msg': msg})
                    if egress_event and is_youtube:
                        egress_event(egress.name, "blocked" if youtube_egress.is_policy(reason) else "down", reason)
                    info = None
                    break
                if not is_youtube and _is_geo_restricted(e):
                    if not geo_fallback_added and geo_fallback_egresses:
                        geo_fallback_added = True
                        egress_candidates.extend(geo_fallback_egresses)
                        # aria2c cannot use SOCKS5 peer tunnels.
                        ydl_opts['external_downloader'] = None
                        ydl_opts['external_downloader_args'] = None
                    if index < len(egress_candidates) - 1:
                        failures[egress.name] = "geo-restricted"
                        last_error = error_str
                        msg = f"Geo-restricted on {egress.label}; trying another server egress..."
                        print(msg)
                        if progress_callback:
                            progress_callback({'type': 'status', 'msg': msg})
                        info = None
                        break
                if attempt == 0 and ydl_opts.get('impersonate') and ('Impersonate target' in error_str or 'curl_cffi' in error_str):
                    print("WARNING: Impersonation is not available on this system. Retrying without impersonation...")
                    if progress_callback:
                        progress_callback({'type': 'status', 'msg': "WARNING: Impersonation not supported. Retrying..."})
                    ydl_opts['impersonate'] = None
                    continue
                if (
                    is_youtube
                    and not retry_without_cookies
                    and (
                        'cookies are no longer valid' in lower_error
                        or 'failed to extract any player response' in lower_error
                        or 'http error 403' in lower_error
                    )
                    and (ydl_opts.get('cookiefile') or ydl_opts.get('cookiesfrombrowser'))
                ):
                    print("WARNING: YouTube cookies appear invalid. Retrying without cookies...")
                    if progress_callback:
                        progress_callback({'type': 'status', 'msg': "WARNING: YouTube cookies appear invalid. Retrying without cookies..."})
                    ydl_opts['cookiefile'] = None
                    ydl_opts['cookiesfrombrowser'] = None
                    ydl_opts['extractor_args'] = {'youtube': {}}
                    retry_without_cookies = True
                    continue
                if (
                    is_youtube
                    and attempt < 2
                    and ('failed to extract any player response' in lower_error or 'failed to parse json' in lower_error)
                ):
                    delay = 2 * (attempt + 1)
                    print(f"WARNING: Transient YouTube extraction failure. Retrying in {delay}s...")
                    if progress_callback:
                        progress_callback({'type': 'status', 'msg': f"WARNING: Transient YouTube extraction failure. Retrying in {delay}s..."})
                    time.sleep(delay)
                    continue

                error_msg = f"{error_str}"
                if not error_msg.strip():
                    error_msg = f"Unknown Error: {type(e).__name__}"

                # Provide helpful hints for common errors
                if is_youtube and ('confirm you' in error_msg and 'not a bot' in error_msg):
                    error_msg = (
                        "YouTube rejected this server's IP (\"Sign in to confirm you're not a bot\").\n"
                        "All configured YouTube egress candidates failed; check the tunnels "
                        "(YT_DLP_YOUTUBE_PROXIES) or provide fresh cookies.txt."
                    )
                elif 'HTTP Error 403' in error_msg or 'Forbidden' in error_msg:
                    if is_ph:
                        error_msg = (
                            "HTTP Error 403: PornHub requires browser cookies for access.\n"
                            "Set YT_DLP_COOKIES_BROWSER=chrome (or firefox) in your .env file, "
                            "or export cookies to cookies.txt and set YT_DLP_COOKIE_FILE=cookies.txt"
                        )
                    elif is_youtube:
                        error_msg = (
                            "HTTP Error 403: YouTube refused the media stream.\n"
                            "Usually yt-dlp is outdated (YouTube changes often): update it with "
                            "pip install -U --pre 'yt-dlp[default,curl-cffi]'. If it persists, refresh cookies.txt."
                        )

                full_tb = traceback.format_exc()
                print(f"DOWNLOAD EXCEPTION CAUGHT (egress={egress.name}):\n{full_tb}")

                failures[egress.name] = "error"
                last_error = error_msg
                if progress_callback and is_last:
                    progress_callback({'type': 'status', 'msg': f"ERROR: {error_msg}"})
                    progress_callback({'type': 'status', 'msg': "Check server console for full traceback."})
                info = None
                # This is the job, not the exit, so trying another exit would
                # only repeat the same error.
                fatal = True
                break
        if info is not None:
            if egress_event and is_youtube:
                egress_event(egress.name, "ok", "")
            break
        if fatal:
            break
        index += 1

    if info is None:
        import shutil
        shutil.rmtree(staging_dir, ignore_errors=True)
        if is_youtube:
            # Propagate to the RQ job so the worker can mark the exits that
            # answered and hand the job to another node (bounded by
            # YOUTUBE_MAX_HANDOFFS). Returning None would mask the cause.
            raise youtube_egress.YouTubeEgressError(egress_candidates, failures, last_error)
        # Propagate the extractor error to the RQ job. Returning None masks
        # the actual cause with the misleading "without output file" error.
        raise RuntimeError(last_error or "Download failed")

    import shutil
    try:
        _move_staged_download(staging_dir, output_path, progress_callback, check_cancel)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    if info and ydl_instance:
        if metadata_callback:
            metadata_callback(info)
        filename = os.path.join(output_path, os.path.basename(ydl_instance.prepare_filename(info)))
        
        if media_type == 'subtitles':
            # Check for subtitles
            subtitle_files = []
            base_name, _ = os.path.splitext(filename)
            for f in os.listdir(output_path):
                if f.startswith(os.path.basename(base_name)) and f.endswith('.vtt'):
                    subtitle_files.append(os.path.join(output_path, f))
            
            if subtitle_files:
                transcript_path = base_name + "_subtitles.txt"
                clean_text = clean_vtt(subtitle_files[0], structured=structured)
                with open(transcript_path, 'w', encoding='utf-8') as f:
                    f.write(clean_text)
                for f in subtitle_files:
                    try: os.remove(f)
                    except: pass
                return os.path.abspath(transcript_path)
            else:
                raise Exception("No subtitles found on YouTube for this video.")

        if media_type == 'transcript':
            # Use Whisper on the downloaded audio
            base, _ = os.path.splitext(filename)
            if os.path.exists(base + '.mp3'):
                filename = base + '.mp3'
            
            transcript_path = base + "_transcript.txt"
            if progress_callback:
                progress_callback({'type': 'status', 'msg': 'Preparing audio file...'})
            
            duration = info.get('duration', 0)
            transcribe_with_whisper(filename, transcript_path, structured=structured, model_size=model_size, total_duration=duration, progress_callback=progress_callback, check_cancel=check_cancel)
            
            # Cleanup audio file after transcription
            try: os.remove(filename)
            except: pass
            
            return os.path.abspath(transcript_path)

        if media_type == 'audio':
            # Extension will be .mp3 after post-processing
            base, _ = os.path.splitext(filename)
            if os.path.exists(base + '.mp3'):
                filename = base + '.mp3'
        else:
            # If it was merged, the extension might have changed to mp4
            if not os.path.exists(filename):
                base, _ = os.path.splitext(filename)
                if os.path.exists(base + '.mp4'):
                    filename = base + '.mp4'
        return os.path.abspath(filename)

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python downloader.py <URL> [type: video|audio|transcript]")
        # Default for testing if no URL provided
        video_url = "https://www.youtube.com/watch?v=w2OC_0P3HJk"
        media_type = "video"
        print(f"Using default test URL: {video_url}")
    else:
        video_url = sys.argv[1]
        media_type = sys.argv[2] if len(sys.argv) > 2 else "video"
    
    download_media(video_url, media_type=media_type)
