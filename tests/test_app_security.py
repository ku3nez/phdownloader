import unittest
from unittest import mock

try:
    import app as phd_app
except ImportError:
    phd_app = None


@unittest.skipIf(phd_app is None, "flask/redis dependencies not installed")
class AppSecurityTests(unittest.TestCase):
    def setUp(self):
        self.client = phd_app.app.test_client()

    def test_is_valid_task_id(self):
        self.assertTrue(phd_app.is_valid_task_id("11111111-2222-3333-4444-555555555555"))
        for bad in ("../etc/passwd", "not-a-uuid", "11111111222233334444555555555555"):
            self.assertFalse(phd_app.is_valid_task_id(bad))

    def test_invalid_task_id_returns_404(self):
        with mock.patch.object(phd_app.abuse_guard, "is_banned", return_value=False):
            self.assertEqual(self.client.get("/progress/not-a-uuid").status_code, 404)
            self.assertEqual(self.client.get("/get_file/not-a-uuid").status_code, 404)
            self.assertEqual(self.client.get("/get_zip/not-a-uuid").status_code, 404)
            self.assertEqual(self.client.post("/cancel/not-a-uuid").status_code, 404)
            self.assertEqual(self.client.post("/speakers/not-a-uuid").status_code, 404)

    def test_security_headers_present(self):
        res = self.client.get("/robots.txt")
        self.assertEqual(res.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(res.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("default-src 'self'", res.headers.get("Content-Security-Policy", ""))

    def test_cancel_task_cancels_child_chunks(self):
        task_id = "11111111-2222-3333-4444-555555555555"
        fake_task = {
            "rq_job_id": "parent-job",
            "telegram_job_id": None,
            "chunks": [
                {"chunk_id": "item-000", "status": "queued", "rq_job_id": "child-0"},
                {"chunk_id": "item-001", "status": "completed", "rq_job_id": "child-1"},
            ],
        }
        with (
            mock.patch.object(phd_app.abuse_guard, "is_banned", return_value=False),
            mock.patch.object(phd_app.abuse_guard, "over_limit", return_value=False),
            mock.patch.object(phd_app.store, "get_task", return_value=fake_task),
            mock.patch.object(phd_app.store, "cancel_task", return_value=True),
            mock.patch.object(phd_app.store, "cancel_job") as cancel_job,
            mock.patch.object(phd_app.store, "update_chunk") as update_chunk,
            mock.patch.object(phd_app.store, "append_log"),
            mock.patch.object(phd_app, "remove_active_marker"),
        ):
            res = self.client.post(f"/cancel/{task_id}")
        self.assertEqual(res.status_code, 200)
        cancelled_jobs = [call.args[0] for call in cancel_job.call_args_list]
        self.assertIn("parent-job", cancelled_jobs)
        self.assertIn("child-0", cancelled_jobs)
        self.assertIn("child-1", cancelled_jobs)
        update_chunk.assert_called_once_with(task_id, "item-000", status="cancelled", last_status="Task cancelled by user")

    def test_health_includes_diagnostics(self):
        with (
            mock.patch.object(phd_app.store.redis, "ping", return_value=True),
            mock.patch.object(phd_app.store, "get_queue_worker_counts", return_value={"default": 1}),
            mock.patch.object(phd_app.os.path, "isdir", return_value=True),
            mock.patch.object(phd_app.os, "access", return_value=True),
        ):
            res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertIn("disk", data)
        self.assertEqual(data["workers"], {"default": 1})

    def test_chunked_upload_lifecycle_and_abort(self):
        import os
        import shutil
        import tempfile
        import types

        kv = {}
        hashes = {}
        fake_redis = types.SimpleNamespace(
            get=lambda k: kv.get(k),
            set=lambda k, v, ex=None: kv.__setitem__(k, v),
            delete=lambda k: (1 if kv.pop(k, None) is not None else 0) + (1 if hashes.pop(k, None) is not None else 0),
            exists=lambda k: 1 if (k in kv or k in hashes) else 0,
            hset=lambda k, field, val: hashes.setdefault(k, {}).__setitem__(str(field), str(val)),
            hgetall=lambda k: dict(hashes.get(k, {})),
            hvals=lambda k: list(hashes.get(k, {}).values()),
            smembers=lambda _k: set(),
            sadd=lambda _k, _v: 1,
            expire=lambda _k, _t: True,
        )
        fake_job = types.SimpleNamespace(id="job-up-1", origin="phdownloader-transcript")
        tmpdir = tempfile.mkdtemp(prefix="phd-test-upload-")
        staging_root = tempfile.mkdtemp(prefix="phd-test-staging-")
        try:
            with (
                mock.patch.dict(os.environ, {"PHD_UPLOAD_TMP_DIR": staging_root}),
                mock.patch.object(phd_app, "TASKS_ROOT", tmpdir),
                mock.patch.object(phd_app.store, "redis", fake_redis),
                mock.patch.object(phd_app.abuse_guard, "is_banned", return_value=False),
                mock.patch.object(phd_app.abuse_guard, "over_limit", return_value=False),
                mock.patch.object(phd_app.abuse_guard, "active_tasks_exceeded", return_value=False),
                mock.patch.object(phd_app.abuse_guard, "register_active_task"),
                mock.patch.object(phd_app.store, "save_task") as save_task,
                mock.patch.object(phd_app.store, "update_task"),
                mock.patch.object(phd_app.store, "append_log"),
                mock.patch.object(phd_app.store, "get_task", return_value=None),
                mock.patch.object(phd_app.store, "enqueue", return_value=fake_job) as enqueue,
            ):
                # Reject oversized upload
                too_big = self.client.post("/upload/init", json={
                    "filename": "big.mp4",
                    "size": phd_app.MAX_UPLOAD_BYTES + 1,
                    "download_type": "transcript",
                })
                self.assertEqual(too_big.status_code, 413)

                # Invalid UUID rejected
                self.assertEqual(self.client.post("/upload/chunk/not-a-uuid?offset=0", data=b"x").status_code, 404)

                payload = b"hello world chunked upload"
                init_res = self.client.post("/upload/init", json={
                    "filename": "test.mp3",
                    "content_type": "audio/mpeg",
                    "size": len(payload),
                    "download_type": "transcript",
                })
                self.assertEqual(init_res.status_code, 200)
                init_json = init_res.get_json()
                upload_id = init_json["upload_id"]
                self.assertGreaterEqual(init_json["concurrency"], 1)
                self.assertTrue(os.path.isdir(os.path.join(staging_root, upload_id)))

                # Empty chunk rejected
                self.assertEqual(
                    self.client.post(f"/upload/chunk/{upload_id}?offset=0", data=b"", content_type="application/octet-stream").status_code,
                    400,
                )

                # Out-of-order: send second chunk BEFORE first chunk
                r2 = self.client.post(f"/upload/chunk/{upload_id}?offset=10", data=payload[10:], content_type="application/octet-stream")
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.get_json()["received"], len(payload) - 10)

                # Completing while a gap exists must fail with 400
                inc = self.client.post(f"/upload/complete/{upload_id}")
                self.assertEqual(inc.status_code, 400)

                # Send first chunk and idempotent retry
                r1 = self.client.post(f"/upload/chunk/{upload_id}?offset=0", data=payload[:10], content_type="application/octet-stream")
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.get_json()["received"], len(payload))
                r1_dup = self.client.post(f"/upload/chunk/{upload_id}?offset=0", data=payload[:10], content_type="application/octet-stream")
                self.assertEqual(r1_dup.status_code, 200)
                self.assertEqual(r1_dup.get_json()["received"], len(payload))

                # Complete moves staged file into TASKS_ROOT and deletes staging dir
                done = self.client.post(f"/upload/complete/{upload_id}")
                self.assertEqual(done.status_code, 200)
                self.assertEqual(done.get_json()["task_id"], upload_id)
                final_path = os.path.join(tmpdir, upload_id, "test.mp3")
                self.assertTrue(os.path.isfile(final_path))
                with open(final_path, "rb") as fh:
                    self.assertEqual(fh.read(), payload)
                self.assertFalse(os.path.exists(os.path.join(staging_root, upload_id)))
                save_task.assert_called_once()
                enqueue.assert_called_once()
                self.assertFalse(fake_redis.exists(f"phd:upload:{upload_id}"))
                self.assertFalse(fake_redis.exists(f"phd:upload_chunks:{upload_id}"))

                # Abort removes both staging dir and task dir cleanly
                init2 = self.client.post("/upload/init", json={"filename": "abort.mp3", "size": 10, "download_type": "transcript"})
                up2 = init2.get_json()["upload_id"]
                self.assertTrue(os.path.isdir(os.path.join(tmpdir, up2)))
                self.assertTrue(os.path.isdir(os.path.join(staging_root, up2)))
                ab = self.client.post(f"/upload/abort/{up2}")
                self.assertEqual(ab.status_code, 200)
                self.assertFalse(os.path.isdir(os.path.join(tmpdir, up2)))
                self.assertFalse(os.path.isdir(os.path.join(staging_root, up2)))
                self.assertFalse(fake_redis.exists(f"phd:upload:{up2}"))
                self.assertFalse(fake_redis.exists(f"phd:upload_chunks:{up2}"))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
            shutil.rmtree(staging_root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
