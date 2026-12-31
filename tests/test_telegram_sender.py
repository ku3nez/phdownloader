import asyncio
import hashlib
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import telegram_sender


class _FakeFloodWaitError(Exception):
    def __init__(self, seconds: int = 0):
        super().__init__(f"Flood wait {seconds}s")
        self.seconds = seconds


class _FakeServerError(Exception):
    pass


class _FakeTimedOutError(Exception):
    pass


class _FakeSaveBigFilePartRequest:
    def __init__(self, file_id: int, file_part: int, file_total_parts: int, bytes: bytes):
        self.file_id = file_id
        self.file_part = file_part
        self.file_total_parts = file_total_parts
        self.bytes = bytes


class _FakeSaveFilePartRequest:
    def __init__(self, file_id: int, file_part: int, bytes: bytes):
        self.file_id = file_id
        self.file_part = file_part
        self.bytes = bytes


class _FakeInputFileBig:
    def __init__(self, id: int, parts: int, name: str):
        self.id = id
        self.parts = parts
        self.name = name


class _FakeInputFile:
    def __init__(self, id: int, parts: int, name: str, md5_checksum: str):
        self.id = id
        self.parts = parts
        self.name = name
        self.md5_checksum = md5_checksum


class _FakeDocumentAttributeVideo:
    def __init__(self, duration: int, w: int, h: int, supports_streaming: bool = False):
        self.duration = duration
        self.w = w
        self.h = h
        self.supports_streaming = supports_streaming


class _FakeSender:
    def __init__(self, sender_id: int):
        self.sender_id = sender_id
        self.disconnected = False

    async def disconnect(self):
        self.disconnected = True


class _FakeClient:
    def __init__(self, call_handler=None, fallback_result=None):
        self._call_handler = call_handler
        self._fallback_result = fallback_result or _FakeInputFileBig(1, 1, "fallback.mp4")
        self.uploaded_parts = {}
        self.senders_used = set()
        self.fallback_calls = []
        self.calls = 0

    async def _call(self, sender, request):
        self.calls += 1
        self.senders_used.add(sender.sender_id)
        if self._call_handler is not None:
            result = await self._call_handler(sender, request, self.calls)
            if not result:
                return result
        self.uploaded_parts[request.file_part] = request
        return True

    async def upload_file(self, file_path: str, part_size_kb: int = 512, progress_callback=None):
        self.fallback_calls.append((file_path, part_size_kb, progress_callback))
        size = os.path.getsize(file_path)
        if progress_callback:
            progress_callback(size, size)
        return self._fallback_result


def _fake_telethon_modules(client_cls=None):
    telethon = types.ModuleType("telethon")
    if client_cls is not None:
        telethon.TelegramClient = client_cls

    errors = types.ModuleType("telethon.errors")
    errors.FloodWaitError = _FakeFloodWaitError
    errors.ServerError = _FakeServerError
    errors.TimedOutError = _FakeTimedOutError
    telethon.errors = errors

    tl = types.ModuleType("telethon.tl")
    tl_functions = types.ModuleType("telethon.tl.functions")
    tl_upload = types.ModuleType("telethon.tl.functions.upload")
    tl_upload.SaveBigFilePartRequest = _FakeSaveBigFilePartRequest
    tl_upload.SaveFilePartRequest = _FakeSaveFilePartRequest

    tl_types = types.ModuleType("telethon.tl.types")
    tl_types.InputFileBig = _FakeInputFileBig
    tl_types.InputFile = _FakeInputFile
    tl_types.DocumentAttributeVideo = _FakeDocumentAttributeVideo

    return {
        "telethon": telethon,
        "telethon.errors": errors,
        "telethon.tl": tl,
        "telethon.tl.functions": tl_functions,
        "telethon.tl.functions.upload": tl_upload,
        "telethon.tl.types": tl_types,
    }


