"""MTProto publishing for completed videos.

The Telegram account session is deliberately kept outside the repository.  Only
the node consuming the dedicated Telegram RQ queue needs these settings.
"""

import asyncio
from collections.abc import Callable
import hashlib
import importlib.util
import inspect
import json
import math
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

_UPLOAD_PART_SIZE_BYTES = 512 * 1024
_BIG_FILE_THRESHOLD_BYTES = 10 * 1024 * 1024
_DEFAULT_UPLOAD_CONNECTIONS = 8
_MAX_UPLOAD_CONNECTIONS = 16
_PART_RETRY_ATTEMPTS = 5
_MAX_FLOOD_WAIT_SLEEP_SECONDS = 120


def upload_connections() -> int:
    """Return the configured parallel MTProto upload connection count (1-16)."""
    raw = os.getenv("TELEGRAM_UPLOAD_CONNECTIONS", "").strip()
    if not raw:
        return _DEFAULT_UPLOAD_CONNECTIONS
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_UPLOAD_CONNECTIONS
    return max(1, min(value, _MAX_UPLOAD_CONNECTIONS))


def _has_cryptg() -> bool:
    return importlib.util.find_spec("cryptg") is not None


async def _sleep_interruptible(seconds: float, stop_event: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=max(0.0, seconds))
    except asyncio.TimeoutError:
        pass


async def _open_upload_senders(client, count: int) -> list:
    """Open `count` additional MTProto senders reusing the main DC auth key."""
    from telethon.crypto import AuthKey
    from telethon.network import MTProtoSender

    session = getattr(client, "session", None)
    dc_id = getattr(session, "dc_id", None)
    ip = getattr(session, "server_address", None)
    port = getattr(session, "port", None)
    auth_key = getattr(session, "auth_key", None)
    key_bytes = getattr(auth_key, "key", None)
    if not dc_id or not ip or not port or not key_bytes:
        return []

    async def _connect_one():
        sender = MTProtoSender(AuthKey(key_bytes), loggers=client._log)
        try:
            connection = client._connection(
                ip,
                port,
                dc_id,
                loggers=client._log,
                proxy=client._proxy,
            )
            await sender.connect(connection)
            return sender
        except BaseException:
            try:
                await sender.disconnect()
            except Exception:
                pass
            raise

    results = await asyncio.gather(*(_connect_one() for _ in range(count)), return_exceptions=True)
    senders = [item for item in results if not isinstance(item, BaseException)]
    if len(senders) < 2:
        await asyncio.gather(*(sender.disconnect() for sender in senders), return_exceptions=True)
        return []
    return senders


async def _send_part_with_retries(client, sender, request, stop_event: asyncio.Event) -> None:
    """Upload one part with retries for transient failures and FloodWait."""
    from telethon import errors as telethon_errors

    flood_wait_error = getattr(telethon_errors, "FloodWaitError", ())
    transient_errors = tuple(
        err
        for err in (
            getattr(telethon_errors, "ServerError", None),
            getattr(telethon_errors, "TimedOutError", None),
            ConnectionError,
            OSError,
        )
        if isinstance(err, type) and issubclass(err, BaseException)
    )

    for attempt in range(1, _PART_RETRY_ATTEMPTS + 1):
        if stop_event.is_set():
            return
        try:
            result = await client._call(sender, request)
            if result:
                return
            if attempt >= _PART_RETRY_ATTEMPTS:
                raise RuntimeError("Telegram rejected uploaded file part")
            await _sleep_interruptible(min(8.0, float(2 ** (attempt - 1))), stop_event)
        except flood_wait_error as exc:
            wait_seconds = float(getattr(exc, "seconds", 0) or 0)
            if attempt >= _PART_RETRY_ATTEMPTS or wait_seconds > _MAX_FLOOD_WAIT_SLEEP_SECONDS:
                raise
            await _sleep_interruptible(wait_seconds + 1.0, stop_event)
        except transient_errors:
            if attempt >= _PART_RETRY_ATTEMPTS:
                raise
            await _sleep_interruptible(min(8.0, float(2 ** (attempt - 1))), stop_event)


