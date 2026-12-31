"""Offline snapshot recovery contract, not an A2A client or event-history repair."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from .core import Case, ValidationError, canonical, score


@dataclass(frozen=True)
class Scope:
    server: str
    tenant: str
    task_id: str
    context_id: str

    def __post_init__(self):
        if any(not isinstance(x, str) or not x for x in
               (self.server, self.tenant, self.task_id, self.context_id)):
            raise ValidationError("scope: expected four nonempty strings")


@dataclass(frozen=True)
class Decision:
    code: str
    released: bool = False


class SnapshotGate:
    """One synthetic task/receipt; generations are local, never server revisions.

    Supply the original locally recorded prefix; a report is insufficient.
    Only a complete Task snapshot can supply one Benchkit event. No remote
    delta is reconstructed. The caller supplies the trusted request scope.
    """

    def __init__(self, case: Case, prefix: list[dict], scope: Scope,
                 task_id: str, artifact_id: str, event_id: str):
        if task_id not in case.by_id or not artifact_id or not event_id:
            raise ValidationError("unknown task or empty artifact / event ID")
        self.case = case
        self.scope = scope
        self.task_id = task_id
        self.artifact_id = artifact_id
        self.event_id = event_id
        self._prefix = deepcopy(prefix)
        self._accepted = None
        self._generation = 0
        self._settled = False
        self._snapshot = None
        self._last_code = None

    def start(self) -> int:
        """Start another local recovery request; supersede earlier callbacks."""
        self._generation += 1
        self._settled = False
        self._snapshot = None
        self._last_code = None
        return self._generation

    def receive(self, generation: int, scope: Scope, snapshot: dict | None) -> Decision:
        """None denotes no trustworthy Task response, including TaskNotFound."""
        if self._generation == 0 or type(generation) is not int or generation != self._generation:
            return Decision("SUPERSEDED")
        if scope != self.scope:
            return Decision("SCOPE_MISMATCH")
        if snapshot is None:
            if self._settled:
                return Decision("SAME_RESPONSE" if self._snapshot is None else "RESPONSE_CONFLICT")
            self._settled = True
            self._last_code = "UNCERTAIN"
            return Decision("UNCERTAIN")
        if (not isinstance(snapshot, dict)
                or set(snapshot) != {"id", "contextId", "status", "artifacts"}
                or snapshot["id"] != scope.task_id
                or snapshot["contextId"] != scope.context_id):
            return Decision("INVALID_SNAPSHOT")
        status = snapshot["status"]
        if (not isinstance(status, dict) or not {"state"} <= set(status)
                or not set(status) <= {"state", "timestamp"}
                or not isinstance(status["state"], str)
                or ("timestamp" in status and not isinstance(status["timestamp"], str))):
            return Decision("INVALID_SNAPSHOT")
        artifacts = snapshot["artifacts"]
        if not isinstance(artifacts, list) or len(artifacts) > 128:
            return Decision("INVALID_SNAPSHOT")
        by_id = {}
        for artifact in artifacts:
            if (not isinstance(artifact, dict) or set(artifact) != {"artifactId", "parts"}
                    or not isinstance(artifact["artifactId"], str)
                    or not artifact["artifactId"]
                    or artifact["artifactId"] in by_id
                    or not isinstance(artifact["parts"], list) or not artifact["parts"]):
                return Decision("INVALID_SNAPSHOT")
            by_id[artifact["artifactId"]] = artifact["parts"]
        # A complete snapshot replaces prior state, never appends to it.
        try:
            fingerprint = canonical(snapshot)
        except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError):
            return Decision("INVALID_SNAPSHOT")
        if self._settled:
            if fingerprint == self._snapshot:
                return Decision("REPLAY" if self._last_code in {"ACCEPTED", "REPLAY"} else "SAME_RESPONSE")
            return Decision("RESPONSE_CONFLICT")
        self._settled = True
        self._snapshot = fingerprint
        state = status["state"]
        if state in {"TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED"}:
            return Decision("ACTION_REQUIRED")
        if state in {"TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED"}:
            return Decision("TERMINAL_WITHOUT_SUCCESS")
        if state in {"TASK_STATE_WORKING", "TASK_STATE_SUBMITTED"}:
            return Decision("PENDING")
        if state != "TASK_STATE_COMPLETED":
            return Decision("UNCERTAIN")
        parts = by_id.get(self.artifact_id)
        if parts is None:
            return Decision("MISSING_EVIDENCE")
        if len(parts) != 1 or not isinstance(parts[0], dict) or set(parts[0]) != {"data"}:
            return Decision("INVALID_EVIDENCE")
        event = parts[0]["data"]
        if (not isinstance(event, dict) or event.get("task_id") != self.task_id
                or event.get("event_id") != self.event_id):
            return Decision("INVALID_EVIDENCE")
        if self._accepted is not None:
            self._last_code = "REPLAY" if canonical(event) == canonical(self._accepted) else "RECEIPT_CONFLICT"
            return Decision(self._last_code)
        try:
            prior = score(self.case, self._prefix)
            trial = score(self.case, [*self._prefix, event])
        except ValidationError:
            return Decision("INVALID_EVIDENCE")
        previous_ids = {e["task_id"] for e in prior["accepted"]}
        if self.task_id in previous_ids:
            # A lost acknowledgement with locally accepted original receipt
            # may be replayed, but it cannot cause another child release.
            accepted_event = next(e for e in prior["accepted"] if e["task_id"] == self.task_id)
            if (accepted_event["event_id"] == self.event_id
                    and trial["exact_replays"] == prior["exact_replays"] + 1):
                self._accepted = deepcopy(event)
                self._last_code = "REPLAY"
                return Decision("REPLAY")
            return Decision("RECEIPT_CONFLICT")
        if trial["violations"] != prior["violations"]:
            return Decision(trial["issues"][-1]["code"])
        current_ids = {e["task_id"] for e in trial["accepted"]}
        if self.task_id not in current_ids or current_ids != previous_ids | {self.task_id}:
            return Decision("INVALID_EVIDENCE")
        self._accepted = deepcopy(event)
        self._last_code = "ACCEPTED"
        return Decision("ACCEPTED", released=True)