class TelegramSenderTests(unittest.TestCase):
    def test_upload_connections_parsing_and_clamping(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TELEGRAM_UPLOAD_CONNECTIONS", None)
            self.assertEqual(telegram_sender.upload_connections(), 8)
        with mock.patch.dict(os.environ, {"TELEGRAM_UPLOAD_CONNECTIONS": "4"}, clear=False):
            self.assertEqual(telegram_sender.upload_connections(), 4)
        with mock.patch.dict(os.environ, {"TELEGRAM_UPLOAD_CONNECTIONS": "invalid"}, clear=False):
            self.assertEqual(telegram_sender.upload_connections(), 8)
        with mock.patch.dict(os.environ, {"TELEGRAM_UPLOAD_CONNECTIONS": "0"}, clear=False):
            self.assertEqual(telegram_sender.upload_connections(), 1)
        with mock.patch.dict(os.environ, {"TELEGRAM_UPLOAD_CONNECTIONS": "99"}, clear=False):
            self.assertEqual(telegram_sender.upload_connections(), 16)

    def test_parallel_big_file_upload(self):
        data = os.urandom(10 * 1024 + 321)
        part_size = 1024
        expected_parts = (len(data) + part_size - 1) // part_size
        senders = [_FakeSender(i) for i in range(4)]
        progress_events = []
        logs = []

        async def handler(_sender, _request, _call_num):
            await asyncio.sleep(0.005)
            return True

        client = _FakeClient(call_handler=handler)
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
            tmp.write(data)
            tmp_path = tmp.name

        try:
            with (
                mock.patch.dict(sys.modules, _fake_telethon_modules()),
                mock.patch.object(telegram_sender, "_UPLOAD_PART_SIZE_BYTES", part_size),
                mock.patch.object(telegram_sender, "_BIG_FILE_THRESHOLD_BYTES", 4096),
                mock.patch.object(
                    telegram_sender,
                    "_open_upload_senders",
                    new=mock.AsyncMock(return_value=senders),
                ),
            ):
                result = asyncio.run(
                    telegram_sender._upload_file_parallel(
                        client,
                        tmp_path,
                        progress_callback=lambda sent, total: progress_events.append((sent, total)),
                        log_callback=logs.append,
                        connections=4,
                    )
                )
        finally:
            os.remove(tmp_path)

        self.assertIsInstance(result, _FakeInputFileBig)
        self.assertEqual(result.parts, expected_parts)
        self.assertEqual(result.name, os.path.basename(tmp_path))
        self.assertEqual(sorted(client.uploaded_parts.keys()), list(range(expected_parts)))
        self.assertTrue(all(isinstance(req, _FakeSaveBigFilePartRequest) for req in client.uploaded_parts.values()))
        reassembled = b"".join(client.uploaded_parts[i].bytes for i in range(expected_parts))
        self.assertEqual(reassembled, data)
        self.assertGreater(len(client.senders_used), 1)
        self.assertEqual(progress_events[0], (0, len(data)))
        self.assertEqual(progress_events[-1], (len(data), len(data)))
        sent_values = [sent for sent, _ in progress_events]
        self.assertEqual(sent_values, sorted(sent_values))
        self.assertTrue(all(sender.disconnected for sender in senders))
        self.assertTrue(any("parallel connections=4" in line for line in logs))

    def test_parallel_small_file_upload_md5(self):
        data = os.urandom(3 * 1024 + 17)
        part_size = 1024
        expected_parts = (len(data) + part_size - 1) // part_size
        senders = [_FakeSender(i) for i in range(2)]
        client = _FakeClient()

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
            tmp.write(data)
            tmp_path = tmp.name

        try:
            with (
                mock.patch.dict(sys.modules, _fake_telethon_modules()),
                mock.patch.object(telegram_sender, "_UPLOAD_PART_SIZE_BYTES", part_size),
                mock.patch.object(telegram_sender, "_BIG_FILE_THRESHOLD_BYTES", 10 * 1024),
                mock.patch.object(
                    telegram_sender,
                    "_open_upload_senders",
                    new=mock.AsyncMock(return_value=senders),
                ),
            ):
                result = asyncio.run(telegram_sender._upload_file_parallel(client, tmp_path, connections=2))
        finally:
            os.remove(tmp_path)

        self.assertIsInstance(result, _FakeInputFile)
        self.assertEqual(result.parts, expected_parts)
        self.assertEqual(result.md5_checksum, hashlib.md5(data).hexdigest())
        self.assertTrue(all(isinstance(req, _FakeSaveFilePartRequest) for req in client.uploaded_parts.values()))
        self.assertTrue(all(sender.disconnected for sender in senders))

    def test_retries_transient_and_flood_wait_errors(self):
        data = b"a" * 3072
        senders = [_FakeSender(0), _FakeSender(1)]
        attempts = {"part0": 0, "part1": 0}

        async def handler(_sender, request, _call_num):
            if request.file_part == 0:
                attempts["part0"] += 1
                if attempts["part0"] == 1:
                    raise _FakeServerError("temporary 500")
                if attempts["part0"] == 2:
                    raise _FakeFloodWaitError(0)
            if request.file_part == 1:
                attempts["part1"] += 1
                if attempts["part1"] == 1:
                    raise _FakeTimedOutError("timeout")
            return True

        client = _FakeClient(call_handler=handler)
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
            tmp.write(data)
            tmp_path = tmp.name

        try:
            with (
                mock.patch.dict(sys.modules, _fake_telethon_modules()),
                mock.patch.object(telegram_sender, "_UPLOAD_PART_SIZE_BYTES", 1024),
                mock.patch.object(telegram_sender, "_BIG_FILE_THRESHOLD_BYTES", 512),
                mock.patch.object(
                    telegram_sender,
                    "_open_upload_senders",
                    new=mock.AsyncMock(return_value=senders),
                ),
                mock.patch.object(
                    telegram_sender,
                    "_sleep_interruptible",
                    new=mock.AsyncMock(return_value=None),
                ),
            ):
                result = asyncio.run(telegram_sender._upload_file_parallel(client, tmp_path, connections=2))
        finally:
            os.remove(tmp_path)

        self.assertIsInstance(result, _FakeInputFileBig)
        self.assertEqual(attempts["part0"], 3)
        self.assertEqual(attempts["part1"], 2)
        self.assertEqual(sorted(client.uploaded_parts.keys()), [0, 1, 2])
        self.assertTrue(all(sender.disconnected for sender in senders))

    def test_cancellation_propagates_and_disconnects_senders(self):
        class _CancelledError(Exception):
            pass

        data = b"x" * (8 * 1024)
        senders = [_FakeSender(i) for i in range(3)]
        client = _FakeClient()

        def on_progress(sent, _total):
            if sent > 0:
                raise _CancelledError("cancelled")

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
            tmp.write(data)
            tmp_path = tmp.name

        try:
            with (
                mock.patch.dict(sys.modules, _fake_telethon_modules()),
                mock.patch.object(telegram_sender, "_UPLOAD_PART_SIZE_BYTES", 1024),
                mock.patch.object(telegram_sender, "_BIG_FILE_THRESHOLD_BYTES", 2048),
                mock.patch.object(
                    telegram_sender,
                    "_open_upload_senders",
                    new=mock.AsyncMock(return_value=senders),
                ),
            ):
                with self.assertRaises(_CancelledError):
                    asyncio.run(
                        telegram_sender._upload_file_parallel(
                            client,
                            tmp_path,
                            progress_callback=on_progress,
                            connections=3,
                        )
                    )
        finally:
            os.remove(tmp_path)

        self.assertTrue(all(sender.disconnected for sender in senders))

    def test_fallback_to_client_upload_file(self):
        data = b"z" * 2048
        expected_handle = _FakeInputFileBig(99, 2, "fallback.mp4")
        client = _FakeClient(fallback_result=expected_handle)
        logs = []

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
            tmp.write(data)
            tmp_path = tmp.name

        try:
            with (
                mock.patch.dict(sys.modules, _fake_telethon_modules()),
                mock.patch.object(telegram_sender, "_UPLOAD_PART_SIZE_BYTES", 1024),
                mock.patch.object(
                    telegram_sender,
                    "_open_upload_senders",
                    new=mock.AsyncMock(return_value=[]),
                ),
            ):
                res_no_senders = asyncio.run(
                    telegram_sender._upload_file_parallel(client, tmp_path, log_callback=logs.append, connections=4)
                )
                res_single = asyncio.run(
                    telegram_sender._upload_file_parallel(client, tmp_path, log_callback=logs.append, connections=1)
                )
        finally:
            os.remove(tmp_path)

        self.assertIs(res_no_senders, expected_handle)
        self.assertIs(res_single, expected_handle)
        self.assertEqual(len(client.fallback_calls), 2)
        self.assertTrue(any("fallback to single connection" in line for line in logs))
        self.assertTrue(any("single connection part_size=" in line for line in logs))

    def test_publish_video_async_omits_progress_callback_on_send_file(self):
        captured = {}
        uploaded_handle = _FakeInputFileBig(123, 5, "sample.mp4")

        class _FakeTelegramClient:
            def __init__(self, _session, _api_id, _api_hash):
                pass

            async def connect(self):
                pass

            async def is_user_authorized(self):
                return True

            async def send_file(self, chat_id, file, **kwargs):
                captured["chat_id"] = chat_id
                captured["file"] = file
                captured["kwargs"] = kwargs
                return types.SimpleNamespace(id=777)

            async def disconnect(self):
                pass

        with tempfile.TemporaryDirectory() as tmpdir:
            video_path = os.path.join(tmpdir, "sample_720p.mp4")
            thumb_path = os.path.join(tmpdir, "thumb.jpg")
            with open(video_path, "wb") as handle:
                handle.write(b"video")
            with open(thumb_path, "wb") as handle:
                handle.write(b"jpg")

            with (
                mock.patch.dict(sys.modules, _fake_telethon_modules(_FakeTelegramClient)),
                mock.patch.object(
                    telegram_sender,
                    "_settings",
                    return_value=(1, "hash", -100123456, os.path.join(tmpdir, "tg.session")),
                ),
                mock.patch.object(telegram_sender, "get_video_metadata", return_value=(12.4, 1280, 720)),
                mock.patch.object(telegram_sender, "choose_thumbnail_seek", return_value=4.0),
                mock.patch.object(telegram_sender, "build_video_thumbnail", return_value=thumb_path),
                mock.patch.object(
                    telegram_sender,
                    "_upload_file_parallel",
                    new=mock.AsyncMock(return_value=uploaded_handle),
                ) as mock_upload,
            ):
                msg_id = asyncio.run(
                    telegram_sender._publish_video_async(
                        video_path,
                        progress_callback=lambda _s, _t: None,
                        log_callback=lambda _m: None,
                    )
                )

            self.assertFalse(os.path.exists(thumb_path))

        self.assertEqual(msg_id, 777)
        mock_upload.assert_awaited_once()
        self.assertEqual(captured["chat_id"], -100123456)
        self.assertIs(captured["file"], uploaded_handle)
        kwargs = captured["kwargs"]
        self.assertNotIn("progress_callback", kwargs)
        self.assertEqual(kwargs["mime_type"], "video/mp4")
        self.assertEqual(kwargs["thumb"], thumb_path)
        self.assertTrue(kwargs["supports_streaming"])
        self.assertFalse(kwargs["force_document"])
        self.assertEqual(len(kwargs["attributes"]), 1)
        attr = kwargs["attributes"][0]
        self.assertIsInstance(attr, _FakeDocumentAttributeVideo)
        self.assertEqual((attr.duration, attr.w, attr.h, attr.supports_streaming), (12, 1280, 720, True))


if __name__ == "__main__":
    unittest.main()
