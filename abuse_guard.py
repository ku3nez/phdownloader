"""Per-client limits against scripted enumeration of /start and /inspect.

Counters live in Redis, so all API nodes share them. A client that keeps
submitting links the server refuses (internal addresses and the like) is
banned for a day.
"""

import ipaddress
import os
import time

LIMITS = {
    # endpoint: (requests, window seconds)
    "start": (int(os.getenv("RATE_LIMIT_START", 30)), 600),
    "inspect": (int(os.getenv("RATE_LIMIT_INSPECT", 120)), 600),
    "zip": (int(os.getenv("RATE_LIMIT_ZIP", 20)), 600),
    "cancel": (int(os.getenv("RATE_LIMIT_CANCEL", 60)), 600),
    "speakers": (int(os.getenv("RATE_LIMIT_SPEAKERS", 60)), 600),
}
REJECTED_BEFORE_BAN = int(os.getenv("BAN_AFTER_REJECTED_LINKS", 3))
BAN_SECONDS = int(os.getenv("BAN_SECONDS", 24 * 3600))
MAX_ACTIVE_TASKS_PER_IP = int(os.getenv("MAX_ACTIVE_TASKS_PER_IP", 5))
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}

# Atomic increment with expiration so a crash between INCR and EXPIRE can never
# leave a rate-limit or rejection counter without a TTL.
_INCR_WITH_EXPIRE_LUA = """
local count = redis.call('INCR', KEYS[1])
if count == 1 or redis.call('TTL', KEYS[1]) == -1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return count
"""

# Requests reach the API straight or through a chain of reverse proxies
# (front -> relay -> local nginx), each appending to X-Forwarded-For. The
# client is the right-most address that is not one of our proxies; anything
# left of it may have been written by the client itself.
TRUSTED_PROXY_NETS = [ipaddress.ip_network(n.strip()) for n in os.getenv(
    "TRUSTED_PROXY_NETS",
    "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16").split(",") if n.strip()]


def _trusted(address):
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return False
    return any(ip in net for net in TRUSTED_PROXY_NETS)


def client_ip(request):
    peer = request.remote_addr or ""
    if not _trusted(peer):
        return peer
    chain = [part.strip() for part in (request.headers.get("X-Forwarded-For") or "").split(",") if part.strip()]
    for address in reversed(chain):
        if not _trusted(address):
            return address
    return chain[0] if chain else peer


def _incr_with_expire(redis, key, ttl):
    register = getattr(redis, "register_script", None)
    if callable(register):
        try:
            script = register(_INCR_WITH_EXPIRE_LUA)
            return int(script(keys=[key], args=[int(ttl)]))
        except Exception:
            pass
    count = int(redis.incr(key))
    if count == 1:
        redis.expire(key, int(ttl))
    return count


def is_banned(redis, ip):
    return bool(redis.exists(f"phd:ban:{ip}"))


def over_limit(redis, kind, ip):
    limit, window = LIMITS[kind]
    key = f"phd:rl:{kind}:{ip}:{int(time.time() // window)}"
    count = _incr_with_expire(redis, key, window + 5)
    return count > limit


def note_rejected(redis, ip):
    """Count a refused link; True when the client is now banned."""
    key = f"phd:rejected:{ip}"
    count = _incr_with_expire(redis, key, 3600)
    if count >= REJECTED_BEFORE_BAN:
        redis.set(f"phd:ban:{ip}", str(int(time.time())), ex=BAN_SECONDS)
        return True
    return False


def register_active_task(redis, ip, task_id, ttl=3600):
    """Track a newly created task against the client's IP."""
    if MAX_ACTIVE_TASKS_PER_IP <= 0 or not ip or not task_id:
        return
    key = f"phd:active_ip:{ip}"
    redis.sadd(key, task_id)
    redis.expire(key, int(ttl))


def active_tasks_exceeded(redis, ip, store):
    """True when the client already has MAX_ACTIVE_TASKS_PER_IP non-terminal tasks."""
    if MAX_ACTIVE_TASKS_PER_IP <= 0 or not ip:
        return False
    key = f"phd:active_ip:{ip}"
    task_ids = redis.smembers(key) or set()
    if not task_ids:
        return False
    still_active = 0
    for task_id in task_ids:
        if isinstance(task_id, bytes):
            task_id = task_id.decode("utf-8", errors="replace")
        task = store.get_task(task_id)
        if not task or task.get("status") in TERMINAL_STATUSES:
            redis.srem(key, task_id)
        else:
            still_active += 1
    return still_active >= MAX_ACTIVE_TASKS_PER_IP
