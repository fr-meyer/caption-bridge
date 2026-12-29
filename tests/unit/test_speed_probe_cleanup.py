"""Replay the browser worker checks against an in-memory metadata-only worker."""

import ast
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PITCH = ROOT / "speed-evaluation" / "pitch"


def test_browser_probe_releases_all_reservations_on_success_cancellation_and_failure():
    probe = ast.parse((PITCH / "check_browser_worker.py").read_text(encoding="utf-8"))
    calls = [
        node for node in ast.walk(probe)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "evaluate"
    ]
    scripts = [ast.literal_eval(call.args[0]) for call in sorted(calls, key=lambda n: n.lineno)]
    assert len(scripts) == 3
    subprocess.run(
        ["node", "--max-old-space-size=128", str(ROOT / "tests/fixtures/speed_probe_cleanup.cjs")],
        input=json.dumps([(PITCH / "transform-client.js").read_text(encoding="utf-8"), scripts]),
        text=True,
        timeout=10,
        check=True,
    )
