"""Command-line interface for fixture generation and grading."""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path

from .core import MAX_EVENTS, VARIANTS, ValidationError, fixture_events, parse_case, score

MAX_FILE_BYTES = 4 * 1024 * 1024


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError("duplicate JSON key")
        result[key] = value
    return result


def _constant(_):
    raise ValidationError("non-finite JSON number")


def _load_json(raw):
    return json.loads(raw, object_pairs_hook=_pairs, parse_constant=_constant)


def _read_bytes(path, limit=MAX_FILE_BYTES):
    with Path(path).open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValidationError("input exceeds aggregate 4 MiB limit")
    return raw


def _read(path):
    return _read_bytes(path).decode("utf-8")


def _case(path):
    return parse_case(_load_json(_read(path)))


def _trace(paths):
    # Replay complete, ordered segments, not prior score summaries. The limits
    # apply across the entire logical stream, including blank physical lines.
    byte_count = line_count = 0
    for path in paths:
        raw = _read_bytes(path, MAX_FILE_BYTES - byte_count)
        byte_count += len(raw)
        rows = raw.decode("utf-8").splitlines()
        line_count += len(rows)
        if line_count > MAX_EVENTS:
            raise ValidationError("trace: event limit exceeded")
        for row in rows:
            if row.strip():
                yield _load_json(row)


def _print(report):
    print(json.dumps(report, indent=2, ensure_ascii=True, sort_keys=True))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent-benchkit", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    fixture = sub.add_parser("fixture", help="emit a synthetic NDJSON trace")
    fixture.add_argument("case")
    fixture.add_argument("--variant", choices=VARIANTS, default="clean")
    grade = sub.add_parser("grade", help="score a local NDJSON trace")
    grade.add_argument("case")
    grade.add_argument("trace", nargs="+", help="ordered NDJSON segments (prefix first)")
    suite = sub.add_parser("suite", help="run deterministic controlled variants")
    suite.add_argument("case")
    args = parser.parse_args(argv)
    try:
        case = _case(args.case)
        if args.command == "fixture":
            for row in fixture_events(case, args.variant):
                print(json.dumps(row, sort_keys=True, ensure_ascii=True))
            return 0
        if args.command == "grade":
            report = score(case, _trace(args.trace))
            _print(report)
            return 0 if report["passed"] else 1
        reports = {}
        for variant in VARIANTS:
            report = score(case, fixture_events(case, variant))
            reports[variant] = {key: report[key] for key in
                                ("passed", "completion", "exact_replays", "violations", "issues", "pending")}
        expected_fault = {
            "missing-dependency": "DEPENDENCY_NOT_ACCEPTED",
            "stale-input": "STALE_INPUT",
            "wrong-result": "WRONG_RESULT",
            "conflicting-replay": "ID_CONFLICT",
        }
        expected_outcomes = (
            reports["clean"]["passed"] and reports["clean"]["exact_replays"] == 0
            and reports["duplicate"]["passed"] and reports["duplicate"]["exact_replays"] == 1
            and not any(reports[v]["passed"] for v in expected_fault)
            and all(reports[v]["issues"][0]["code"] == code
                    for v, code in expected_fault.items() if reports[v]["issues"])
            and all(reports[v]["issues"] for v in expected_fault)
        )
        _print({"schema_version": 1, "case": case.name,
                "expected_outcomes": expected_outcomes, "variants": reports})
        return 0 if expected_outcomes else 1
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        print(f"agent-benchkit: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
