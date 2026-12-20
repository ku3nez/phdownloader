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


if __name__ == "__main__":
    unittest.main()
