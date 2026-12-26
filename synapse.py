#!/usr/bin/env python3
"""Synapse CLI: Event-sourced delta-push cortex & cross-engine adversarial Swarm (AGY x Codex)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from synapse_core.cortex import Cortex, VALID_KINDS
from synapse_core.engines import discover_executable
from synapse_core.hooks import handle_agy_hook, handle_codex_hook
from synapse_core.installer import init_workspace
from synapse_core.mcp_server import SynapseMCPServer
from synapse_core.radar import serve_radar
from synapse_core.roster import PLAYBOOKS, VERIFICATION_PROFILE_NAMES, load_roster
from synapse_core.control import SynapseControlService


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Synapse: AGY x Codex shared cortex & adversarial swarm")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Attach Synapse hooks & MCP to a workspace")
    p_init.add_argument("workdir", nargs="?", default=".")
    p_init.add_argument("--exclude-only", action="store_true", help="Write .synapse/ to .git/info/exclude instead of .gitignore")

    p_commit = sub.add_parser("commit", help="Commit a typed state node")
    p_commit.add_argument("--workdir", default=".")
    p_commit.add_argument("--kind", required=True, choices=VALID_KINDS)
    p_commit.add_argument("--topic", required=True)
    p_commit.add_argument("--summary", required=True)
    p_commit.add_argument("--engine", default="cli")
    p_commit.add_argument("--role", default="user")
    p_commit.add_argument("--session", default="cli")
    p_commit.add_argument("--file", dest="files", action="append", default=[])
    p_commit.add_argument("--supersedes", action="append", default=[])
    p_commit.add_argument("--verify-cmd", default=None)

    p_ch = sub.add_parser("challenge", help="Raise an adversarial challenge")
    p_ch.add_argument("--workdir", default=".")
    p_ch.add_argument("--target", required=True)
    p_ch.add_argument("--severity", required=True, choices=("blocker", "warning"))
    p_ch.add_argument("--claim", required=True)
    p_ch.add_argument("--proof", default="")
    p_ch.add_argument("--fix", default="")
    p_ch.add_argument("--engine", default="cli")
    p_ch.add_argument("--role", default="critic")

    p_res = sub.add_parser("resolve", help="Resolve an open challenge")
    p_res.add_argument("--workdir", default=".")
    p_res.add_argument("--id", required=True)
    p_res.add_argument("--resolution", required=True)
    p_res.add_argument("--evidence", default="")
    p_res.add_argument("--engine", default="cli")
    p_res.add_argument("--role", default="critic")

    p_delta = sub.add_parser("delta", help="Pull unread delta for a consumer cursor")
    p_delta.add_argument("--workdir", default=".")
    p_delta.add_argument("--consumer", required=True)
    p_delta.add_argument("--engine", default="cli")
    p_delta.add_argument("--role", default="interactive")
    p_delta.add_argument("--include-contracts", action="store_true")
    p_delta.add_argument("--peek", action="store_true")

    p_recall = sub.add_parser("recall", help="Bilingual EN + CJK FTS5 search")
    p_recall.add_argument("query")
    p_recall.add_argument("--workdir", default=".")
    p_recall.add_argument("--history", action="store_true")
    p_recall.add_argument("--limit", type=int, default=8)

    p_status = sub.add_parser("status", help="Inspect cortex snapshot and discovered CLI binaries")
    p_status.add_argument("--workdir", default=".")

    p_hook = sub.add_parser("hook", help="Lifecycle hook entrypoint (reads JSON on stdin)")
    p_hook.add_argument("engine", choices=("agy", "codex"))

    p_mcp = sub.add_parser("mcp", help="Run stdio MCP server")
    p_mcp.add_argument("--caller", required=True, choices=("agy", "codex"))
    p_mcp.add_argument("--workdir", default=".")

    p_run = sub.add_parser("run", help="Run a decoupled multi-role Swarm mission")
    p_run.add_argument("goal")
    p_run.add_argument("--workdir", default=".")
    p_run.add_argument("--roles", default=None, help="Comma-separated roles (overrides --playbook)")
    p_run.add_argument("--playbook", default=None, choices=tuple(PLAYBOOKS.keys()))
    p_run.add_argument("--all-engine", default=None, choices=("agy", "codex"), help="Run all LLM roles on a single engine")
    p_run.add_argument("--bind", action="append", default=[], help="Role binding: role=engine[:model[:effort]]")
    p_run.add_argument("--verify-cmd", default=None)
    p_run.add_argument("--strategy", choices=("single", "partitioned", "arena"), default="single")
    p_run.add_argument("--verification-profile", choices=VERIFICATION_PROFILE_NAMES)
    p_run.add_argument("--verification-target", action="append", dest="verification_targets")
    p_run.add_argument("--no-pivot", action="store_true")
    p_run.add_argument("--max-rounds", type=int, default=4)
    p_run.add_argument("--timeout", type=int, default=240)
    p_run.add_argument("--no-worktrees", action="store_true")
    p_run.add_argument("--no-failover", action="store_true", help="Disable automatic quota-exhaustion failover between Codex and AGY")

    p_bind = sub.add_parser("bind", help="View or update workspace role-to-model roster (.synapse/roster.json)")
    p_bind.add_argument("--workdir", default=".")
    p_bind.add_argument("--playbook", default=None, choices=tuple(PLAYBOOKS.keys()))
    p_bind.add_argument("--all-engine", default=None, choices=("agy", "codex", "auto"))
    p_bind.add_argument("--set", dest="sets", action="append", default=[], help="role=engine[:model[:effort]] or role=auto")
    p_bind.add_argument("--clear-bindings", action="store_true")

    p_radar = sub.add_parser("ui", aliases=["radar"], help="Start Synapse Mission Control SSE dashboard")
    p_radar.add_argument("--open", action="store_true")
    p_radar.add_argument("--workdir", default=".")
    p_radar.add_argument("--port", type=int, default=18890)

    args = parser.parse_args(argv)

    if args.cmd == "init":
        res = init_workspace(args.workdir, Path(__file__).resolve(), exclude_only=args.exclude_only)
        _print_json(res)
        return 0

    if args.cmd == "hook":
        raw = sys.stdin.read()
        out = handle_agy_hook(raw) if args.engine == "agy" else handle_codex_hook(raw)
        if out:
            sys.stdout.write(out)
            sys.stdout.flush()
        return 0

    if args.cmd == "mcp":
        server = SynapseMCPServer(args.caller, Path(args.workdir).resolve())
        server.serve_stdio()
        return 0

    if args.cmd in ("ui", "radar"):
        serve_radar(args.workdir, port=args.port, open_browser=args.open)
        return 0

    service = SynapseControlService(args.workdir) if args.cmd in ("run", "bind", "status") else None
    cortex = service.cortex if service else Cortex(args.workdir)

    if args.cmd == "commit":
        payload = {}
        if args.files:
            payload["files"] = args.files
        if args.verify_cmd:
            payload["verify_cmd"] = args.verify_cmd
        _print_json(
            cortex.commit(
                args.kind,
                args.topic,
                args.summary,
                author_engine=args.engine,
                author_role=args.role,
                session_id=args.session,
                payload=payload,
                supersedes=args.supersedes,
            )
        )
        return 0

    if args.cmd == "challenge":
        _print_json(
            cortex.challenge(
                args.target,
                args.severity,
                args.claim,
                proof=args.proof,
                minimal_fix=args.fix,
                author_engine=args.engine,
                author_role=args.role,
            )
        )
        return 0

    if args.cmd == "resolve":
        _print_json(
            cortex.resolve(
                args.id,
                args.resolution,
                evidence=args.evidence,
                author_engine=args.engine,
                author_role=args.role,
            )
        )
        return 0

    if args.cmd == "delta":
        _print_json(
            cortex.pull_delta(
                args.consumer,
                engine=args.engine,
                role=args.role,
                include_contracts=args.include_contracts,
                advance_cursor=not args.peek,
            )
        )
        return 0

    if args.cmd == "recall":
        _print_json(
            cortex.recall(args.query, limit=args.limit, include_history=args.history)
        )
        return 0

    if args.cmd == "status":
        cortex.render_live_state_md(force=True)
        snap = service.get_state()
        snap["executables"] = {
            name: {"found": bool(path), "path": path}
            for name in ("agy", "codex", "git")
            for path in (discover_executable(name),)
        }
        _print_json(snap)
        return 0

    if args.cmd == "bind":
        payload = {}
        if args.playbook:
            payload["active_playbook"] = args.playbook
        if args.all_engine is not None:
            payload["all_engine"] = None if args.all_engine == "auto" else args.all_engine
        if args.clear_bindings:
            payload["bindings"] = {}
        elif args.sets:
            current_b = dict(load_roster(cortex.workdir).get("bindings") or {})
            for item in args.sets:
                if "=" not in item:
                    parser.error(f"Invalid --set {item!r}; expected role=slot")
                rk, rv = item.split("=", 1)
                current_b[rk.strip()] = rv.strip()
            payload["bindings"] = current_b
        if payload:
            service.update_bindings(payload)
        _print_json(service.get_roster())
        return 0

    if args.cmd == "run":
        roles = tuple(r.strip() for r in args.roles.split(",") if r.strip()) if args.roles else None
        bindings = {}
        for item in args.bind:
            if "=" not in item:
                parser.error(f"Invalid --bind {item!r}; expected role=slot")
            rk, rv = item.split("=", 1)
            bindings[rk.strip()] = rv.strip()
        res = service.run_mission(
            args.goal, on_progress=lambda m: print(m, file=sys.stderr, flush=True),
            strategy=args.strategy,
            verification_profile=args.verification_profile,
            verification_targets=args.verification_targets,
            cognitive_pivot=not args.no_pivot,
            roles=roles,
            playbook=args.playbook,
            bindings=bindings or None,
            all_engine=args.all_engine,
            verify_cmd=args.verify_cmd,
            max_rounds=args.max_rounds,
            use_worktrees=not args.no_worktrees,
            turn_timeout=args.timeout,
            quota_failover=not args.no_failover,
        )
        _print_json(res)
        return 0 if res["converged"] else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
