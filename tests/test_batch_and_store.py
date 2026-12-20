import json
import unittest

import batch


class _FakeWatchError(Exception):
    pass


class _FakePipeline:
    def __init__(self, redis_client, fail_once=False):
        self.redis = redis_client
        self.fail_once = fail_once
        self.commands = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def watch(self, _key):
        pass

    def unwatch(self):
        pass

    def hget(self, key, field):
        return self.redis.hashes.get(key, {}).get(field)

    def multi(self):
        self.commands = []

    def hset(self, key, field, value):
        self.commands.append((key, field, value))

    def execute(self):
        if self.fail_once:
            self.fail_once = False
            raise _FakeWatchError("conflict")
        for key, field, value in self.commands:
            self.redis.hashes.setdefault(key, {})[field] = value
        return [1]


class _FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.fail_next = False

    def pipeline(self, transaction=True):
        fail = self.fail_next
        self.fail_next = False
        return _FakePipeline(self, fail_once=fail)


class _FakeBatchStore:
    def __init__(self, task, allow_reconcile=True):
        self.task = task
        self.allow_reconcile = allow_reconcile
        self.job_checks = 0
        self.updated_chunks = []

    def get_task(self, _task_id):
        return self.task

    def should_reconcile(self, _task_id, _interval):
        return self.allow_reconcile

    def get_job_status(self, _job_id):
        self.job_checks += 1
        return "failed"

    def update_chunk(self, _task_id, chunk_id, **fields):
        self.updated_chunks.append((chunk_id, fields))
        for chunk in self.task["chunks"]:
            if chunk["chunk_id"] == chunk_id:
                chunk.update(fields)

    def acquire_lock(self, *_args):
        return True

    def release_lock(self, *_args):
        pass

    def set_status(self, _task_id, status, **fields):
        self.task["status"] = status
        self.task.update(fields)

    def update_task(self, _task_id, **fields):
        self.task.update(fields)


class BatchTests(unittest.TestCase):
    def test_summary_counts_and_progress(self):
        chunks = [
            {"status": "completed", "progress": 100},
            {"status": "processing", "progress": 50},
            {"status": "failed", "progress": 0},
            {"status": "queued", "progress": 0},
        ]
        result = batch.summary(chunks)
        self.assertEqual(result["count"], 4)
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["processing"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["progress"], 62.5)

    def test_reconcile_skips_job_fetch_when_throttled(self):
        task = {
            "processing_mode": batch.BATCH_MODE,
            "status": "processing",
            "chunks": [{"chunk_id": "item-000", "status": "processing", "rq_job_id": "j1"}],
        }
        store = _FakeBatchStore(task, allow_reconcile=False)
        batch.reconcile(store, "tid")
        self.assertEqual(store.job_checks, 0)

    def test_reconcile_runs_when_allowed_or_forced(self):
        task = {
            "processing_mode": batch.BATCH_MODE,
            "status": "processing",
            "chunks": [{"chunk_id": "item-000", "status": "processing", "rq_job_id": "j1"}],
        }
        store = _FakeBatchStore(task, allow_reconcile=False)
        batch.reconcile(store, "tid", force=True)
        self.assertEqual(store.job_checks, 1)
        self.assertEqual(task["status"], "failed")


class TaskStoreAtomicTests(unittest.TestCase):
    def test_update_chunk_retries_on_watch_error(self):
        try:
            import task_store
        except ImportError:
            self.skipTest("redis/rq not installed")
        store = object.__new__(task_store.TaskStore)
        store.redis = _FakeRedis()
        store.redis.hashes["phd:task:t1:chunks"] = {
            "chunk-000": json.dumps({"chunk_id": "chunk-000", "progress": 10})
        }
        store.redis.fail_next = True
        with unittest.mock.patch.object(task_store, "WatchError", _FakeWatchError):
            updated = store.update_chunk("t1", "chunk-000", progress=55)
        self.assertEqual(updated["progress"], 55)
        saved = json.loads(store.redis.hashes["phd:task:t1:chunks"]["chunk-000"])
        self.assertEqual(saved["progress"], 55)


if __name__ == "__main__":
    unittest.main()
