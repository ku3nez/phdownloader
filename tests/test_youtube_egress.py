import os
import unittest
from unittest import mock

import youtube_egress as ye


class ParseTests(unittest.TestCase):
    def test_parses_named_candidates_in_order(self):
        rows = ye.parse("hub=socks5://127.0.0.1:1080, alpha = socks5://127.0.0.1:1081")
        self.assertEqual([r.name for r in rows], ["hub", "alpha"])
        self.assertEqual([r.proxy for r in rows], ["socks5://127.0.0.1:1080", "socks5://127.0.0.1:1081"])

    def test_bare_url_gets_host_port_name(self):
        rows = ye.parse("socks5://10.0.0.1:1080")
        self.assertEqual(rows[0].name, "10.0.0.1-1080")

    def test_duplicate_proxy_is_kept_once(self):
        rows = ye.parse("a=socks5://127.0.0.1:1080,b=socks5://127.0.0.1:1080")
        self.assertEqual([r.name for r in rows], ["a"])

    def test_rejects_bad_scheme_and_names(self):
        for raw in ("bad=ftp://127.0.0.1:1080", "we ird=socks5://127.0.0.1:1080"):
            with self.assertRaises(ValueError):
                ye.parse(raw)


class LoadTests(unittest.TestCase):
    def test_direct_is_last_and_named_after_the_node(self):
        with mock.patch.dict(os.environ, {
            "NODE_DISPLAY_NAME": "informatika-rs-02",
            "YT_DLP_YOUTUBE_PROXIES": "hub=socks5://127.0.0.1:1080",
            "YT_DLP_YOUTUBE_PROXY": "",
        }, clear=False):
            rows = ye.load()
        self.assertEqual([r.name for r in rows], ["hub", "informatika-rs-02"])
        self.assertIsNone(rows[-1].proxy)

    def test_legacy_proxy_is_included_once(self):
        with mock.patch.dict(os.environ, {
            "NODE_DISPLAY_NAME": "alpha",
            "YT_DLP_YOUTUBE_PROXIES": "",
            "YT_DLP_YOUTUBE_PROXY": "socks5://127.0.0.1:1080",
        }, clear=False):
            rows = ye.load()
        self.assertEqual([r.name for r in rows], ["legacy-proxy", "alpha"])

    def test_blocked_exit_is_skipped(self):
        with mock.patch.dict(os.environ, {
            "NODE_DISPLAY_NAME": "alpha",
            "YT_DLP_YOUTUBE_PROXIES": "hub=socks5://127.0.0.1:1080,rs=socks5://127.0.0.1:1081",
            "YT_DLP_YOUTUBE_PROXY": "",
        }, clear=False):
            rows = ye.load(blocked=lambda name: name == "hub")
        self.assertEqual([r.name for r in rows], ["rs", "alpha"])


class ReasonTests(unittest.TestCase):
    def check(self, message, expected):
        self.assertEqual(ye.blocked_reason(RuntimeError(message)), expected)

    def test_bot_check(self):
        self.check("ERROR: Sign in to confirm you're not a bot", "bot-check")

    def test_http_codes(self):
        self.check("HTTP Error 403: Forbidden", "http-403")
        self.check("HTTP Error 429: Too Many Requests", "http-429")

    def test_network_failures(self):
        self.check("The read operation timed out", "network")
        self.check("Connection reset by peer", "network")

    def test_other_errors_are_not_egress_problems(self):
        self.check("Video unavailable", None)

    def test_only_policy_reasons_block_an_exit(self):
        self.assertTrue(ye.is_policy("bot-check"))
        self.assertTrue(ye.is_policy("http-403"))
        self.assertFalse(ye.is_policy("network"))
        self.assertFalse(ye.is_policy("tunnel-down"))


class ErrorTests(unittest.TestCase):
    def test_all_blocked_only_when_every_exit_answered(self):
        egresses = [ye.Egress("hub", "socks5://127.0.0.1:1080"), ye.Egress("alpha")]
        blocked = ye.YouTubeEgressError(egresses, {"hub": "bot-check", "alpha": "http-403"})
        self.assertTrue(blocked.all_blocked)
        mixed = ye.YouTubeEgressError(egresses, {"hub": "bot-check", "alpha": "network"})
        self.assertFalse(mixed.all_blocked)
        self.assertIn("hub=bot-check", str(blocked))


class ProbeTests(unittest.TestCase):
    def test_closed_port_is_down(self):
        self.assertFalse(ye.probe("socks5://127.0.0.1:9", timeout=0.3))

    def test_direct_is_always_up(self):
        self.assertTrue(ye.probe(None))


if __name__ == "__main__":
    unittest.main()
