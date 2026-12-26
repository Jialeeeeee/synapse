#!/usr/bin/env python3
"""Live AGY <-> Codex (gpt-6.3-astra) CLI co-design runner for Synapse v0.3."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from synapse_core.engines import run_codex_turn


ROUND1_PROMPT = """You are reviewing the Synapse v0.2 repository as a peer co-architect (`gpt-6.3-astra`).
STRICT RULE: Read-only review. Do NOT modify, create, or delete any files in the workspace.

Inspect `synapse.py`, `synapse_core/cortex.py`, `synapse_core/hooks.py`, `synapse_core/engines.py`, `synapse_core/swarm.py`, `synapse_core/roster.py`, `synapse_core/mcp_server.py`, `synapse_core/installer.py`, `synapse_core/radar.py`, and `tests/test_synapse.py`.

## Real-World Constraints
1. Runtime targets **ONLY `agy` CLI + `codex` CLI** (zero Claude runtime dependency; China-developer friendly). However, a collaborator will use Claude on GitHub to help implement v0.3 from our written spec.
2. User holds **dual $100 (5x) subscriptions** (AGY + Codex). Primary optimization goals are **quality ceiling & wall-clock speed**, NOT token penny-pinching (context compression exists strictly to prevent Context Rot / attention dilution).
3. Cross-platform requirement: Owner runs on **Windows**, collaborator likely runs on **macOS/Linux**. Tests using `MockEngine` must pass anywhere without OS-specific CLI dependencies.

## Proposed v0.3 Pillars (Challenge & Refine Everything!)
- **Pillar A (Memory)**: Two-tier lossless nodes (SQLite compact summary + `.synapse/artifacts/<NodeID>.md` full file on disk to avoid telephone-game distortion) + epistemic trust tiers (`human_pinned` > `verified` > `hypothesis`) + mission-end archiving (`scope: mission | repo`).
- **Pillar B (Convergence & Anti-Spin)**: Beads-inspired `obligation` nodes (`discovered_from` edges blocking premature completion) + **Cognitive Pivot** (auto-switching a stuck role `AGY <-> Codex` when repeated failure/diff fingerprint shows zero progress across 2 rounds, even before quota exhaustion).
- **Pillar C (Adversarial Quality & Speed)**: **Clean-Room Parallel Blind Review** (`creative_reviewer` + `red_team` running concurrently at the same `seq` watermark, stripping builder self-justification prose) + **Dual-Pool Arena Mode** (running AGY and Codex in 2 parallel Git worktrees on hard tasks and selecting/merging the winner).
- **Pillar D (Headless Engine API for Future Standalone GUI Package)**: Clean REST+SSE Control Plane (`POST /api/cancel` killing Windows/POSIX process trees, `POST /api/override`, `POST /api/steer`, `GET /api/diff`, `GET /api/artifacts/<id>`) decoupled from frontend HTML so a future `pywebview`/Tauri/React desktop GUI package can mount cleanly.

## What I Need Back (Direct, Concise, Grounded in Actual Line Numbers/Code)
1. **Hard flaws & bugs in current v0.2 code** you actually spotted (concurrency, SQLite WAL, Windows/POSIX process killing, `WorktreePool`, hooks, `radar.py`, `installer.py`, `swarm.py`).
2. **Anti-bloat pushback**: Which parts of Pillars A–D are over-designed or redundant, and how would you collapse them into a leaner, tighter unified mechanism?
3. **Concrete v0.3 schema, execution invariants & API contract** so an external developer/AI implementing from our spec doesn't have to guess anything.
"""


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--round", type=int, required=True, choices=(1, 2))
    parser.add_argument("--session-id", type=str, default=None)
    parser.add_argument("--prompt-file", type=Path, default=None)
    parser.add_argument("--model", type=str, default="gpt-6.3-astra")
    parser.add_argument("--effort", type=str, default="high")
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()

    if args.round == 1:
        prompt = ROUND1_PROMPT
    else:
        if not args.session_id or not args.prompt_file:
            parser.error("--round 2 requires --session-id and --prompt-file")
        prompt = args.prompt_file.read_text(encoding="utf-8")

    out_file = ROOT / "examples" / f"codesign_output_r{args.round}.json"

    def _on_ev(ev: dict):
        kind = ev.get("kind", "")
        txt = str(ev.get("text", "")).replace("\n", " ")[:180]
        if kind in ("session", "tool", "file_change"):
            print(f"[{kind}] {txt}", flush=True)

    res = run_codex_turn(
        prompt,
        ROOT,
        session_id=args.session_id,
        model=args.model,
        effort=args.effort,
        timeout=args.timeout,
        on_event=_on_ev,
    )
    payload = {
        "round": args.round,
        "model": args.model,
        "effort": args.effort,
        "session_id": res.session_id,
        "exit_code": res.exit_code,
        "duration_sec": res.duration_sec,
        "prompt_chars": res.prompt_chars,
        "reply_chars": res.reply_chars,
        "error": res.error,
        "quota_exhausted": res.quota_exhausted,
        "reply": res.reply,
    }
    out_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n=== ROUND {args.round} SAVED TO {out_file} ===", flush=True)
    print(f"exit_code={res.exit_code} session_id={res.session_id} duration={res.duration_sec}s quota_exhausted={res.quota_exhausted}", flush=True)
    if res.error:
        print(f"ERROR: {res.error}", flush=True)
    return 0 if res.exit_code == 0 and res.reply.strip() else 1


if __name__ == "__main__":
    raise SystemExit(main())
