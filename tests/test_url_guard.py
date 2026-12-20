import os
import socket
import unittest
from unittest import mock

import url_guard


class PublicIPTests(unittest.TestCase):
    def test_accepts_global_addresses(self):
        self.assertTrue(url_guard._public("93.184.216.34"))
        self.assertTrue(url_guard._public("2606:2800:220:1:248:1893:25c8:1946"))

    def test_rejects_non_public_and_mapped_addresses(self):
        for addr in (
            "127.0.0.1",
            "10.0.0.5",
            "172.16.0.10",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "224.0.0.1",
            "::1",
            "fe80::1",
            "fc00::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:10.0.0.1",
            "not-an-ip",
        ):
            self.assertFalse(url_guard._public(addr), f"Expected blocked: {addr}")


class AllowedLocalTests(unittest.TestCase):
    def test_parses_youtube_proxies_multi_port(self):
        with mock.patch.dict(os.environ, {
            "SSRF_ALLOW_LOCAL": "",
            "YT_DLP_YOUTUBE_PROXY": "",
            "YT_DLP_PROXY": "",
            "YT_DLP_YOUTUBE_PROXIES": "a=socks5://127.0.0.1:1080,b=socks5://127.0.0.1:1081\nsocks5://127.0.0.1:1082",
        }, clear=False):
            allowed = url_guard._allowed_local()
        self.assertIn(("127.0.0.1", 1080), allowed)
        self.assertIn(("127.0.0.1", 1081), allowed)
        self.assertIn(("127.0.0.1", 1082), allowed)


class CheckPublicURLTests(unittest.TestCase):
    def test_rejects_control_chars_and_local_hostnames(self):
        for bad in (
            "https://example.com/\r\nInjected",
            "https://example.com/\x00",
            "file:///etc/passwd",
            "http://localhost/admin",
            "http://metadata.google.internal/",
            "http://printer.local/",
        ):
            with self.assertRaises(url_guard.BlockedURL, msg=bad):
                url_guard.check_public_url(bad)

    def test_rejects_mixed_public_and_private_dns_records(self):
        fake_infos = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443)),
        ]
        with mock.patch.object(url_guard, "_original_getaddrinfo", return_value=fake_infos):
            with self.assertRaises(url_guard.BlockedURL):
                url_guard.check_public_url("https://mixed.example.com/video")

    def test_accepts_public_dns_records(self):
        fake_infos = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443)),
        ]
        with mock.patch.object(url_guard, "_original_getaddrinfo", return_value=fake_infos):
            self.assertEqual(
                url_guard.check_public_url("https://example.com/video"),
                "https://example.com/video",
            )


class GuardedGetAddrInfoTests(unittest.TestCase):
    def setUp(self):
        self._saved_allowed = set(url_guard.ALLOWED_LOCAL)
        self._saved_extra = set(url_guard._EXTRA_ALLOWED)

    def tearDown(self):
        url_guard.ALLOWED_LOCAL.clear()
        url_guard.ALLOWED_LOCAL.update(self._saved_allowed)
        url_guard._EXTRA_ALLOWED.clear()
        url_guard._EXTRA_ALLOWED.update(self._saved_extra)

    def test_blocks_external_domain_resolving_to_allowed_local_ip_port(self):
        url_guard.ALLOWED_LOCAL.add(("127.0.0.1", 6380))
        fake_infos = [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 6380)),
        ]
        with mock.patch.object(url_guard, "_original_getaddrinfo", return_value=fake_infos):
            with self.assertRaises(socket.gaierror):
                url_guard._guarded_getaddrinfo("evil.example.com", 6380)
            # Explicit literal connection to the allow-listed endpoint still works.
            self.assertEqual(url_guard._guarded_getaddrinfo("127.0.0.1", 6380), fake_infos)


if __name__ == "__main__":
    unittest.main()
