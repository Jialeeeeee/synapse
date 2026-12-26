#!/usr/bin/env python3
"""End-to-end live proof running REAL agy.exe x codex.exe through Synapse Swarm + Hooks + Radar."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Thread
import time
import urllib.request

SYNAPSE_ROOT = Path(__file__).resolve().parent.parent
if str(SYNAPSE_ROOT) not in sys.path:
    sys.path.insert(0, str(SYNAPSE_ROOT))

from synapse_core.cortex import Cortex
from synapse_core.engines import build_runtime_env, discover_executable
from synapse_core.installer import init_workspace
from synapse_core.radar import make_radar_server
from synapse_core.swarm import SwarmOrchestrator


def prepare_sandbox_repo(repo_dir: Path) -> None:
    if repo_dir.exists():
        shutil.rmtree(repo_dir, ignore_errors=True)
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_exe = discover_executable("git")
    if not git_exe:
        raise RuntimeError("git executable not found")
    env = build_runtime_env()
    subprocess.run([git_exe, "init"], cwd=repo_dir, check=True, env=env, stdout=subprocess.DEVNULL)
    subprocess.run([git_exe, "config", "user.name", "Synapse Live"], cwd=repo_dir, check=True, env=env)
    subprocess.run([git_exe, "config", "user.email", "live@synapse.local"], cwd=repo_dir, check=True, env=env)
    (repo_dir / "README.md").write_text("# Synapse Live Sandbox\n", encoding="utf-8")
    subprocess.run([git_exe, "add", "README.md"], cwd=repo_dir, check=True, env=env)
    subprocess.run([git_exe, "commit", "-m", "initial commit"], cwd=repo_dir, check=True, env=env, stdout=subprocess.DEVNULL)


def verify_hook_sync(repo_dir: Path, synapse_script: Path) -> dict:
    """Pipe a fresh AGY PreInvocation event into `synapse.py hook agy` and verify delta push."""
    env = dict(os.environ)
    env.pop("SYNAPSE_ENVELOPE_INJECTED", None)
    payload = json.dumps({
        "hookEventName": "PreInvocation",
        "conversationId": "interactive-user-session",
        "workspacePaths": [str(repo_dir)],
        "invocationNum": 0,
    })
    proc = subprocess.run(
        [sys.executable, "-B", str(synapse_script), "hook", "agy"],
        input=payload,
        text=True,
        encoding="utf-8",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"hook agy failed ({proc.returncode}): {proc.stderr}")
    parsed = json.loads(proc.stdout)
    assert "injectSteps" in parsed, f"Expected injectSteps in hook output, got: {parsed}"
    injected = parsed["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "<synapse_cortex" in injected and "</synapse_cortex>" in injected
    return {
        "hook_exit_code": proc.returncode,
        "has_inject_steps": True,
        "injected_chars": len(injected),
        "contains_retry_budget": "retry_budget" in injected.lower() or "retrybudget" in injected.lower(),
        "preview": injected[:500],
    }


def verify_radar(repo_dir: Path) -> dict:
    server = make_radar_server(repo_dir, host="127.0.0.1", port=0)
    port = server.server_address[1]
    t = Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as resp:
            status = resp.status
            data = json.loads(resp.read().decode("utf-8"))
        assert status == 200
        assert data["head_seq"] > 0
        return {
            "http_status": status,
            "head_seq": data["head_seq"],
            "active_nodes": data["status_counts"].get("active", 0),
            "missions_count": len(data["missions"]),
        }
    finally:
        server.shutdown()
        server.server_close()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    repo_dir = SYNAPSE_ROOT / "examples" / "live_sandbox_repo"
    synapse_script = SYNAPSE_ROOT / "synapse.py"
    report_path = SYNAPSE_ROOT / "examples" / "live_proof_report.json"

    print("=== [1/4] Preparing sandbox repo & initializing Synapse ===", flush=True)
    prepare_sandbox_repo(repo_dir)
    init_info = init_workspace(repo_dir, synapse_script)
    print(f"Initialized at {repo_dir}", flush=True)

    goal = (
        "Create `retry_budget.py` implementing a thread-safe `RetryBudget("
        "window_sec: float = 10.0, max_retry_ratio: float = 0.2, min_retries_per_sec: float = 1.0, "
        "clock=time.monotonic)` with methods `record_request()`, `try_acquire_retry() -> bool`, "
        "and `stats() -> dict`, handling edge cases (`window_sec <= 0` raises `ValueError`, "
        "sliding-window expiry pruning, `min_retries_per_sec` allowance even at low traffic, "
        "and ratio cap under high traffic), plus comprehensive `unittest` tests in `test_retry_budget.py`."
    )

    print("=== [2/4] Running REAL AGY x Codex Swarm Mission ===", flush=True)
    t0 = time.monotonic()
    cortex = Cortex(repo_dir)
    orch = SwarmOrchestrator(cortex, on_progress=lambda m: print(m, flush=True))
    mission = orch.run_mission(
        goal,
        roles=("architect", "backend", "tester", "critic"),
        verify_cmd=f'"{sys.executable}" -m unittest test_retry_budget.py -v',
        max_rounds=2,
        turn_timeout=240,
    )
    elapsed = round(time.monotonic() - t0, 2)

    print("=== [3/4] Verifying zero-poll AGY PreInvocation hook brain sync ===", flush=True)
    hook_check = verify_hook_sync(repo_dir, synapse_script)

    print("=== [4/4] Verifying Radar SSE backend /api/state ===", flush=True)
    radar_check = verify_radar(repo_dir)

    report = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "elapsed_sec": elapsed,
        "executables": {
            "agy": discover_executable("agy"),
            "codex": discover_executable("codex"),
            "git": discover_executable("git"),
        },
        "init": init_info,
        "mission": mission,
        "hook_sync_verification": hook_check,
        "radar_verification": radar_check,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n=== LIVE PROOF COMPLETE ===", flush=True)
    print(json.dumps({
        "state": mission["state"],
        "converged": mission["converged"],
        "rounds_used": mission["rounds_used"],
        "test_passed": mission["test_passed"],
        "critic_engine": mission["critic_engine"],
        "failovers": mission.get("failovers", []),
        "exhausted_engines": mission.get("exhausted_engines", []),
        "sessions": mission["sessions"],
        "metrics": mission["metrics"],
        "hook_sync_ok": hook_check["has_inject_steps"],
        "radar_status": radar_check["http_status"],
        "report_path": str(report_path),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0 if mission["converged"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
