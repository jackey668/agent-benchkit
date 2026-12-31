"""Synthetic Task recovery, using the unchanged Benchkit evidence scorer."""
import unittest
from copy import deepcopy
from dataclasses import replace

from agent_benchkit.core import artifact_digest, parse_case, reference_events, score
from agent_benchkit.snapshot import Scope, SnapshotGate
from tests.test_recovery import RAW


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.case = parse_case(RAW)
        self.root, self.child = reference_events(self.case)
        self.scope = Scope("local-fixture", "tenant-a", "remote-root", "context-a")

    def gate(self, prefix=None, event=None):
        event = self.root if event is None else event
        return SnapshotGate(self.case, [] if prefix is None else prefix,
                            self.scope, event["task_id"], "out", event["event_id"])

    def snapshot(self, state="TASK_STATE_COMPLETED", parts=None, artifact=True):
        return {"id": self.scope.task_id, "contextId": self.scope.context_id,
                "status": {"state": state, "timestamp": "same-fixture-time"},
                "artifacts": [{"artifactId": "out", "parts": [{"data": deepcopy(self.root)}]
                               if parts is None else parts}] if artifact else []}

    def test_snapshot_releases_child_once(self):
        gate = self.gate()
        old, current = gate.start(), gate.start()
        completion = self.snapshot()
        decision = gate.receive(current, self.scope, completion)
        releases = [decision.released]
        self.assertEqual(decision.code, "ACCEPTED")
        self.assertEqual(gate.receive(old, self.scope, self.snapshot("TASK_STATE_WORKING")).code,
                         "SUPERSEDED")
        repeated = gate.receive(current, self.scope, completion)
        self.assertEqual(repeated.code, "REPLAY")
        releases.append(repeated.released)
        later = gate.receive(gate.start(), self.scope, completion)
        self.assertEqual(later.code, "REPLAY")
        releases.append(later.released)
        self.assertEqual(sum(releases), 1)
        self.assertTrue(score(self.case, [self.root, self.child])["passed"])

    def test_scope_and_duplicate_ids(self):
        gate = self.gate()
        generation = gate.start()
        for field in ("server", "tenant", "task_id", "context_id"):
            self.assertEqual(gate.receive(generation, replace(self.scope, **{field: "other"}),
                                          self.snapshot()).code, "SCOPE_MISMATCH")
        for field in ("id", "contextId"):
            snap = self.snapshot()
            snap[field] = "other"
            self.assertEqual(gate.receive(generation, self.scope, snap).code, "INVALID_SNAPSHOT")
        snap = self.snapshot()
        snap["artifacts"] *= 2
        self.assertEqual(gate.receive(generation, self.scope, snap).code, "INVALID_SNAPSHOT")
        self.assertTrue(gate.receive(generation, self.scope, self.snapshot()).released)

    def test_current_snapshot_replaces_cached_work(self):
        gate = self.gate()
        self.assertEqual(gate.receive(gate.start(), self.scope,
                                      self.snapshot("TASK_STATE_WORKING")).code, "PENDING")
        self.assertEqual(gate.receive(gate.start(), self.scope,
                                      self.snapshot(artifact=False)).code, "MISSING_EVIDENCE")
        self.assertTrue(gate.receive(gate.start(), self.scope, self.snapshot()).released)

    def test_unavailable_current_response_does_not_revive_old_request(self):
        gate = self.gate()
        older, current = gate.start(), gate.start()
        self.assertEqual(gate.receive(current, self.scope, None).code, "UNCERTAIN")
        self.assertEqual(gate.receive(older, self.scope, self.snapshot()).code, "SUPERSEDED")
        self.assertEqual(gate.receive(current, self.scope, self.snapshot()).code, "RESPONSE_CONFLICT")
        self.assertTrue(gate.receive(gate.start(), self.scope, self.snapshot()).released)

    def test_terminal_and_blocking_states(self):
        for state, code in (("TASK_STATE_INPUT_REQUIRED", "ACTION_REQUIRED"),
                            ("TASK_STATE_AUTH_REQUIRED", "ACTION_REQUIRED"),
                            ("TASK_STATE_FAILED", "TERMINAL_WITHOUT_SUCCESS"),
                            ("TASK_STATE_CANCELED", "TERMINAL_WITHOUT_SUCCESS"),
                            ("TASK_STATE_REJECTED", "TERMINAL_WITHOUT_SUCCESS"),
                            ("TASK_STATE_SUBMITTED", "PENDING"),
                            ("UNKNOWN", "UNCERTAIN")):
            gate = self.gate()
            result = gate.receive(gate.start(), self.scope, self.snapshot(state))
            self.assertEqual(result.code, code)
            self.assertFalse(result.released)

    def test_benchkit_semantic_evidence(self):
        bad = deepcopy(self.child)
        bad["inputs"]["root"] = "0" * 64
        bad["artifact_sha256"] = artifact_digest("child", bad["inputs"], bad["value"])
        variants = [
            ([], self.child, "DEPENDENCY_NOT_ACCEPTED"),
            ([self.root], bad, "STALE_INPUT"),
            ([self.root], dict(self.child, role="wrong-role"), "WRONG_ROLE"),
            ([self.root], dict(self.child, artifact_sha256="0" * 64), "ARTIFACT_DIGEST_MISMATCH"),
            ([self.root], dict(self.child, value=99,
                               artifact_sha256=artifact_digest("child", self.child["inputs"], 99)),
             "WRONG_RESULT"),
            ([self.root], self.child, "ACCEPTED"),
        ]
        for prefix, event, code in variants:
            gate = self.gate(prefix, self.child)
            result = gate.receive(gate.start(), self.scope, self.snapshot(parts=[{"data": event}]))
            self.assertEqual(result.code, code)
            self.assertEqual(result.released, code == "ACCEPTED")

    def test_same_timestamp_is_not_a_revision(self):
        gate = self.gate()
        first = self.snapshot("TASK_STATE_WORKING")
        self.assertEqual(gate.receive(gate.start(), self.scope, first).code, "PENDING")
        second = self.snapshot()
        self.assertEqual(first["status"]["timestamp"], second["status"]["timestamp"])
        self.assertTrue(gate.receive(gate.start(), self.scope, second).released)
        changed = self.snapshot(parts=[{"data": dict(self.root, value=999)}])
        self.assertEqual(gate.receive(gate.start(), self.scope, changed).code, "RECEIPT_CONFLICT")

    def test_locally_committed_receipt_never_releases_twice(self):
        gate = self.gate([self.root])
        decision = gate.receive(gate.start(), self.scope, self.snapshot())
        self.assertEqual(decision.code, "REPLAY")
        self.assertFalse(decision.released)
        gate = self.gate([dict(self.root, role="wrong-role")])
        self.assertEqual(gate.receive(gate.start(), self.scope, self.snapshot()).code, "ID_CONFLICT")

    def test_replay_of_rejected_receipt_is_not_accepted_replay(self):
        rejected = dict(self.root, role="wrong-role")
        accepted = dict(self.root, event_id="root-retry")
        gate = self.gate([rejected, accepted])
        result = gate.receive(gate.start(), self.scope, self.snapshot(parts=[{"data": rejected}]))
        self.assertEqual(result.code, "RECEIPT_CONFLICT")
        self.assertFalse(result.released)

    def test_ambiguous_append_payloads_and_final_snapshot(self):
        # Two identical deltas have two possible histories. Do not grade or
        # reconstruct either from content equality; inspect the assembled Task.
        cached, incoming = ["A"], ["B", "B"]
        self.assertNotEqual(cached + incoming, ["A", "B"])
        self.assertNotEqual(cached + list(dict.fromkeys(incoming)), ["A", "B", "B"])
        gate = self.gate()
        delta = {"taskId": self.scope.task_id, "contextId": self.scope.context_id,
                 "artifact": {"artifactId": "out", "parts": [{"data": self.root}]},
                 "append": True, "lastChunk": True}
        self.assertFalse(gate.receive(gate.start(), self.scope, delta).released)
        self.assertFalse(gate.receive(gate.start(), self.scope,
                                      self.snapshot("TASK_STATE_WORKING")).released)
        self.assertEqual(gate.receive(gate.start(), self.scope, self.snapshot(parts=[
            {"data": self.root}, {"data": self.root}])).code, "INVALID_EVIDENCE")
        self.assertTrue(gate.receive(gate.start(), self.scope, self.snapshot()).released)
        self.assertFalse(gate.receive(gate.start(), self.scope, self.snapshot()).released)
