"""Regression tests for replaying the durable ordered trace across disconnects."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_benchkit.core import make_event, parse_case, reference_events, score


ROOT = Path(__file__).resolve().parents[1]
RAW = {
    "version": 1, "name": "recovery",
    "tasks": [
        {"id": "root", "role": "planner", "dependencies": [],
         "operation": "const", "operand": 2},
        {"id": "child", "role": "reviewer", "dependencies": ["root"],
         "operation": "sum", "operand": None},
    ],
}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="replay-中文-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.path = self.folder / "case.json"
        self.path.write_text(json.dumps(RAW), encoding="utf-8")
        self.case = parse_case(RAW)
        self.root, self.child = reference_events(self.case)

    def write(self, name, rows):
        path = self.folder / name
        # A committed final row need not have a trailing LF.
        path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        return path

    def cli(self, *paths):
        return subprocess.run(
            [sys.executable, "-m", "agent_benchkit", "grade", str(self.path),
             *map(str, paths)], cwd=ROOT, capture_output=True,
            text=True, encoding="utf-8", timeout=10)

    def compare(self, prefix, suffix):
        p = self.write("prefix.ndjson", prefix)
        s = self.write("suffix.ndjson", suffix)
        whole = self.write("whole.ndjson", prefix + suffix)
        split, continuous = self.cli(p, s), self.cli(whole)
        self.assertIn(continuous.returncode, [0, 1], continuous.stderr)
        self.assertEqual(split.returncode, continuous.returncode, split.stderr)
        result = json.loads(split.stdout)
        self.assertEqual(result, json.loads(continuous.stdout))
        self.assertEqual(result, score(self.case, prefix + suffix))
        return result

    def test_lost_ack_of_committed_parent(self):
        report = self.compare([self.root], [self.root, self.child])
        self.assertTrue(report["passed"])
        self.assertEqual(report["exact_replays"], 1)
        self.assertEqual(report["tasks_accepted"], 2)
        self.assertEqual(report["accepted"][0]["artifact_sha256"],
                         self.child["inputs"]["root"])

    def test_identical_score_is_not_a_recovery_checkpoint(self):
        event = make_event(self.case.by_id["root"], "evt-a", {}, 2)
        a, b = dict(event, role="typo-a"), dict(event, role="typo-b")
        self.assertEqual(score(self.case, [a]), score(self.case, [b]))
        exact = self.compare([a], [a])
        conflict = self.compare([b], [a])
        self.assertEqual(exact["exact_replays"], 1)
        self.assertEqual([i["code"] for i in exact["issues"]], ["WRONG_ROLE"])
        self.assertEqual(conflict["exact_replays"], 0)
        self.assertEqual([i["code"] for i in conflict["issues"]],
                         ["WRONG_ROLE", "ID_CONFLICT"])
        self.assertEqual(conflict["issues"][-1]["event_index"], 2)

    def test_rejected_child_needs_fresh_id(self):
        report = self.compare([self.child], [self.root, self.child])
        self.assertEqual(report["pending"], ["child"])
        self.assertEqual(report["exact_replays"], 1)
        report = self.compare([self.child], [self.root, self.child,
                              dict(self.child, event_id="child-retry")])
        self.assertEqual(report["completion"], 1.0)
        self.assertFalse(report["passed"])
        self.assertEqual([i["code"] for i in report["issues"]],
                         ["DEPENDENCY_NOT_ACCEPTED"])

    def test_empty_prefix_and_three_segments(self):
        paths = [self.write("empty.ndjson", []),
                 self.write("root.ndjson", [self.root]),
                 self.write("child.ndjson", [self.child])]
        result = self.cli(*paths)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), score(self.case, [self.root, self.child]))

    def test_aggregate_byte_and_line_limits(self):
        p, s = self.folder / "p", self.folder / "s"
        for first, second in [(b" " * (2 * 1024 * 1024), b" " * (2 * 1024 * 1024 + 1)),
                              (b"\n" * 512, b"\n" * 513)]:
            p.write_bytes(first)
            s.write_bytes(second)
            result = self.cli(p, s)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(result.stdout, "")
        p.write_bytes(b" " * (2 * 1024 * 1024))
        s.write_bytes(b" " * (2 * 1024 * 1024))
        self.assertEqual(self.cli(p, s).returncode, 1)
        p.write_bytes(b"\n" * 512)
        s.write_bytes(b"\n" * 512)
        self.assertEqual(self.cli(p, s).returncode, 1)

    def test_partial_fragment_is_not_joined_or_reported(self):
        p, s = self.folder / "p", self.folder / "s"
        raw = json.dumps(self.root).encode("utf-8")
        p.write_bytes(raw[:20])
        s.write_bytes(raw[20:])
        result = self.cli(p, s)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        p.write_bytes(raw)
        s.write_bytes(b'{"x":1,"x":2}')
        result = self.cli(p, s)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
