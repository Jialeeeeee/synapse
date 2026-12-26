#!/usr/bin/env python3
"""Helper to run Codex gpt-6.3-astra build turns against the Synapse repo."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from synapse_core.engines import run_codex_turn


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", required=True)
    parser.add_argument("--prompt-file", type=Path, required=True)
    parser.add_argument("--session-id", default=None)
    parser.add_argument("--model", default="gpt-6.3-astra")
    parser.add_argument("--effort", default="high")
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()

    prompt = args.prompt_file.read_text(encoding="utf-8")
    out_file = ROOT / "examples" / f"codex_build_{args.tag}.json"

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
        "tag": args.tag,
        "model": args.model,
        "effort": args.effort,
        "session_id": res.session_id,
        "exit_code": res.exit_code,
        "duration_sec": res.duration_sec,
        "error": res.error,
        "quota_exhausted": res.quota_exhausted,
        "reply": res.reply,
    }
    out_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n=== BUILD {args.tag} DONE: rc={res.exit_code} sid={res.session_id} dur={res.duration_sec}s ===", flush=True)
    if res.error:
        print(f"ERROR: {res.error}", flush=True)
    return 0 if res.exit_code == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
