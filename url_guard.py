"""Keep user-supplied links away from the servers' own network.

Anyone who can open the site can make the workers fetch a URL. Without
checks that reached cloud metadata (169.254.169.254) and services listening
on localhost. Two layers:

* check_public_url() rejects links whose host is or resolves to a private,
  loopback, link-local or otherwise non-public address, before queueing and
  again right before downloading;
* install() makes every Python socket connection in the process refuse such
  addresses, so redirects and DNS tricks are caught as well. Only explicitly
  allowed local endpoints (the YouTube SOCKS tunnel) stay reachable.
"""

import ipaddress
import os
import socket
import urllib.parse


class BlockedURL(ValueError):
    pass


def _allowed_local():
    allowed = set()
    for item in os.getenv("SSRF_ALLOW_LOCAL", "127.0.0.1:1080").split(","):
        item = item.strip()
        if ":" in item:
            host, port = item.rsplit(":", 1)
            if port.isdigit():
                allowed.add((host.strip(), int(port)))
    for name in ("YT_DLP_YOUTUBE_PROXY", "YT_DLP_PROXY"):
        proxy = os.getenv(name)
        if proxy:
            parsed = urllib.parse.urlparse(proxy.strip())
            if parsed.hostname and parsed.port:
                allowed.add((parsed.hostname, parsed.port))
    for item in os.getenv("YT_DLP_YOUTUBE_PROXIES", "").replace("\n", ",").split(","):
        item = item.strip()
        if not item:
            continue
        _, separator, proxy = item.partition("=")
        proxy = (proxy if separator else item).strip()
        if not proxy:
            continue
        parsed = urllib.parse.urlparse(proxy)
        if parsed.hostname and parsed.port:
            allowed.add((parsed.hostname, parsed.port))
    return allowed


_EXTRA_ALLOWED = set()
ALLOWED_LOCAL = _allowed_local()


def refresh_allowed_local():
    """Reload local endpoint allow-list from environment, keeping extra entries."""
    ALLOWED_LOCAL.clear()
    ALLOWED_LOCAL.update(_allowed_local())
    ALLOWED_LOCAL.update(_EXTRA_ALLOWED)
    return ALLOWED_LOCAL


def _public(address):
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not (
            ip.is_multicast
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_unspecified
        )
    )


def check_public_url(url):
    """Raise BlockedURL unless url is http(s) to a public host."""
    raw = str(url or "").strip()
    if any(ord(ch) < 32 for ch in raw):
        raise BlockedURL("Invalid control characters in URL")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise BlockedURL("Only http(s) links are supported")
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa")):
        raise BlockedURL("This address is not allowed")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise BlockedURL("Invalid port")
    try:
        infos = _original_getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise BlockedURL("The site's address could not be found")
    if not infos or not all(_public(info[4][0]) for info in infos):
        raise BlockedURL("This address is not allowed")
    return url


_original_getaddrinfo = socket.getaddrinfo


def _guarded_getaddrinfo(host, port, *args, **kwargs):
    infos = _original_getaddrinfo(host, port, *args, **kwargs)
    try:
        port_number = int(port) if port is not None else 0
    except (TypeError, ValueError):
        port_number = 0
    if (str(host), port_number) in ALLOWED_LOCAL:
        return infos
    safe = [info for info in infos if _public(info[4][0])]
    if not safe:
        raise socket.gaierror(socket.EAI_NONAME, f"Blocked non-public address for {host}")
    return safe


def install(extra_allowed=()):
    """Refuse connections to non-public addresses from this process.

    extra_allowed: (host, port) pairs the process itself needs, e.g. Redis.
    """
    refresh_allowed_local()
    for host, port in extra_allowed:
        if not host:
            continue
        pair = (str(host), int(port))
        _EXTRA_ALLOWED.add(pair)
        ALLOWED_LOCAL.add(pair)
        try:
            for info in _original_getaddrinfo(host, port):
                resolved = (info[4][0], int(port))
                _EXTRA_ALLOWED.add(resolved)
                ALLOWED_LOCAL.add(resolved)
        except Exception:
            pass
    socket.getaddrinfo = _guarded_getaddrinfo
