# Agent Benchkit

> **Get the source:** Clone this repository, or download the [original v0.1 source ZIP](agent-benchkit-source.zip) for an archived snapshot.

**A small, deterministic benchmark for multi-agent artifact handoffs.** Catch premature dependencies, stale evidence, incorrect results and conflicting replay without calling an LLM or sending data to a service.

Agent Benchkit is a protocol benchmark, not an agent framework or a language-model leaderboard. Each task has a role, an explicit dependency set, and a bounded integer operation. A submitted artifact carries the exact hashes of its accepted prerequisites. The evaluator independently calculates the expected output and preserves failures even after a repaired retry. Test your own scheduler by exporting its trace to the documented NDJSON format.

## Quick start

Requires Python 3.10+; no third-party runtime dependencies.

```sh
git clone https://github.com/jackey668/agent-benchkit.git
cd agent-benchkit
```

```sh
python -m agent_benchkit suite examples/synthetic_research.json
python -m agent_benchkit suite examples/synthetic_capacity.json
python -m agent_benchkit fixture examples/synthetic_research.json --variant clean > trace.ndjson
python -m agent_benchkit grade examples/synthetic_research.json trace.ndjson
python -m unittest discover -s tests -v
```

On Windows, use a shell that writes UTF-8 (e.g. PowerShell 7) when redirecting JSON. You can also install locally with `python -m pip install .` using an existing setuptools build environment. The resulting `agent-benchkit` command accepts the same arguments.

The suite grades controlled traces against six expected outcomes:

| Variant | Expected clean pass | What it exercises |
|---|:---:|---|
| clean | yes | all dependencies and results correctly bound |
| duplicate | yes | exact replay is idempotent |
| missing-dependency | no | artifact arrives before its parents |
| stale-input | no | downstream hash does not match accepted parent |
| wrong-result | no | valid hash but incorrect mathematical output |
| conflicting-replay | no | event ID reused with changed content |

A successful suite exit means the injected failures were correctly recognized by their expected error codes; it does not imply that all injected traces individually passed. No provider calls or real mailboxes are involved.

## Design

```mermaid
flowchart LR
  A[data agent: sample_count = 12] --> C[runner: valid_runs = 36]
  B[planner: repeats = 3] --> C
  A --> D[reviewer: control_runs = 15]
  B --> D
  C --> E[analyst: delta = 21]
  D --> E
```

Each edge represents a required accepted artifact, not a message that happens to mention a task. Independent roots may arrive in either order. The scorer validates the DAG, computes the reference arithmetic, and checks each event in file order. A task accepts its first valid artifact; a later event for the same task with a different ID is rejected. Exact duplicate event IDs replay the original disposition without changing task state. A correction after a structurally valid rejected event must use a new ID. Downstream tasks remain ineligible until all parents are accepted.

### Case schema (JSON)

- Top-level keys: `version: 1`, `name`, `tasks`.
- Task fields: `id`, `role`, `dependencies` (ordered list, no duplicates), `operation`, `operand`.
- `const` uses an integer operand and no dependencies; `sum`, `product`, `minimum`, `maximum` require at least one dependency and null operand; `subtract` requires exactly two dependencies and a null operand (first minus second).
- All results must remain within ±10¹². At most 128 tasks, no cycles, no missing dependency IDs. Identifiers are 1–64 ASCII letters/digits/underscore/dot/hyphen beginning with a letter.
- See the five-task [research DAG](examples/synthetic_research.json) and the eight-task [capacity DAG](examples/synthetic_capacity.json) with several roots and multiple task assignments per role.

### Trace schema (NDJSON, UTF-8)

Each line is one JSON object with **exactly** these keys:

```json
{
  "event_id": "evt-001",
  "task_id": "repeats",
  "role": "planner",
  "inputs": {},
  "value": 3,
  "artifact_sha256": "<64 lowercase hexadecimal characters>"
}
```

The example digest is a placeholder; generate a valid fixture using the CLI. Inputs map each dependency task ID to its accepted artifact digest. Compute `artifact_sha256` as SHA-256 of the UTF-8 canonical JSON for `{"task_id": ..., "inputs": ..., "value": ...}` using sorted object keys, no whitespace, no NaN and `ensure_ascii=False`. The library provides `artifact_digest` and `make_event`. Hashes bind values and prerequisite evidence, not actors or permissions. Role strings are descriptive; they are not authenticated identities.

### Replay after a disconnect

If a task runner retains its original ordered trace, grade the committed prefix followed by any newly recorded segments:

```sh
python -m agent_benchkit grade examples/synthetic_research.json before.ndjson after.ndjson
```

Each segment must contain complete UTF-8 NDJSON rows. The scorer reads them in the given order as one logical stream, even if the last complete row in a segment has no trailing newline. It does not join partial JSON fragments. An empty prefix is allowed. The existing 4 MiB and 1,024-line limits apply to the total of all segments, not separately to each file.

For example, if the acknowledgment of a committed parent was lost, record its exact retransmission with the original event ID, followed by its child. The scorer counts one replay, does not accept the parent twice, and still checks the child's input digest against the accepted parent. If the original event was rejected, the same ID remains reserved across segments; a corrected attempt needs a new ID and the historical violation remains in the report.

