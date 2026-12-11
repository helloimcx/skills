"""Queue admission decisions stay deterministic and side-effect free."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from codeloop.admission import plan_admission
from codeloop import trigger
import json
import tempfile
import shutil


class AdmissionPlanTests(unittest.TestCase):
    def items(self):
        return [
            {"id": "one", "key": "issue:45", "version": "v1", "kind": "handler",
             "state": "READY", "priority": 10, "created_at": 1},
            {"id": "review", "key": "review:12", "version": "r1", "kind": "reviewer",
             "state": "READY", "priority": 20, "created_at": 2},
            {"id": "running", "key": "issue:46", "version": "v2", "kind": "handler",
             "state": "RUNNING", "priority": 10, "created_at": 3},
        ]

    def test_only_ready_items_for_configured_loop_are_candidates(self):
        result = plan_admission(self.items(), "handler", {}, 0, 2, now=100)
        self.assertEqual(["issue:45"], [row["key"] for row in result["candidates"]])
        self.assertEqual("not_ready", result["decisions"][1]["reason"])

    def test_task_version_change_is_a_new_candidate(self):
        seen = {"handler:issue:45:v1": {"attempts": 1, "last_finished_at": 100}}
        changed = self.items()
        changed[0]["version"] = "v2"
        result = plan_admission(changed, "handler", seen, 0, 2, now=101)
        self.assertEqual(["v2"], [row["version"] for row in result["candidates"]])

    def test_retry_wait_uses_last_finished_time_and_exponential_cap(self):
        signature = "handler:issue:45:v1"
        seen = {signature: {"attempts": 2, "last_finished_at": 100}}
        waiting = plan_admission(self.items(), "handler", seen, 0, 2,
                                 now=159, retry_base_seconds=30,
                                 retry_max_seconds=60)
        self.assertEqual("backoff", waiting["decisions"][0]["reason"])
        due = plan_admission(self.items(), "handler", seen, 0, 2,
                             now=160, retry_base_seconds=30,
                             retry_max_seconds=60)
        self.assertEqual("retry_due", due["candidates"][0]["admission"])

    def test_capacity_rejection_does_not_consume_retry_attempt(self):
        plan = plan_admission(self.items(), "handler", {}, 2, 2, now=100)
        self.assertEqual("capacity", plan["decisions"][0]["reason"])
        self.assertEqual({}, plan["next_state"])

    def test_priority_then_creation_order_is_deterministic(self):
        items = self.items()[:1] + [{"id": "two", "key": "issue:47", "version": "v1",
                                    "kind": "handler", "state": "READY",
                                    "priority": 20, "created_at": 4}]
        plan = plan_admission(items, "handler", {}, 0, 1, now=100)
        self.assertEqual(["issue:47"], [row["key"] for row in plan["candidates"]])
        self.assertEqual("capacity", plan["decisions"][1]["reason"])


class FakeDb:
    def __init__(self):
        self.active = 0
        self.execution_items = {}

    def execute(self, sql, args=()):
        if "SELECT item_id" in sql:
            item_id = self.execution_items.get(args[0])
            return FakeRow({"item_id": item_id} if item_id else None)
        return self

    def fetchone(self):
        return {"n": self.active}


class FakeRow:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class FakeStore:
    def __init__(self):
        self.events = []
        self.db = FakeDb()

    def latest_event_id(self):
        return self.events[-1]["id"] if self.events else 0

    def events_after(self, cursor, limit=500):
        return [event for event in self.events if event["id"] > cursor][:limit]


class FakeAdmissionService:
    def __init__(self, state_dir):
        self.state_dir = str(state_dir)
        self.store = FakeStore()
        self.rows = []

    def status(self):
        return {"enabled": True, "state_dir": self.state_dir,
                "snapshot_fresh": True, "sync_error": None}

    def items(self, kind=None):
        return [row for row in self.rows if kind is None or row["kind"] == kind]


class AdmissionEventTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="admission-test-"))
        (self.tmp / "repo").mkdir()
        (self.tmp / "entry.md").write_text("entry", encoding="utf-8")
        (self.tmp / "rules.md").write_text("rules", encoding="utf-8")
        self.state_dir = self.tmp / "state"
        self.service = FakeAdmissionService(self.state_dir)
        self.config = self.tmp / "triggers.json"
        self.write_config("shadow")
        self.spawned = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_config(self, mode, loop="handler"):
        self.config.write_text(json.dumps({
            "loop": loop, "repo_cwd": str(self.tmp / "repo"),
            "entry_doc": str(self.tmp / "entry.md"),
            "rules_doc": str(self.tmp / "rules.md"),
            "rules": [{"title_prefix_any": ["[BUG]"]}],
            "admission": {"mode": mode, "retry_base_seconds": 10,
                          "retry_max_seconds": 40, "claim_timeout_seconds": 20},
        }), encoding="utf-8")

    def invoke(self, now=100):
        return trigger.run_admission_once(
            self.config, service_factory=lambda _cfg: self.service,
            config_provider=lambda _path, _cwd: {"state_dir": str(self.state_dir)},
            spawn_fn=lambda *args, **kwargs: self.spawned.append((args, kwargs)) or
            {"pid": 123}, now=now)

    def test_shadow_consumes_new_version_event_without_spawning(self):
        self.assertEqual("ADMISSION_BOOTSTRAPPED", self.invoke()["event"])
        self.service.rows = [dict(self.items()[0])]
        self.service.store.events.append({
            "id": 1, "kind": "item.created", "created_at": 101,
            "payload": {"id": "one", "key": "issue:45", "version": "v1"}})
        result = self.invoke(now=101)
        self.assertEqual("ADMISSION_PLANNED", result["event"])
        self.assertEqual("shadow_candidate", result["decisions"][0]["decision"])
        self.assertEqual([], self.spawned)

    def test_enforce_dispatches_one_targeted_round_then_waits_for_claim(self):
        self.write_config("enforce")
        self.assertEqual("ADMISSION_BOOTSTRAPPED", self.invoke()["event"])
        self.service.rows = [dict(self.items()[0])]
        self.service.store.events.append({
            "id": 1, "kind": "item.created", "created_at": 101,
            "payload": {"id": "one", "key": "issue:45", "version": "v1"}})
        first = self.invoke(now=101)
        self.assertEqual(1, len(self.spawned))
        self.assertIn("claim --loop handler --item issue:45",
                      self.spawned[0][0][2])
        second = self.invoke(now=102)
        self.assertEqual(1, len(self.spawned))
        self.assertEqual([], second["started"])

    def test_reviewer_event_targets_the_exact_review_item(self):
        self.write_config("enforce", loop="reviewer")
        self.invoke()
        self.service.rows = [{"id": "r1", "key": "review:12", "version": "rev1",
                              "kind": "reviewer", "state": "READY", "priority": 20,
                              "created_at": 1}]
        self.service.store.events.append({
            "id": 1, "kind": "item.created", "created_at": 101,
            "payload": {"id": "r1", "key": "review:12", "version": "rev1"}})
        self.invoke(now=101)
        self.assertIn("claim --loop reviewer --item review:12",
                      self.spawned[0][0][2])

    def test_capacity_wait_does_not_consume_retry_and_dispatches_when_free(self):
        self.write_config("enforce")
        self.invoke()
        self.service.rows = [dict(self.items()[0])]
        self.service.store.events.append({
            "id": 1, "kind": "item.created", "created_at": 101,
            "payload": {"id": "one", "key": "issue:45", "version": "v1"}})
        self.service.store.db.active = 1
        full = self.invoke(now=101)
        self.assertEqual("capacity", full["decisions"][0]["reason"])
        state = json.loads((self.state_dir / trigger.ADMISSION_STATE_FILE).read_text())
        self.assertEqual(0, state["history"]["handler:issue:45:v1"]["attempts"])
        self.service.store.db.active = 0
        ready = self.invoke(now=102)
        self.assertEqual(1, len(self.spawned))
        self.assertEqual(1, len(ready["started"]))

    def test_missing_claim_is_suppressed_without_burning_execution_budget(self):
        self.write_config("enforce")
        self.invoke()
        self.service.rows = [dict(self.items()[0])]
        self.service.store.events.append({
            "id": 1, "kind": "item.created", "created_at": 101,
            "payload": {"id": "one", "key": "issue:45", "version": "v1"}})
        self.invoke(now=101)
        self.assertEqual([], self.invoke(now=120)["started"])
        self.assertEqual([], self.invoke(now=140)["started"])
        state = json.loads((self.state_dir / trigger.ADMISSION_STATE_FILE).read_text())
        record = state["history"]["handler:issue:45:v1"]
        self.assertEqual(0, record["attempts"])
        self.assertTrue(record["retry_suppressed"])
        self.assertEqual("claim_unconfirmed", record["last_failure"])

    def test_observed_execution_interruption_retries_after_event_time_backoff(self):
        self.write_config("enforce")
        self.invoke()
        self.service.rows = [dict(self.items()[0])]
        self.service.store.events.append({
            "id": 1, "kind": "item.created", "created_at": 101,
            "payload": {"id": "one", "key": "issue:45", "version": "v1"}})
        self.invoke(now=101)
        self.service.rows[0]["state"] = "RUNNING"
        self.service.store.events.append({
            "id": 2, "kind": "execution.claimed", "created_at": 105,
            "payload": {"id": "exec-1", "item_id": "one"}})
        self.invoke(now=105)
        self.service.rows[0]["state"] = "READY"
        self.service.store.db.execution_items["exec-1"] = "one"
        self.service.store.events.append({
            "id": 3, "kind": "execution.swept", "created_at": 110,
            "payload": {"id": "exec-1", "state": "CANCELLED"}})
        self.assertEqual([], self.invoke(now=119)["started"])
        retry = self.invoke(now=120)
        self.assertEqual(2, len(self.spawned))
        self.assertEqual("retry_due", retry["decisions"][0]["reason"])

    def test_claim_competition_does_not_consume_failure_budget(self):
        self.write_config("enforce")
        self.invoke()
        self.service.rows = [dict(self.items()[0])]
        self.service.store.events.append({
            "id": 1, "kind": "item.created", "created_at": 101,
            "payload": {"id": "one", "key": "issue:45", "version": "v1"}})
        self.invoke(now=101)
        self.service.rows[0]["state"] = "RUNNING"
        result = self.invoke(now=121)
        self.assertEqual(1, len(self.spawned))
        state = json.loads((self.state_dir / trigger.ADMISSION_STATE_FILE).read_text())
        record = state["history"]["handler:issue:45:v1"]
        self.assertEqual(0, record["attempts"])
        self.assertEqual("claim_competition", record["last_failure"])
        self.assertTrue(record["retry_suppressed"])

    def items(self):
        return [{"id": "one", "key": "issue:45", "version": "v1",
                 "kind": "handler", "state": "READY", "priority": 10,
                 "created_at": 1}]


if __name__ == "__main__":
    unittest.main()