async def _upload_file_parallel(
    client,
    file_path: str,
    progress_callback: Callable[[int, int], None] | None = None,
    log_callback: Callable[[str], None] | None = None,
    connections: int | None = None,
):
    """Upload a local file over multiple MTProto senders with single-sender fallback."""
    from telethon.tl.functions.upload import SaveBigFilePartRequest, SaveFilePartRequest
    from telethon.tl.types import InputFile, InputFileBig

    file_size = os.path.getsize(file_path)
    if file_size <= 0:
        raise RuntimeError(f"Telegram publication file is empty: {file_path}")

    part_size = _UPLOAD_PART_SIZE_BYTES
    part_count = (file_size + part_size - 1) // part_size
    requested = upload_connections() if connections is None else max(1, min(int(connections), _MAX_UPLOAD_CONNECTIONS))
    worker_count = min(requested, part_count)
    cryptg_label = "yes" if _has_cryptg() else "no"

    def _emit_log(message: str) -> None:
        if log_callback is not None:
            log_callback(message)

    async def _notify_progress(sent: int, total: int) -> None:
        if progress_callback is None:
            return
        result = progress_callback(sent, total)
        if inspect.isawaitable(result):
            await result

    if worker_count <= 1:
        _emit_log(f"Telegram upload: single connection part_size={part_size // 1024}KiB cryptg={cryptg_label}")
        await _notify_progress(0, file_size)
        return await client.upload_file(
            file_path,
            part_size_kb=part_size // 1024,
            progress_callback=progress_callback,
        )

    senders = await _open_upload_senders(client, worker_count)
    if not senders:
        _emit_log(
            f"Telegram upload: fallback to single connection part_size={part_size // 1024}KiB cryptg={cryptg_label}"
        )
        await _notify_progress(0, file_size)
        return await client.upload_file(
            file_path,
            part_size_kb=part_size // 1024,
            progress_callback=progress_callback,
        )

    try:
        _emit_log(
            f"Telegram upload: parallel connections={len(senders)} part_size={part_size // 1024}KiB cryptg={cryptg_label}"
        )
        await _notify_progress(0, file_size)
        file_id = int.from_bytes(os.urandom(8), "big", signed=True)
        is_big = file_size > _BIG_FILE_THRESHOLD_BYTES
        md5_hash = None if is_big else hashlib.md5()
        queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=len(senders) * 2)
        stop_event = asyncio.Event()
        uploaded_bytes = 0

        async def _producer() -> None:
            with open(file_path, "rb") as handle:
                part_index = 0
                while not stop_event.is_set():
                    chunk = await asyncio.to_thread(handle.read, part_size)
                    if not chunk:
                        break
                    if md5_hash is not None:
                        md5_hash.update(chunk)
                    await queue.put((part_index, chunk))
                    part_index += 1
            if not stop_event.is_set():
                for _ in senders:
                    await queue.put(None)

        async def _worker(sender) -> None:
            nonlocal uploaded_bytes
            while not stop_event.is_set():
                item = await queue.get()
                if item is None or stop_event.is_set():
                    break
                part_index, chunk = item
                if is_big:
                    request = SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=part_index,
                        file_total_parts=part_count,
                        bytes=chunk,
                    )
                else:
                    request = SaveFilePartRequest(
                        file_id=file_id,
                        file_part=part_index,
                        bytes=chunk,
                    )
                await _send_part_with_retries(client, sender, request, stop_event)
                if stop_event.is_set():
                    break
                uploaded_bytes += len(chunk)
                await _notify_progress(min(uploaded_bytes, file_size), file_size)

        pending = {
            asyncio.create_task(_producer()),
            *(asyncio.create_task(_worker(sender)) for sender in senders),
        }
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
            first_error: BaseException | None = None
            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None and first_error is None:
                    first_error = exc
            if first_error is not None:
                stop_event.set()
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                raise first_error

        file_name = os.path.basename(file_path)
        if is_big:
            return InputFileBig(id=file_id, parts=part_count, name=file_name)
        return InputFile(
            id=file_id,
            parts=part_count,
            name=file_name,
            md5_checksum=md5_hash.hexdigest(),
        )
    finally:
        await asyncio.gather(*(sender.disconnect() for sender in senders), return_exceptions=True)


