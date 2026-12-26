# Agent Benchkit

> **Get the source:** [Download the complete source ZIP](agent-benchkit-source.zip), extract it to a new directory, and run the commands below from the extracted directory. The archive includes the Python package, examples, tests, and CI configuration. Source tree publication is still in progress; local tests were run against the archived source, not GitHub Actions.

**A small, deterministic benchmark for multi-agent artifact handoffs.** Catch premature dependencies, stale evidence, incorrect results and conflicting replay without calling an LLM or sending data to a service.

Agent Benchkit is a protocol benchmark, not an agent framework or a language-model leaderboard. Each task has a role, an explicit dependency set, and a bounded integer operation. A submitted artifact carries the exact hashes of its accepted prerequisites. The evaluator independently calculates the expected output and preserves failures even after a repaired retry. Test your own scheduler by exporting its trace to the documented NDJSON format.

## Quick start

Requires Python 3.10+; no third-party runtime dependencies.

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

### Scores

- `completion`: accepted tasks / total tasks.
- `exact_replays`: identical canonical event-ID repetitions (a changed ID payload is a violation).
- `violations`: count of rejected non-replay events, with ordered `issues` and machine-readable codes.
- `passed`: complete with zero violations. A fully recovered trace may have completion 1.0 but remain a non-clean pass because failures are retained.

The report includes accepted IDs and original receipts plus pending task IDs. The grade exit codes are 0 for a clean pass, 1 for incomplete/violating traces, and 2 for invalid files, case schemas or I/O failures. The fixture and suite commands return 2 for malformed cases; use cases with at least one dependency for the full fault suite.

Input files are capped at 4 MiB and traces at 1,024 lines. Duplicate JSON keys and non-finite JSON numbers are rejected. No trace fields are executed, no subprocess is launched by the evaluator, and no service connection is attempted.

## What this measures (and does not)

This is an isolated, CPU-only controlled check of artifact dependency and retry discipline. The integer tasks are synthetic proxies for a workflow, not claims about research correctness, agent reasoning quality, or provider performance. It does not run autonomous agents, enforce access-control permissions, authenticate provenance, measure latency, or prove that the recorded process actually happened. Generated traces are test fixtures, not agent results. The CLI can grade externally generated traces, but every producer is responsible for supplying honest evidence. File bounds are not a general sandbox.

## 中文简介

Agent Benchkit 是一个无需 API Key 的本地多 Agent 协作协议评测工具，验证任务依赖、产物一致性、错误结果、重复回执和过期输入。使用可控合成 DAG 与确定性评分，便于比较不同调度器的交接正确性。它不是模型排行榜，也不声称已运行真实 Agent。完整任务与回执格式见上文。

## License and attribution

MIT. Project maintained under jackey668; initial implementation and documentation prepared with AI assistance. No external code or benchmark data is included. GitHub Actions configuration is provided for Linux/Windows; actual workflow results appear only after the repository runs CI.
