import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("check_updates", ROOT / "scripts" / "check_updates.py")
check_updates = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_updates)


class CheckUpdatesTests(unittest.TestCase):
    def test_detects_pypi_pin_in_setup_sh(self):
        version = check_updates._pinned_onnx_asr_version()
        self.assertIsNotNone(version)
        self.assertIsNone(check_updates._pinned_onnx_asr_commit())

    def test_skips_github_commit_fetch_when_pinned_to_pypi(self):
        requested = []

        def fake_get(url, timeout=15.0):
            requested.append(url)
            if "pypi.org" in url:
                return {"info": {"version": "0.13.0"}}
            if "huggingface.co" in url:
                return {"sha": "abcdef123456"}
            return {"sha": "111111111111"}

        with mock.patch.object(check_updates, "_get_json", side_effect=fake_get):
            with mock.patch.object(check_updates, "_pinned_onnx_asr_commit", return_value=None):
                data = check_updates.collect([])
        self.assertFalse(any("api.github.com" in u for u in requested))
        self.assertIsNone(data["onnx_asr_main"])

    def test_compare_reports_package_and_model_changes(self):
        previous = {
            "packages": {"latest:onnx-asr": "0.13.0"},
            "models": {"gigaam-v4": "1111111"},
            "onnx_asr_main": None,
        }
        current = {
            "packages": {"onnx-asr": "0.13.0", "latest:onnx-asr": "0.14.0"},
            "models": {"gigaam-v4": "2222222"},
            "onnx_asr_main": None,
        }
        changes = check_updates.compare(previous, current)
        self.assertTrue(any("onnx-asr: new release 0.14.0" in c for c in changes))
        self.assertTrue(any("model gigaam-v4 updated" in c for c in changes))


if __name__ == "__main__":
    unittest.main()