def _secure_session_file(session_path: str) -> None:
    for candidate in (session_path, session_path + ".session"):
        if os.path.exists(candidate):
            try:
                os.chmod(candidate, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass


def _credentials() -> tuple[int, str, str]:
    api_id_raw = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
    session_path = os.getenv("TELEGRAM_SESSION_PATH", "/opt/phdownloader/telegram.session").strip()
    if not api_id_raw or not api_hash:
        raise RuntimeError("Telegram is not configured: TELEGRAM_API_ID and TELEGRAM_API_HASH are required")
    try:
        api_id = int(api_id_raw)
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_API_ID must be numeric") from exc
    return api_id, api_hash, session_path


def _settings() -> tuple[int, str, int, str]:
    api_id, api_hash, session_path = _credentials()
    target_chat_id = os.getenv("TELEGRAM_TARGET_CHAT_ID", "").strip()
    if not target_chat_id:
        raise RuntimeError("TELEGRAM_TARGET_CHAT_ID is required to publish videos")
    try:
        numeric_target_chat_id = int(target_chat_id)
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_TARGET_CHAT_ID must be a numeric Telegram chat ID") from exc
    return api_id, api_hash, numeric_target_chat_id, session_path


def notify_chat_id() -> int | str:
    """Private target for operational reports (update checks).

    Defaults to the account's Saved Messages so reports never land in the
    publication channel.  Set TELEGRAM_NOTIFY_CHAT_ID to a numeric ID,
    @username, or "me" to choose another private chat.
    """
    raw = os.getenv("TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    if not raw:
        return "me"
    try:
        return int(raw)
    except ValueError:
        return raw


def caption_for_file(file_path: str) -> str:
    """Turn downloader-style filenames into a readable Telegram caption."""
    title = re.sub(r"^\[SERVER\]\s*", "", Path(file_path).stem, flags=re.IGNORECASE)
    # Site prefixes and quality tokens are useful in a filename but make a
    # poor message title.  Keep the actual human-entered words untouched.
    title = re.sub(
        r"^\s*\[\s*(?:pornhubfans?|phdownloader)(?:[\s_-]+(?:360|480|720|1080|1440|2160)p?|[\s_-]+best)?\s*\][\s_-]*",
        "",
        title,
        flags=re.IGNORECASE,
    )
    title = re.sub(r"^(?:pornhubfans?|phdownloader)[_\s-]+", "", title, flags=re.IGNORECASE)
    title = re.sub(r"(?:^|_)(?:360|480|720|1080|1440|2160)p?(?=_|$)|(?:^|_)best(?=_|$)", "_", title, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", re.sub(r"[_-]+", " ", title)).strip()


def get_video_metadata(file_path: str) -> tuple[float, int, int]:
    """Return duration, width and height without optional Python codecs."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:format=duration",
                "-of",
                "json",
                file_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        data = json.loads(result.stdout)
        stream = data.get("streams", [{}])[0]
        return float(data.get("format", {}).get("duration") or 0), int(stream.get("width") or 1), int(stream.get("height") or 1)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, json.JSONDecodeError):
        return 1.0, 1, 1


def score_video_frame(file_path: str, seek_seconds: float) -> float | None:
    """Score a frame by usable exposure and contrast without extra libraries."""
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-ss",
                f"{seek_seconds:.3f}",
                "-i",
                file_path,
                "-frames:v",
                "1",
                "-vf",
                "scale=160:-2,format=gray",
                "-f",
                "rawvideo",
                "-",
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        pixels = result.stdout
        if result.returncode != 0 or not pixels:
            return None
        pixel_count = len(pixels)
        average = sum(pixels) / pixel_count
        variance = max(0.0, (sum(value * value for value in pixels) / pixel_count) - (average * average))
        contrast = math.sqrt(variance)
        width = 160
        height = pixel_count // width
        if height < 3 or height * width != pixel_count:
            return None
        # A focused frame contains stronger high-frequency edges than one in
        # defocus or motion blur. Use the mean absolute Laplacian so no extra
        # image-processing dependency is needed.
        laplacian_sum = 0
        laplacian_count = 0
        for row in range(1, height - 1):
            row_offset = row * width
            for column in range(1, width - 1):
                index = row_offset + column
                laplacian_sum += abs(
                    (4 * pixels[index])
                    - pixels[index - 1]
                    - pixels[index + 1]
                    - pixels[index - width]
                    - pixels[index + width]
                )
                laplacian_count += 1
        sharpness = laplacian_sum / laplacian_count if laplacian_count else 0.0
        # Dark intros, white slates and flat frames receive a strong penalty.
        exposure = min(average, 255.0 - average) / 127.5
        return sharpness * (0.5 + (contrast / 255.0)) * max(0.0, exposure)
    except (OSError, subprocess.TimeoutExpired):
        return None


def choose_thumbnail_seek(file_path: str, duration: float) -> float:
    """Pick the most informative central frame, excluding intros and endings."""
    if duration <= 0:
        return 3.0
    candidates = [duration * position for position in (0.30, 0.40, 0.50, 0.60)]
    scored_candidates = [(score_video_frame(file_path, seek), seek) for seek in candidates]
    valid_candidates = [(score, seek) for score, seek in scored_candidates if score is not None]
    if valid_candidates:
        return max(valid_candidates, key=lambda item: item[0])[1]
    return duration * 0.40


def build_video_thumbnail(file_path: str, seek_seconds: float) -> str | None:
    """Create a compact JPEG thumbnail required for Telegram's video tile."""
    fd, thumbnail_path = tempfile.mkstemp(prefix="telegram-thumb-", suffix=".jpg", dir=os.path.dirname(file_path))
    os.close(fd)
    try:
        # Telegram accepts JPEG thumbnails up to 320 px and 200 KiB. Try the
        # least compressed image first, then only reduce quality if necessary.
        for quality in (2, 3, 4, 6, 8, 10):
            result = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-ss",
                    f"{seek_seconds:.3f}",
                    "-i",
                    file_path,
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=320:-2",
                    "-q:v",
                    str(quality),
                    thumbnail_path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
            if result.returncode == 0 and os.path.getsize(thumbnail_path) <= 200 * 1024:
                return thumbnail_path
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        os.remove(thumbnail_path)
    except OSError:
        pass
    return None


async def _publish_video_async(
    file_path: str,
    progress_callback: Callable[[int, int], None] | None = None,
    log_callback: Callable[[str], None] | None = None,
) -> int:
    from telethon import TelegramClient
    from telethon.tl.types import DocumentAttributeVideo

    api_id, api_hash, target_chat_id, session_path = _settings()
    if not os.path.isfile(file_path):
        raise RuntimeError(f"Telegram publication file does not exist: {file_path}")
    session_parent = os.path.dirname(session_path)
    if session_parent:
        os.makedirs(session_parent, exist_ok=True)
    duration, width, height = get_video_metadata(file_path)
    thumbnail_path = build_video_thumbnail(file_path, choose_thumbnail_seek(file_path, duration))
    client = TelegramClient(session_path, api_id, api_hash)
    await client.connect()
    _secure_session_file(session_path)
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram account is not authorized; complete telegram_auth.py first")
        uploaded_file = await _upload_file_parallel(
            client,
            file_path,
            progress_callback=progress_callback,
            log_callback=log_callback,
        )
        # Do not pass progress_callback here: the video is already uploaded, so
        # Telethon would report the tiny thumbnail upload and overwrite progress.
        message = await client.send_file(
            target_chat_id,
            uploaded_file,
            caption=caption_for_file(file_path),
            mime_type="video/mp4",
            thumb=thumbnail_path,
            attributes=[
                DocumentAttributeVideo(
                    duration=max(1, int(round(duration))),
                    w=max(1, width),
                    h=max(1, height),
                    supports_streaming=True,
                )
            ],
            supports_streaming=True,
            force_document=False,
        )
        return int(message.id)
    finally:
        await client.disconnect()
        _secure_session_file(session_path)
        if thumbnail_path:
            try:
                os.remove(thumbnail_path)
            except OSError:
                pass


async def _send_text_async(text: str, chat_id: int | str | None = None) -> int:
    from telethon import TelegramClient

    api_id, api_hash, session_path = _credentials()
    if chat_id is None:
        chat_id = notify_chat_id()
    session_parent = os.path.dirname(session_path)
    if session_parent:
        os.makedirs(session_parent, exist_ok=True)
    client = TelegramClient(session_path, api_id, api_hash)
    await client.connect()
    _secure_session_file(session_path)
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram account is not authorized; complete telegram_auth.py first")
        message = await client.send_message(chat_id, text)
        return int(message.id)
    finally:
        await client.disconnect()
        _secure_session_file(session_path)


def send_message(text: str, chat_id: int | str | None = None) -> int:
    """Send one plain text message to a private chat (default: Saved Messages)."""
    return asyncio.run(_send_text_async(text, chat_id))


def publish_video(
    file_path: str,
    progress_callback: Callable[[int, int], None] | None = None,
    log_callback: Callable[[str], None] | None = None,
) -> int:
    return asyncio.run(
        _publish_video_async(
            file_path,
            progress_callback=progress_callback,
            log_callback=log_callback,
        )
    )
