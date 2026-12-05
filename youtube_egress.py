"""Egress candidates for YouTube: the node's own address plus SOCKS tunnels.

YouTube bot-checks ("Sign in to confirm you're not a bot") or throttles some
datacenter IP ranges.  Every PHD node therefore runs one SSH SOCKS tunnel per
peer node (``deploy/phdownloader-yt-tunnel.service``) and lists them in
``YT_DLP_YOUTUBE_PROXIES`` as ``name=socks5://127.0.0.1:PORT,...``.

A download tries the candidates in order and falls over to the next one on a
bot check, HTTP 403/429 or a network timeout.  Blocks are tracked per *egress*
name, not per worker: one blocked exit must not take the whole node off the
YouTube queue.  The legacy single ``YT_DLP_YOUTUBE_PROXY`` is still accepted,
and the node's direct route is always the last candidate.
"""
import os
import socket
import urllib.parse

DIRECT = "direct"

# Failures that mean "this exit is not welcome at YouTube" rather than
# "this particular job is broken".
POLICY_REASONS = ("bot-check", "http-403", "http-429", "rate-limit")


class Egress:
    """One way out: a proxy URL, or the node's own address when proxy is None."""

    def __init__(self, name, proxy=None):
        self.name = name
        self.proxy = proxy or None

    @property
    def label(self):
        return f"{self.name} ({self.proxy})" if self.proxy else f"{self.name} (direct)"

    def __eq__(self, other):
        return isinstance(other, Egress) and (self.name, self.proxy) == (other.name, other.proxy)

    def __repr__(self):
        return f"Egress({self.name!r}, {self.proxy!r})"


class YouTubeEgressError(RuntimeError):
    """Every configured egress failed; the job can be handed to another node."""

    def __init__(self, egresses, failures, last_error=""):
        self.egresses = [item.name for item in egresses]
        self.failures = dict(failures)
        # Only a fleet-wide policy block justifies taking this node off the
        # queue for hours; a dead tunnel or a timeout may clear in seconds.
        self.all_blocked = bool(self.failures) and all(
            reason in POLICY_REASONS for reason in self.failures.values()
        )
        detail = ", ".join(f"{name}={reason}" for name, reason in self.failures.items()) or "no candidate"
        message = f"YouTube failed on every egress ({detail})"
        if last_error:
            message = f"{message}. Last error: {last_error}"
        super().__init__(message)


def _valid_name(name):
    return bool(name) and all(char.isalnum() or char in "._-" for char in name)


def _name_for(proxy):
    parsed = urllib.parse.urlparse(proxy)
    return f"{parsed.hostname or 'proxy'}-{parsed.port or 0}"


def parse(raw):
    """Parse ``name=url,name2=url2`` into unique Egress candidates.

    A bare URL is accepted too; its name becomes ``host-port``.
    """
    candidates = []
    seen = set()
    for item in str(raw or "").replace("\n", ",").split(","):
        item = item.strip()
        if not item:
            continue
        name, separator, proxy = item.partition("=")
        if not separator:
            proxy = item
            name = _name_for(proxy)
        name, proxy = name.strip(), proxy.strip()
        if not proxy or not _valid_name(name):
            raise ValueError(f"invalid YouTube egress entry: {item!r}")
        parsed = urllib.parse.urlparse(proxy)
        if parsed.scheme not in ("socks5", "socks5h", "http", "https") or not parsed.hostname:
            raise ValueError(f"invalid YouTube egress proxy: {proxy!r}")
        if proxy in seen:
            continue
        seen.add(proxy)
        candidates.append(Egress(name, proxy))
    return candidates


def direct_name():
    return os.getenv("NODE_DISPLAY_NAME", "").strip() or socket.gethostname()


def load(blocked=None):
    """Candidates in order: configured tunnels, the legacy proxy, then direct.

    ``blocked(name)`` lets a worker skip exits another job found blocked.
    """
    node = direct_name()
    candidates = parse(os.getenv("YT_DLP_YOUTUBE_PROXIES", ""))
    legacy = os.getenv("YT_DLP_YOUTUBE_PROXY", "").strip()
    if legacy and all(item.proxy != legacy for item in candidates):
        candidates.append(Egress("legacy-proxy", legacy))
    candidates.append(Egress(node, None))
    result = []
    for item in candidates:
        if blocked is not None:
            try:
                if blocked(item.name):
                    continue
            except Exception:
                pass
        result.append(item)
    return result


def probe(proxy, timeout=2.0):
    """Cheap liveness check for a tunnel endpoint (not a YouTube request)."""
    if not proxy:
        return True
    parsed = urllib.parse.urlparse(proxy)
    if not parsed.hostname or not parsed.port:
        return False
    try:
        with socket.create_connection((parsed.hostname, parsed.port), timeout=timeout):
            return True
    except OSError:
        return False


def is_policy(reason):
    """True when the exit itself is unwelcome, not just temporarily unreachable."""
    return reason in POLICY_REASONS


def blocked_reason(exc):
    """Classify an extractor error as an egress problem, or None."""
    text = str(exc).lower()
    if "not a bot" in text or "sign in to confirm" in text:
        return "bot-check"
    if "http error 429" in text or "too many requests" in text or "rate limit" in text:
        return "http-429"
    if "http error 403" in text or "403 forbidden" in text:
        return "http-403"
    for marker in (
        "timed out",
        "timeout",
        "connection reset",
        "connection aborted",
        "connection refused",
        "network is unreachable",
        "name or service not known",
        "temporary failure in name resolution",
        "eof occurred",
        "unable to connect",
    ):
        if marker in text:
            return "network"
    return None


def health():
    """Status of every configured tunnel for the CLI and the health timer."""
    report = []
    for item in parse(os.getenv("YT_DLP_YOUTUBE_PROXIES", "")):
        report.append({"name": item.name, "proxy": item.proxy, "up": probe(item.proxy)})
    return report


def _main():
    import json

    for path in (os.getenv("PHD_ENV_FILE"), "/opt/phdownloader/.env", ".env"):
        if path and os.path.exists(path):
            try:
                from dotenv import load_dotenv

                load_dotenv(path)
            except Exception:
                pass
            break
    rows = health()
    print(json.dumps(rows))
    return 0 if rows and all(row["up"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(_main())
