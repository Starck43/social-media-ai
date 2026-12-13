"""Synthetic workspace protocol rehearsal. No application imports, database or provider."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event, Lock

FIELDS = ("task", "acl", "schedule", "receipt")


class Workspace:
    def __init__(self, tenant):
        self.tenant = tenant
        self.lock = Lock()
        self.writer = "legacy"
        self.version = 0
        self.checkpoint = None
        self.cutoff = None
        self.journal = []
        # Synthetic subset of one tenant's T06 --report, keyed by namespace and old ID.
        self.mapping = {("agent", 7): 107}
        self.legacy = {
            ("agent", 7): dict(
                task=("social", "old title", "source", "author", "phrase", "7d", "scenario"),
                acl=(tenant,),
                schedule=("running:1", "queued:2"),
                receipt=("pending:3", "result:4"),
            )
        }
        self.native = {108: dict(task=("crm", "lead"), acl=(tenant,), schedule=(), receipt=())}
        self.tasks = deepcopy(self.native)
        self.remote = ("jira", "external:9")

    def expected(self):
        return {**self.native, **{self.mapping[key]: row for key, row in self.legacy.items()}}

    def catch_up(self):
        with self.lock:
            if self.writer != "legacy":
                raise RuntimeError("legacy replay closed")
            self.tasks.update(deepcopy(self.expected()))
            self.checkpoint = self.version

    def differences(self):
        expected = self.expected()
        counts = dict.fromkeys(FIELDS, 0)
        for key in expected.keys() | self.tasks.keys():
            row = self.tasks.get(key, {})
            for field in FIELDS:
                counts[field] += int(row.get(field) != expected.get(key, {}).get(field))
            queue = row.get("schedule", ())
            if len(set(queue)) != len(queue):
                counts["schedule"] = max(1, counts["schedule"])
        return counts

    def write(self, authority, title):
        with self.lock:
            if self.writer != authority or authority not in ("legacy", "tasks"):
                raise RuntimeError("fenced")
            if authority == "legacy":
                row = self.legacy["agent", 7]
                kind, _, *settings = row["task"]
                row["task"] = (kind, title, *settings)
            else:
                self.journal.append((self.version + 1, title))
                self.tasks[108]["task"] = ("crm", title)
            self.version += 1

    def recover(self, snapshot):
        with self.lock:
            if self.writer is not None or self.checkpoint != self.cutoff:
                raise RuntimeError("not frozen at cutoff")
            native = deepcopy(self.native)
            checkpoint = self.cutoff
            for version, title in self.journal:
                if version != checkpoint + 1:
                    raise RuntimeError("journal gap")
                native[108]["task"] = ("crm", title)
                checkpoint = version
            if checkpoint != self.version or snapshot.get(108) != native[108]:
                raise RuntimeError("unverified write")
            self.tasks = deepcopy(snapshot)
            self.native = native
            self.checkpoint = checkpoint

    def fence(self):
        with self.lock:
            if self.writer != "legacy" or self.version != self.checkpoint or any(self.differences().values()):
                raise RuntimeError("stop")
            self.cutoff = self.version
            self.writer = None

    def resume(self, authority):
        with self.lock:
            if self.writer is not None or self.checkpoint != self.version or any(self.differences().values()):
                raise RuntimeError("stop")
            if authority == "legacy" and self.cutoff != self.version:
                raise RuntimeError("new writes")
            self.writer = authority

    def freeze_tasks(self):
        with self.lock:
            if self.writer != "tasks":
                raise RuntimeError("wrong authority")
            self.writer = None
            return deepcopy(self.tasks)


class Rehearsal(unittest.TestCase):
    def setUp(self):
        self.workspace = Workspace(1)
        self.workspace.catch_up()

    def test_shadow_and_switch(self):
        w = self.workspace
        other = Workspace(2)
        original = w.tasks[107]["task"]
        w.write("legacy", "edit")
        self.assertEqual(w.differences(), dict(task=1, acl=0, schedule=0, receipt=0))
        with self.assertRaises(RuntimeError):
            w.fence()
        w.catch_up()
        w.catch_up()
        ready, release = Event(), Event()

        def delayed_write():
            ready.set()
            release.wait(5)
            w.write("legacy", "late")

        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(delayed_write)
            self.assertTrue(ready.wait(5))
            w.fence()
            release.set()
            with self.assertRaisesRegex(RuntimeError, "fenced"):
                future.result(timeout=5)
        w.resume("tasks")
        other.write("legacy", "independent")
        self.assertEqual(w.tasks[107]["task"], ("social", "edit", *original[2:]))
        self.assertEqual(w.tasks[107]["schedule"].count("queued:2"), 1)
        self.assertNotIn(w.remote, w.tasks)
        self.assertEqual(w.differences(), dict.fromkeys(FIELDS, 0))

    def test_stale_checkpoint_without_field_drift(self):
        w = self.workspace
        w.write("legacy", "old title")
        self.assertEqual(w.differences(), dict.fromkeys(FIELDS, 0))
        with self.assertRaises(RuntimeError):
            w.fence()

    def test_stop(self):
        w = self.workspace
        for field in FIELDS:
            with self.subTest(field=field):
                w.tasks[107][field] += (w.tasks[107][field][-1] if field == "schedule" else 2,)
                self.assertEqual(w.differences()[field], 1)
                with self.assertRaises(RuntimeError):
                    w.fence()
                w.catch_up()

    def test_rollback_before_write(self):
        w = self.workspace
        w.fence()
        w.resume("tasks")
        w.freeze_tasks()
        w.resume("legacy")
        with self.assertRaisesRegex(RuntimeError, "fenced"):
            w.write("tasks", "late")
        w.write("legacy", "recovered")
        w.catch_up()
        self.assertEqual(w.tasks[107]["task"][1], "recovered")
        self.assertEqual(w.differences(), dict.fromkeys(FIELDS, 0))

    def test_forward_recovery(self):
        w = self.workspace
        w.fence()
        w.resume("tasks")
        w.write("tasks", "new only")
        snapshot = w.freeze_tasks()
        with self.assertRaises(RuntimeError):
            w.resume("legacy")
        with self.assertRaises(RuntimeError):
            w.catch_up()
        w.tasks.pop(108)
        with self.assertRaisesRegex(RuntimeError, "unverified write"):
            w.recover(w.tasks)
        w.recover(snapshot)
        self.assertEqual(w.tasks[108]["task"], ("crm", "new only"))
        with self.assertRaisesRegex(RuntimeError, "new writes"):
            w.resume("legacy")
        w.resume("tasks")
        self.assertEqual(w.differences(), dict.fromkeys(FIELDS, 0))


if __name__ == "__main__":
    unittest.main()