Keep the ordered original rows, including rejected events. A previous score report or a list of accepted receipts is **not** a sufficient recovery checkpoint: two rejected events with different payloads can have identical reports yet require different replay decisions. This command grades supplied segments; it does not provide durable transport, reconstruct missing events, resend messages, authenticate the log, or resume a live Agent.

### Synthetic task snapshot recovery (Python API)

The optional `agent_benchkit.snapshot.SnapshotGate` is a model-free example of a
recovery decision for **one** scoped task and one expected local event receipt.
It is inspired by [A2A v1.0.1 Get Task](https://a2a-protocol.org/v1.0.1/specification/#313-get-task),
not a complete A2A schema, client, or compatibility claim. A caller supplies
trusted fixture scope and the original recorded Benchkit prefix. The adapter
accepts a deliberately narrow assembled Task shape; it does not accept raw stream
updates or invent an event ID from a payload.

```python
import json
from pathlib import Path
from agent_benchkit.core import parse_case, reference_events
from agent_benchkit.snapshot import Scope, SnapshotGate

case = parse_case(json.loads(Path("examples/synthetic_research.json").read_text()))
event = reference_events(case)[0]  # fixture only, not an actual agent output
scope = Scope("fixture-server", "tenant-a", "remote-task", "context-a")
gate = SnapshotGate(case, [], scope, event["task_id"], "output", event["event_id"])
old, current = gate.start(), gate.start()
snapshot = {
    "id": scope.task_id, "contextId": scope.context_id,
    "status": {"state": "TASK_STATE_COMPLETED"},
    "artifacts": [{"artifactId": "output", "parts": [{"data": event}]}],
}
assert gate.receive(current, scope, snapshot).released
assert gate.receive(old, scope, snapshot).code == "SUPERSEDED"
assert not gate.receive(current, scope, snapshot).released
```

Each new recovery request supersedes earlier local callbacks. A snapshot is a
replacement of observed output, not an append; an absent expected artifact
cannot be obtained from earlier partial state. Only COMPLETED with evidence
that the existing scorer newly accepts releases once in this gate instance.
A locally committed exact accepted receipt replays without another release.
Unknown / unavailable task responses, failed, canceled, rejected, input/auth
required and pending states never release; conflicting evidence never releases.
The optional status timestamp is not a task revision. The gate is synchronous,
in-memory, and uses caller-supplied scope and receipt IDs; it does not establish
server freshness, authentication, durable history, or exactly-once remote
execution. Start a fresh request after uncertainty. For multiple tasks, preserve
the actual local event prefix and explicitly coordinate their gates externally.

A2A artifact update payloads do not require a portable per-update ID or offset.
Two equal append chunks might be retransmission or genuine repeated data;
neither blind append nor content deduplication establishes history. lastChunk
is not task completion. The recovery tests show the ambiguity without
implementing a stream or inferring remote events. The recovered assembled
snapshot must still pass role, dependency, digest and arithmetic checks.

### Scores

- `completion`: accepted tasks / total tasks.
- `exact_replays`: identical canonical event-ID repetitions (a changed ID payload is a violation).
- `violations`: count of rejected non-replay events, with ordered `issues` and machine-readable codes.
- `passed`: complete with zero violations. A fully recovered trace may have completion 1.0 but remain a non-clean pass because failures are retained.

The report includes accepted IDs and original receipts plus pending task IDs. The grade exit codes are 0 for a clean pass, 1 for incomplete/violating traces, and 2 for invalid files, case schemas or I/O failures. The fixture and suite commands return 2 for malformed cases; use cases with at least one dependency for the full fault suite.

Case files and aggregate trace input are each capped at 4 MiB; traces are capped at 1,024 physical lines across all segments. Duplicate JSON keys and non-finite JSON numbers are rejected. No trace fields are executed, no subprocess is launched by the evaluator, and no service connection is attempted.

## What this measures (and does not)

This is an isolated, CPU-only controlled check of artifact dependency and retry discipline. The integer tasks are synthetic proxies for a workflow, not claims about research correctness, agent reasoning quality, or provider performance. It does not run autonomous agents, enforce access-control permissions, authenticate provenance, measure latency, or prove that the recorded process actually happened. Generated traces are test fixtures, not agent results. The CLI can grade externally generated traces, but every producer is responsible for supplying honest evidence. File bounds are not a general sandbox.

## 中文简介

Agent Benchkit 是一个无需 API Key 的本地多 Agent 协作协议评测工具，验证任务依赖、产物一致性、错误结果、重复回执和过期输入。使用可控合成 DAG 与确定性评分，便于比较不同调度器的交接正确性。断线后可按原顺序传入多段 NDJSON 重新评分，保留已拒绝事件、原始回执和历史错误；评分报告本身不能代替原始日志。新增离线单任务快照恢复门控：验证请求作用域、当前完成状态及原始证据，拒绝旧响应和冲突回执，不推断丢失远端历史。它不是模型排行榜，也不声称已运行真实 Agent。完整任务与回执格式见上文。

## License and attribution

MIT. Project maintained under jackey668; initial implementation and documentation prepared with AI assistance. No external code or benchmark data is included. GitHub Actions configuration is provided for Linux/Windows; actual workflow results appear only after the repository runs CI.
