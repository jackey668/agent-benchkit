import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_benchkit.core import (
    ValidationError, artifact_digest, fixture_events, make_event,
    parse_case, reference_events, score,
)

ROOT = Path(__file__).resolve().parents[1]
CASE = ROOT / "examples" / "synthetic_research.json"


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.raw = json.loads(CASE.read_text(encoding="utf-8"))
        self.case = parse_case(self.raw)
        self.events = reference_events(self.case)

    def outcomes(self, variant):
        return score(self.case, fixture_events(self.case, variant))

    def test_clean_and_independent_task_order(self):
        report = self.outcomes("clean")
        self.assertTrue(report["passed"])
        self.assertEqual(report["completion"], 1.0)
        self.assertEqual(report["accepted"][-1]["value"], 21)
        self.raw["tasks"].reverse()
        self.assertEqual(reference_events(parse_case(self.raw)), self.events)

    def test_exact_duplicate_is_safe(self):
        report = self.outcomes("duplicate")
        self.assertTrue(report["passed"])
        self.assertEqual(report["exact_replays"], 1)
        self.assertEqual(report["tasks_accepted"], 5)
        self.assertEqual(report["events_observed"], 6)

    def test_conflicting_event_is_detected(self):
        report = self.outcomes("conflicting-replay")
        self.assertFalse(report["passed"])
        self.assertEqual(report["completion"], 1.0)
        self.assertEqual(report["issues"][0]["code"], "ID_CONFLICT")

    def test_missing_dependency_and_recovery(self):
        broken = fixture_events(self.case, "missing-dependency")
        report = score(self.case, broken)
        self.assertFalse(report["passed"])
        self.assertIn("DEPENDENCY_NOT_ACCEPTED", {x["code"] for x in report["issues"]})
        # The original prematurely submitted ID stays reserved. Replaying it
        # after its parents arrive remains idempotent, not a new acceptance.
        original = broken[0]
        result = score(self.case, broken + [original])
        self.assertIn(original["task_id"], result["pending"])
        self.assertEqual(result["exact_replays"], 1)
        # A newly authorized attempt with a fresh ID may complete the task.
        pending = set(report["pending"])
        recovered = broken + [
            dict(event, event_id="recovery-" + event["event_id"])
            for event in self.events if event["task_id"] in pending
        ]
        result = score(self.case, recovered)
        self.assertEqual(result["completion"], 1.0)
        self.assertFalse(result["passed"])  # fault retained, not hidden

    def test_stale_input_is_not_a_valid_artifact(self):
        report = self.outcomes("stale-input")
        self.assertFalse(report["passed"])
        self.assertIn("STALE_INPUT", {x["code"] for x in report["issues"]})

    def test_wrong_result_can_have_correct_hash(self):
        report = self.outcomes("wrong-result")
        self.assertIn("WRONG_RESULT", {x["code"] for x in report["issues"]})
        self.assertLess(report["completion"], 1.0)

    def test_invalid_hash_then_fresh_recovery(self):
        row = dict(self.events[0], artifact_sha256="0" * 64)
        report = score(self.case, [row] + self.events)
        self.assertIn("ARTIFACT_DIGEST_MISMATCH", {x["code"] for x in report["issues"]})
        self.assertIn("ID_CONFLICT", {x["code"] for x in report["issues"]})

    def test_wrong_role_and_unknown_task(self):
        first = dict(self.events[0], role="bad-role")
        unknown = dict(self.events[1], task_id="unknown")
        report = score(self.case, [first, unknown])
        self.assertEqual([x["code"] for x in report["issues"]], ["WRONG_ROLE", "UNKNOWN_TASK"])

    def test_second_id_for_accepted_task(self):
        report = score(self.case, self.events + [dict(self.events[0], event_id="again")])
        self.assertEqual(report["issues"][-1]["code"], "TASK_ALREADY_ACCEPTED")

    def test_dependency_set_mismatch(self):
        events = copy.deepcopy(self.events)
        event = next(x for x in events if x["inputs"])
        event["inputs"].clear()
        event["artifact_sha256"] = artifact_digest(event["task_id"], event["inputs"], event["value"])
        self.assertIn("DEPENDENCY_SET_MISMATCH",
                      {x["code"] for x in score(self.case, events)["issues"]})

    def test_non_integer_event_and_incomplete_trace(self):
        bad = dict(self.events[0], value=True)
        report = score(self.case, [bad])
        self.assertEqual(report["issues"][0]["code"], "INVALID_EVENT")
        self.assertEqual(report["completion"], 0)
        self.assertEqual(len(score(self.case, [])["pending"]), 5)

    def test_event_limit(self):
        with self.assertRaisesRegex(ValidationError, "event limit"):
            score(self.case, [self.events[0]] * 1025)

    def test_unknown_dependency(self):
        self.raw["tasks"][-1]["dependencies"][0] = "unknown"
        with self.assertRaisesRegex(ValidationError, "unknown dependency"):
            parse_case(self.raw)

    def test_cycle_rejected(self):
        self.raw["tasks"][0].update(operation="sum", operand=None, dependencies=["delta"])
        with self.assertRaisesRegex(ValidationError, "cycle"):
            parse_case(self.raw)

    def test_duplicate_task_id(self):
        self.raw["tasks"].append(self.raw["tasks"][0])
        with self.assertRaisesRegex(ValidationError, "duplicate ID"):
            parse_case(self.raw)

    def test_boolean_not_integer(self):
        self.raw["tasks"][0]["operand"] = False
        with self.assertRaisesRegex(ValidationError, "bounded integer"):
            parse_case(self.raw)

    def test_result_overflow(self):
        self.raw["tasks"][0]["operand"] = 10**12
        self.raw["tasks"][1]["operand"] = 10**12
        with self.assertRaisesRegex(ValidationError, "outside integer limit"):
            parse_case(self.raw)


