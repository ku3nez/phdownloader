import sys
import types
import unittest
from unittest import mock

import page_media
import threads_extractor
import url_guard


class PageMediaSecurityTests(unittest.TestCase):
    def test_safe_redirect_handler_blocks_private_target(self):
        handler = page_media._SafeRedirectHandler()
        with mock.patch.object(url_guard, "check_public_url", side_effect=url_guard.BlockedURL("blocked")):
            with self.assertRaises(url_guard.BlockedURL):
                handler.redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1:6380/")


class ThreadsExtractorSecurityTests(unittest.TestCase):
    def test_rejects_redirect_to_private_url(self):
        fake_response = types.SimpleNamespace(
            status_code=302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            url="https://www.threads.net/@user/post/ABC",
            text="",
        )
        fake_requests = types.SimpleNamespace(get=mock.Mock(return_value=fake_response))
        fake_curl = types.SimpleNamespace(requests=fake_requests)

        def fake_check(url):
            if "169.254.169.254" in url:
                raise url_guard.BlockedURL("private")
            return url

        with mock.patch.dict(sys.modules, {"curl_cffi": fake_curl}):
            with mock.patch.object(url_guard, "check_public_url", side_effect=fake_check):
                with self.assertRaises(url_guard.BlockedURL):
                    threads_extractor.resolve_threads_post("https://www.threads.net/@user/post/ABC")
        fake_requests.get.assert_called_once()
        self.assertFalse(fake_requests.get.call_args.kwargs.get("allow_redirects"))


class MediaInspectSecurityTests(unittest.TestCase):
    def test_stops_recursion_past_max_depth(self):
        try:
            import media_inspect
        except ImportError:
            self.skipTest("yt_dlp not installed")
        result = media_inspect.inspect_url("https://example.com/a", _depth=4)
        self.assertEqual(result, {"kind": "unknown"})

    def test_checks_redirected_info_url(self):
        try:
            import media_inspect
        except ImportError:
            self.skipTest("yt_dlp not installed")

        def fake_check(url):
            if "127.0.0.1" in url:
                raise url_guard.BlockedURL("blocked")
            return url

        with mock.patch.object(url_guard, "check_public_url", side_effect=fake_check):
            with mock.patch.object(media_inspect, "_extract", return_value={"_type": "url", "url": "http://127.0.0.1:8080/"}):
                with self.assertRaises(url_guard.BlockedURL):
                    media_inspect.inspect_url("https://example.com/redirect")


class GeoRestrictionTests(unittest.TestCase):
    def test_detects_geo_restricted_errors(self):
        try:
            import downloader
        except ImportError:
            self.skipTest("yt_dlp/dotenv not installed")
        self.assertTrue(downloader._is_geo_restricted(RuntimeError("This video is not available from your location due to geo restriction")))
        self.assertTrue(downloader._is_geo_restricted(RuntimeError("Video is not available in your country")))
        self.assertFalse(downloader._is_geo_restricted(RuntimeError("Video unavailable")))


if __name__ == "__main__":
    unittest.main()
