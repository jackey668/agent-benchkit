"""Build the local wheel and exercise only its installed CLI in a fresh venv."""
from pathlib import Path
import argparse
import json
import os
import subprocess
import sys
import tempfile
import venv
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-build", action="store_true",
                        help="use an already provisioned build environment")
    args = parser.parse_args()
    build_options = ["--no-index", "--no-build-isolation"] if args.offline_build else []
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    with tempfile.TemporaryDirectory(prefix="benchkit-wheel-") as tmp:
        work = Path(tmp)
        wheels = work / "wheels"
        wheels.mkdir()
        subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps",
                        "--wheel-dir", str(wheels), *build_options, str(ROOT)], check=True, env=env, cwd=work)
        wheel, = wheels.glob("agent_benchkit-*.whl")
        with zipfile.ZipFile(wheel) as built:
            metadata, = [name for name in built.namelist() if name.endswith(".dist-info/METADATA")]
            assert b"License-Expression: MIT" in built.read(metadata)
            assert any(name.endswith(".dist-info/licenses/LICENSE") for name in built.namelist())
        virtual = work / "venv"
        venv.EnvBuilder(with_pip=True).create(virtual)
        bin_dir = virtual / ("Scripts" if os.name == "nt" else "bin")
        python = bin_dir / ("python.exe" if os.name == "nt" else "python")
        command = bin_dir / ("agent-benchkit.exe" if os.name == "nt" else "agent-benchkit")
        subprocess.run([str(python), "-m", "pip", "install", "--no-index", "--no-deps", str(wheel)],
                       check=True, env=env, cwd=work)

        def run(*args, code):
            p = subprocess.run([str(command), *map(str, args)], capture_output=True,
                               env=env, cwd=work, timeout=30)
            if p.returncode != code:
                raise RuntimeError((p.returncode, p.stdout, p.stderr))
            return json.loads(p.stdout)

        case = ROOT / "examples" / "synthetic_research.json"
        suite = run("suite", case, code=0)
        assert suite["expected_outcomes"] and len(suite["variants"]) == 6
        fixture = subprocess.run([str(command), "fixture", str(case)],
                                 env=env, cwd=work, capture_output=True, check=True, timeout=30)
        rows = fixture.stdout.splitlines()
        assert len(rows) == 5
        before, after, whole = [work / name for name in
                                 ("before.ndjson", "after.ndjson", "whole.ndjson")]
        before.write_bytes(rows[0])
        after.write_bytes(b"\n".join(rows))  # lost acknowledgment, repeated original ID
        whole.write_bytes(b"\n".join([rows[0], *rows]))
        recovered = run("grade", case, before, after, code=0)
        assert recovered == run("grade", case, whole, code=0)
        assert recovered["passed"] and recovered["exact_replays"] == 1
        assert recovered["tasks_accepted"] == 5
        first = json.loads(rows[0])
        before.write_text(json.dumps(dict(first, role="wrong-role")), encoding="utf-8")
        rejected = run("grade", case, before, after, code=1)
        assert rejected["issues"][:2] == [
            {"event_index": 1, "event_id": first["event_id"], "code": "WRONG_ROLE"},
            {"event_index": 2, "event_id": first["event_id"], "code": "ID_CONFLICT"},
        ]
        # Exercise the optional recovery API from the installed package, outside checkout.
        snippet = """from agent_benchkit.core import parse_case, reference_events
from agent_benchkit.snapshot import Scope, SnapshotGate
import json, sys
with open(sys.argv[1], encoding='utf-8') as source:
    case = parse_case(json.load(source))
event = reference_events(case)[0]
scope = Scope('fixture', 'tenant', 'remote', 'context')
gate = SnapshotGate(case, [], scope, event['task_id'], 'out', event['event_id'])
snapshot = {'id': 'remote', 'contextId': 'context',
            'status': {'state': 'TASK_STATE_COMPLETED'},
            'artifacts': [{'artifactId': 'out', 'parts': [{'data': event}]}]}
old, current = gate.start(), gate.start()
assert gate.receive(current, scope, snapshot).released
assert gate.receive(old, scope, snapshot).code == 'SUPERSEDED'
assert not gate.receive(current, scope, snapshot).released
"""
        subprocess.run([str(python), "-c", snippet, str(case)], check=True,
                       env=env, cwd=work, timeout=30)
        print("PASS: installed wheel suite/grade, ordered replay, snapshot gate and MIT metadata")


if __name__ == "__main__":
    main()