class CLITests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "agent_benchkit", *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                              timeout=10)

    def test_suite(self):
        result = self.run_cli("suite", CASE)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["expected_outcomes"])
        self.assertEqual(len(report["variants"]), 6)

    def test_larger_case_suite_and_reference(self):
        path = ROOT / "examples" / "synthetic_capacity.json"
        result = self.run_cli("suite", path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["expected_outcomes"])
        case = parse_case(json.loads(path.read_text(encoding="utf-8")))
        values = {event["task_id"]: event["value"] for event in reference_events(case)}
        self.assertEqual(values["remaining"], 11)
        self.assertEqual(values["largest_queue"], 23)

    def test_fixture_and_grade(self):
        with tempfile.TemporaryDirectory(prefix="bench 中文") as folder:
            trace = Path(folder) / "events.ndjson"
            for variant, code in [("clean", 0), ("stale-input", 1)]:
                fixture = self.run_cli("fixture", CASE, "--variant", variant)
                self.assertEqual(fixture.returncode, 0, fixture.stderr)
                trace.write_text(fixture.stdout, encoding="utf-8")
                result = self.run_cli("grade", CASE, trace)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(json.loads(result.stdout)["passed"], code == 0)

    def test_duplicate_json_keys_and_nonfinite_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            trace = Path(folder) / "trace.ndjson"
            for invalid in ('{"a":1,"a":2}', '{"a":NaN}', '{"a": Infinity}'):
                trace.write_text(invalid, encoding="utf-8")
                result = self.run_cli("grade", CASE, trace)
                self.assertEqual(result.returncode, 2, result.stderr)

    def test_bad_case_and_oversized_file(self):
        with tempfile.TemporaryDirectory() as folder:
            bad = Path(folder) / "case.json"
            bad.write_text("{}", encoding="utf-8")
            self.assertEqual(self.run_cli("suite", bad).returncode, 2)
            bad.write_bytes(b" " * (4 * 1024 * 1024 + 1))
            self.assertEqual(self.run_cli("suite", bad).returncode, 2)


if __name__ == "__main__":
    unittest.main()
