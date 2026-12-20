import importlib
import os
import unittest
from unittest import mock

import public_view


class PublicViewTests(unittest.TestCase):
    def test_empty_node_aliases_does_not_corrupt_text(self):
        with mock.patch.dict(os.environ, {"NODE_ALIASES": ""}, clear=False):
            reloaded = importlib.reload(public_view)
        self.assertIsNone(reloaded.HOSTS)
        self.assertEqual(reloaded.clean_text("Download started"), "Download started")

    def test_configured_node_aliases_replaces_hostnames(self):
        with mock.patch.dict(os.environ, {"NODE_ALIASES": "host-one=alpha,host-two.local=beta"}, clear=False):
            reloaded = importlib.reload(public_view)
        msg = reloaded.clean_text("process_remote_media worker_node=host-two.local", russian=False)
        self.assertEqual(msg, "Picked up by server beta")
        self.assertEqual(reloaded.clean_text("Error on host-one"), "Error on alpha")

    def test_sanitizes_paths_ips_keys_and_drops_tracebacks(self):
        task_id = "11111111-2222-3333-4444-555555555555"
        task = {
            "status": "failed",
            "is_russian": False,
            "filename": "/mnt/shared/secret.mp4",
            "rq_job_id": "job-123",
            "logs": [
                f"[{task_id}] Traceback (most recent call last):",
                f"[{task_id}]   File \"/opt/phdownloader/worker.py\", line 10",
                f"[{task_id}] Task created on API node remote_addr=198.51.100.5",
                f"[{task_id}] Failed reading /mnt/shared/tasks/{task_id}/video.mp4 from 198.51.100.5:8080 queue=default",
            ],
        }
        view = public_view.public_task(task, task_id)
        self.assertNotIn("filename", view)
        self.assertNotIn("rq_job_id", view)
        self.assertEqual(len(view["logs"]), 1)
        line = view["logs"][0]
        self.assertNotIn("/mnt/shared", line)
        self.assertNotIn("198.51.100.5", line)
        self.assertNotIn("queue=", line)
        self.assertIn("video.mp4", line)

    def test_preserves_multiline_geo_error_and_drops_proxy_hint(self):
        task_id = "11111111-2222-3333-4444-555555555555"
        task = {
            "status": "failed",
            "is_russian": False,
            "current_status": "Check server console for full traceback.",
            "error": (
                "ERROR: [PornHub] ph63aabf963150e: This video is not available from your location due to geo restriction\n"
                "You might want to use a VPN or a proxy server (with --proxy) to workaround."
            ),
            "logs": [],
        }
        view = public_view.public_task(task, task_id)
        self.assertIsNone(view["current_status"])
        self.assertIn("geo restriction", view["error"])
        self.assertNotIn("--proxy", view["error"])

    def test_exposes_sanitized_title_and_source_name(self):
        task_id = "11111111-2222-3333-4444-555555555555"
        task = {
            "status": "processing",
            "title": "  СВОЯК | Коваль\n| Дора  ",
            "source_name": "/tmp/uploads/interview.mp3",
            "logs": [],
        }
        view = public_view.public_task(task, task_id)
        self.assertEqual(view["title"], "СВОЯК | Коваль | Дора")
        self.assertEqual(view["source_name"], "interview.mp3")

    def test_exposes_telegram_progress_and_details(self):
        task_id = "11111111-2222-3333-4444-555555555555"
        task = {
            "status": "completed",
            "publish_to_telegram": True,
            "telegram_status": "processing",
            "telegram_progress": 42.5,
            "telegram_details": {"speed": "8.4 MB/s", "downloaded": "85.0 MB", "total": "200.0 MB"},
            "logs": [],
        }
        view = public_view.public_task(task, task_id)
        self.assertEqual(view["telegram_progress"], 42.5)
        self.assertEqual(view["telegram_details"]["speed"], "8.4 MB/s")
        self.assertEqual(view["telegram_details"]["downloaded"], "85.0 MB")
        self.assertEqual(view["telegram_details"]["total"], "200.0 MB")


if __name__ == "__main__":
    unittest.main()
