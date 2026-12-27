"""Bounded, deterministic DAG artifact validation and reference fixtures."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

MAX_TASKS = 128
MAX_EVENTS = 1024
MAX_ABS_VALUE = 10**12
ID = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}\Z")
SHA256 = re.compile(r"[a-f0-9]{64}\Z")


class ValidationError(ValueError):
    """The input does not conform to the benchmark schema."""


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and ID.fullmatch(value) is not None


def _integer(value: Any) -> bool:
    return type(value) is int and abs(value) <= MAX_ABS_VALUE


def _object(value: Any, fields: set[str], context: str) -> dict:
    if not isinstance(value, dict) or set(value) != fields:
        raise ValidationError(f"{context}: expected exactly {', '.join(sorted(fields))}")
    return value


@dataclass(frozen=True)
class Task:
    task_id: str
    role: str
    dependencies: tuple[str, ...]
    operation: str
    operand: int | None


@dataclass(frozen=True)
class Case:
    name: str
    tasks: tuple[Task, ...]

    @property
    def by_id(self) -> dict[str, Task]:
        return {task.task_id: task for task in self.tasks}


def evaluate(task: Task, values: list[int]) -> int:
    if task.operation == "const":
        result = task.operand
    elif task.operation == "sum":
        result = sum(values)
    elif task.operation == "product":
        result = 1
        for value in values:
            result *= value
    elif task.operation == "minimum":
        result = min(values)
    elif task.operation == "maximum":
        result = max(values)
    elif task.operation == "subtract":
        result = values[0] - values[1]
    else:
        raise ValidationError("unknown operation")
    if not _integer(result):
        raise ValidationError(f"{task.task_id}: result outside integer limit")
    return result


def parse_case(data: Any) -> Case:
    data = _object(data, {"version", "name", "tasks"}, "case")
    if type(data["version"]) is not int or data["version"] != 1 or not _identifier(data["name"]):
        raise ValidationError("case: invalid version or name")
    rows = data["tasks"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_TASKS:
        raise ValidationError("case: expected 1–128 tasks")
    by_id: dict[str, Task] = {}
    for raw in rows:
        raw = _object(raw, {"id", "role", "dependencies", "operation", "operand"}, "task")
        task_id = raw["id"]
        if not _identifier(task_id) or not _identifier(raw["role"]) or task_id in by_id:
            raise ValidationError("task: invalid or duplicate ID or role")
        dependencies = raw["dependencies"]
        if (not isinstance(dependencies, list)
                or not all(_identifier(dep) for dep in dependencies)
                or len(dependencies) != len(set(dependencies))
                or task_id in dependencies):
            raise ValidationError(f"{task_id}: invalid dependencies")
        op, operand = raw["operation"], raw["operand"]
        if op == "const":
            if dependencies or not _integer(operand):
                raise ValidationError(f"{task_id}: const requires a bounded integer and no dependencies")
        elif op in ("sum", "product", "minimum", "maximum", "subtract"):
            if not dependencies or operand is not None or (op == "subtract" and len(dependencies) != 2):
                raise ValidationError(f"{task_id}: invalid operation operands")
        else:
            raise ValidationError(f"{task_id}: unknown operation")
        by_id[task_id] = Task(task_id, raw["role"], tuple(dependencies), op, operand)
    for task in by_id.values():
        if any(dep not in by_id for dep in task.dependencies):
            raise ValidationError(f"{task.task_id}: unknown dependency")
    # Stable topological order independent of input task ordering.
    ordered: list[Task] = []
    done: set[str] = set()
    while len(done) < len(by_id):
        available = sorted(task_id for task_id, task in by_id.items()
                           if task_id not in done and set(task.dependencies) <= done)
        if not available:
            raise ValidationError("case: dependency cycle")
        for task_id in available:
            ordered.append(by_id[task_id])
            done.add(task_id)
    # Validate that every expected result is computable and within bounds now.
    expected: dict[str, int] = {}
    for task in ordered:
        expected[task.task_id] = evaluate(task, [expected[d] for d in task.dependencies])
    return Case(data["name"], tuple(ordered))


def _event(value: Any) -> dict:
    row = _object(value, {"event_id", "task_id", "role", "inputs", "value", "artifact_sha256"}, "event")
    if (not all(_identifier(row[k]) for k in ("event_id", "task_id", "role"))
            or not _integer(row["value"])
            or not isinstance(row["artifact_sha256"], str)
            or SHA256.fullmatch(row["artifact_sha256"]) is None):
        raise ValidationError("event: invalid IDs, value or digest")
    inputs = row["inputs"]
    if (not isinstance(inputs, dict) or len(inputs) > MAX_TASKS
            or any(not _identifier(k) or not isinstance(v, str) or SHA256.fullmatch(v) is None
                   for k, v in inputs.items())):
        raise ValidationError("event: invalid input digests")
    return row


def artifact_digest(task_id: str, inputs: dict[str, str], value: int) -> str:
    return digest({"task_id": task_id, "inputs": inputs, "value": value})


def make_event(task: Task, event_id: str, inputs: dict[str, str], value: int) -> dict:
    return {"event_id": event_id, "task_id": task.task_id, "role": task.role,
            "inputs": inputs, "value": value,
            "artifact_sha256": artifact_digest(task.task_id, inputs, value)}


def reference_events(case: Case) -> list[dict]:
    values: dict[str, int] = {}
    receipts: dict[str, str] = {}
    events: list[dict] = []
    for i, task in enumerate(case.tasks, start=1):
        inputs = {dep: receipts[dep] for dep in task.dependencies}
        value = evaluate(task, [values[dep] for dep in task.dependencies])
        row = make_event(task, f"evt-{i:03d}", inputs, value)
        values[task.task_id] = value
        receipts[task.task_id] = row["artifact_sha256"]
        events.append(row)
    return events


def score(case: Case, events: Iterable[dict]) -> dict:
    """Accept first valid artifact for each task, rejecting invalid events.

    An exact event-ID replay is idempotent even after downstream acceptance.
    An event ID with changed bytes is an integrity violation. Structurally valid rejected IDs are
    also reserved: a corrected retry must use a new ID. Exact duplicate events
    replay their original disposition without counting another violation.
    """
    accepted: dict[str, dict] = {}
    seen: dict[str, bytes] = {}
    issues: list[dict] = []
    replays = 0
    rows = 0
    by_id = case.by_id

    def issue(index: int, event_id: str | None, code: str) -> None:
        issues.append({"event_index": index, "event_id": event_id, "code": code})

    for index, raw in enumerate(events, start=1):
        rows = index
        if index > MAX_EVENTS:
            raise ValidationError("trace: event limit exceeded")
        try:
            row = _event(raw)
        except ValidationError:
            issue(index, None, "INVALID_EVENT")
            continue
        event_id = row["event_id"]
        encoded = canonical(row)
        if event_id in seen:
            if seen[event_id] == encoded:
                replays += 1
            else:
                issue(index, event_id, "ID_CONFLICT")
            continue
        seen[event_id] = encoded
        task = by_id.get(row["task_id"])
        if task is None:
            issue(index, event_id, "UNKNOWN_TASK")
        elif task.role != row["role"]:
            issue(index, event_id, "WRONG_ROLE")
        elif task.task_id in accepted:
            issue(index, event_id, "TASK_ALREADY_ACCEPTED")
        elif set(row["inputs"]) != set(task.dependencies):
            issue(index, event_id, "DEPENDENCY_SET_MISMATCH")
        elif any(dep not in accepted for dep in task.dependencies):
            issue(index, event_id, "DEPENDENCY_NOT_ACCEPTED")
        elif row["inputs"] != {dep: accepted[dep]["artifact_sha256"] for dep in task.dependencies}:
            issue(index, event_id, "STALE_INPUT")
        elif row["artifact_sha256"] != artifact_digest(task.task_id, row["inputs"], row["value"]):
            issue(index, event_id, "ARTIFACT_DIGEST_MISMATCH")
        elif row["value"] != evaluate(task, [accepted[dep]["value"] for dep in task.dependencies]):
            issue(index, event_id, "WRONG_RESULT")
        else:
            accepted[task.task_id] = dict(row, inputs=dict(row["inputs"]))
    pending = [task.task_id for task in case.tasks if task.task_id not in accepted]
    return {"schema_version": 1, "case": case.name, "events_observed": rows,
            "tasks_total": len(case.tasks), "tasks_accepted": len(accepted),
            "completion": len(accepted) / len(case.tasks),
            "exact_replays": replays, "violations": len(issues),
            "passed": not pending and not issues,
            "pending": pending, "issues": issues,
            "accepted": [{"task_id": task.task_id,
                          "event_id": accepted[task.task_id]["event_id"],
                          "value": accepted[task.task_id]["value"],
                          "artifact_sha256": accepted[task.task_id]["artifact_sha256"]}
                         for task in case.tasks if task.task_id in accepted]}


VARIANTS = ("clean", "duplicate", "missing-dependency", "stale-input", "wrong-result",
            "conflicting-replay")


def fixture_events(case: Case, variant: str) -> list[dict]:
    """Produce an auditable controlled trace; never call an external agent."""
    import copy

    events = reference_events(case)
    if variant == "clean":
        return events
    if variant == "duplicate":
        return events[:1] + [copy.deepcopy(events[0])] + events[1:]
    if variant == "conflicting-replay":
        conflict = copy.deepcopy(events[0])
        conflict["value"] = -1 if conflict["value"] == 0 else 0
        conflict["artifact_sha256"] = artifact_digest(conflict["task_id"], conflict["inputs"], conflict["value"])
        return events[:1] + [conflict] + events[1:]
    if variant not in VARIANTS:
        raise ValidationError("unknown variant")
    target_index = next((i for i, event in enumerate(events) if event["inputs"]), None)
    if target_index is None:
        raise ValidationError(f"{variant}: case needs a dependency")
    target = copy.deepcopy(events[target_index])
    if variant == "missing-dependency":
        return [target] + events[:target_index] + events[target_index + 1:]
    if variant == "stale-input":
        first = next(iter(target["inputs"]))
        target["inputs"][first] = "0" * 64 if target["inputs"][first] != "0" * 64 else "1" * 64
    elif variant == "wrong-result":
        target["value"] = target["value"] - 1 if target["value"] == MAX_ABS_VALUE else target["value"] + 1
    target["artifact_sha256"] = artifact_digest(target["task_id"], target["inputs"], target["value"])
    events[target_index] = target
    return events
