import types
import unittest

import abuse_guard


class _FakeRedis:
    def __init__(self):
        self.kv = {}
        self.sets = {}
        self.ttls = {}

    def incr(self, key):
        val = int(self.kv.get(key, 0)) + 1
        self.kv[key] = val
        return val

    def expire(self, key, ttl):
        self.ttls[key] = ttl
        return True

    def set(self, key, value, ex=None):
        self.kv[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    def exists(self, key):
        return 1 if key in self.kv else 0

    def sadd(self, key, member):
        self.sets.setdefault(key, set()).add(member)
        return 1

    def smembers(self, key):
        return set(self.sets.get(key, set()))

    def srem(self, key, member):
        self.sets.get(key, set()).discard(member)
        return 1


class _FakeStore:
    def __init__(self, tasks):
        self.tasks = tasks

    def get_task(self, task_id):
        return self.tasks.get(task_id)


def _fake_request(remote_addr, xff=""):
    return types.SimpleNamespace(remote_addr=remote_addr, headers={"X-Forwarded-For": xff} if xff else {})


class ClientIPTests(unittest.TestCase):
    def test_untrusted_peer_ignores_xff(self):
        req = _fake_request("198.51.100.5", "203.0.113.9")
        self.assertEqual(abuse_guard.client_ip(req), "198.51.100.5")

    def test_trusted_proxy_uses_rightmost_untrusted_ip(self):
        req = _fake_request("127.0.0.1", "1.1.1.1, 203.0.113.42, 10.0.0.2")
        self.assertEqual(abuse_guard.client_ip(req), "203.0.113.42")


class LimitAndBanTests(unittest.TestCase):
    def test_over_limit_enforces_threshold(self):
        redis = _FakeRedis()
        orig = abuse_guard.LIMITS["zip"]
        abuse_guard.LIMITS["zip"] = (2, 600)
        try:
            self.assertFalse(abuse_guard.over_limit(redis, "zip", "203.0.113.10"))
            self.assertFalse(abuse_guard.over_limit(redis, "zip", "203.0.113.10"))
            self.assertTrue(abuse_guard.over_limit(redis, "zip", "203.0.113.10"))
        finally:
            abuse_guard.LIMITS["zip"] = orig

    def test_note_rejected_bans_after_threshold(self):
        redis = _FakeRedis()
        orig = abuse_guard.REJECTED_BEFORE_BAN
        abuse_guard.REJECTED_BEFORE_BAN = 2
        try:
            self.assertFalse(abuse_guard.note_rejected(redis, "203.0.113.7"))
            self.assertFalse(abuse_guard.is_banned(redis, "203.0.113.7"))
            self.assertTrue(abuse_guard.note_rejected(redis, "203.0.113.7"))
            self.assertTrue(abuse_guard.is_banned(redis, "203.0.113.7"))
        finally:
            abuse_guard.REJECTED_BEFORE_BAN = orig

    def test_active_tasks_exceeded_prunes_terminal_tasks(self):
        redis = _FakeRedis()
        store = _FakeStore({
            "t1": {"status": "completed"},
            "t2": {"status": "processing"},
            "t3": {"status": "queued"},
        })
        orig = abuse_guard.MAX_ACTIVE_TASKS_PER_IP
        abuse_guard.MAX_ACTIVE_TASKS_PER_IP = 2
        try:
            for tid in ("t1", "t2", "missing"):
                abuse_guard.register_active_task(redis, "203.0.113.9", tid)
            self.assertFalse(abuse_guard.active_tasks_exceeded(redis, "203.0.113.9", store))
            self.assertEqual(redis.smembers("phd:active_ip:203.0.113.9"), {"t2"})
            abuse_guard.register_active_task(redis, "203.0.113.9", "t3")
            self.assertTrue(abuse_guard.active_tasks_exceeded(redis, "203.0.113.9", store))
        finally:
            abuse_guard.MAX_ACTIVE_TASKS_PER_IP = orig


if __name__ == "__main__":
    unittest.main()
