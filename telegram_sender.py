"""MTProto publishing for completed videos.

The Telegram account session is deliberately kept outside the repository.  Only
the node consuming the dedicated Telegram RQ queue needs these settings.
"""

import asyncio
from collections.abc import Callable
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


async def _publish_video_async(file_path: str, progress_callback: Callable[[int, int], None] | None = None) -> int:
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
        message = await client.send_file(
            target_chat_id,
            file_path,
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
            progress_callback=progress_callback,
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


def publish_video(file_path: str, progress_callback: Callable[[int, int], None] | None = None) -> int:
    return asyncio.run(_publish_video_async(file_path, progress_callback=progress_callback))
