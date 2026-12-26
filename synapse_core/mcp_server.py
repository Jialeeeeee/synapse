"""Stdio JSON-RPC 2.0 MCP server exposing Synapse Cortex & Swarm tools."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from threading import Thread
import time

from . import __version__
from .cortex import Cortex, VALID_KINDS
from .swarm import SwarmOrchestrator


TOOLS = [
    {
        "name": "cortex_commit",
        "description": "Commit a typed truth node (contract, finding, decision, artifact, checkpoint) into Synapse shared cortex. Use `supersedes` to replace outdated nodes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": list(VALID_KINDS)},
                "topic": {"type": "string"},
                "summary": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "supersedes": {"type": "array", "items": {"type": "string"}},
                "evidence": {"type": "string"},
                "verify_cmd": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "required": ["kind", "topic", "summary"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "cortex_challenge",
        "description": "Raise an adversarial challenge (`blocker` or `warning`) against a node/diff. Open blockers prevent mission convergence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_id": {"type": "string"},
                "severity": {"type": "string", "enum": ["blocker", "warning"]},
                "claim": {"type": "string"},
                "proof": {"type": "string"},
                "minimal_fix": {"type": "string"},
            },
            "required": ["target_id", "severity", "claim"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "cortex_resolve",
        "description": "Resolve a previously opened challenge with evidence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "challenge_id": {"type": "string"},
                "resolution": {"type": "string"},
                "evidence": {"type": "string"},
            },
            "required": ["challenge_id", "resolution"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "cortex_delta",
        "description": "Pull unread state delta for a consumer cursor without polling full markdown files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "consumer_id": {"type": "string"},
                "peek_only": {"type": "boolean"},
                "include_contracts": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "cortex_recall",
        "description": "Search Synapse memory graph via bilingual EN + CJK-bigram FTS5. Defaults to active truth only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "include_history": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "swarm_dispatch",
        "description": "Dispatch a cross-engine adversarial Swarm mission (AGY x Codex) in the background and optionally wait.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string"},
                "roles": {"type": "array", "items": {"type": "string"}},
                "playbook": {"type": "string", "enum": ["code-delivery", "full-stack", "research-creative"]},
                "all_engine": {"type": "string", "enum": ["agy", "codex"]},
                "bindings": {"type": "object"},
                "verify_cmd": {"type": "string"},
                "max_rounds": {"type": "integer", "minimum": 1, "maximum": 6},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 120},
                "quota_failover": {"type": "boolean"},
            },
            "required": ["goal"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "swarm_status",
        "description": "Read Synapse cortex snapshot or a specific mission's status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    },
]


class SynapseMCPServer:
    def __init__(self, caller: str, workdir: Path):
        self.caller = caller
        self.workdir = Path(workdir).resolve()
        self.cortex = Cortex(self.workdir)
        self.orchestrator = SwarmOrchestrator(self.cortex)
        self._active_results: dict[str, dict] = {}

    def _call_tool(self, name: str, args: dict):
        if name == "cortex_commit":
            payload = {}
            if args.get("files"):
                payload["files"] = args["files"]
            if args.get("evidence"):
                payload["evidence"] = args["evidence"]
            if args.get("verify_cmd"):
                payload["verify_cmd"] = args["verify_cmd"]
            return self.cortex.commit(
                args["kind"],
                args["topic"],
                args["summary"],
                author_engine=self.caller,
                author_role="mcp",
                session_id=args.get("session_id") or f"{self.caller}-mcp",
                payload=payload,
                supersedes=args.get("supersedes"),
            )

        if name == "cortex_challenge":
            return self.cortex.challenge(
                args["target_id"],
                args["severity"],
                args["claim"],
                proof=args.get("proof", ""),
                minimal_fix=args.get("minimal_fix", ""),
                author_engine=self.caller,
                author_role="mcp",
                session_id=f"{self.caller}-mcp",
            )

        if name == "cortex_resolve":
            return self.cortex.resolve(
                args["challenge_id"],
                args["resolution"],
                evidence=args.get("evidence", ""),
                author_engine=self.caller,
                author_role="mcp",
                session_id=f"{self.caller}-mcp",
            )

        if name == "cortex_delta":
            consumer = args.get("consumer_id") or f"{self.caller}:mcp"
            return self.cortex.pull_delta(
                consumer,
                engine=self.caller,
                role="mcp",
                include_contracts=bool(args.get("include_contracts", False)),
                advance_cursor=not bool(args.get("peek_only", False)),
            )

        if name == "cortex_recall":
            return self.cortex.recall(
                args["query"],
                limit=int(args.get("limit", 8)),
                include_history=bool(args.get("include_history", False)),
            )

        if name == "swarm_dispatch":
            roles = tuple(args["roles"]) if args.get("roles") else None
            playbook = args.get("playbook")
            bindings = args.get("bindings") if isinstance(args.get("bindings"), dict) else None
            all_engine = args.get("all_engine")
            max_rounds = int(args.get("max_rounds", 2))
            wait_seconds = max(0, min(int(args.get("wait_seconds", 0)), 120))
            holder: dict = {"done": False, "result": None, "error": None}

            def _runner():
                try:
                    res = self.orchestrator.run_mission(
                        args["goal"],
                        roles=roles,
                        playbook=playbook,
                        bindings=bindings,
                        all_engine=all_engine,
                        verify_cmd=args.get("verify_cmd"),
                        max_rounds=max_rounds,
                        quota_failover=bool(args.get("quota_failover", True)),
                    )
                    holder["result"] = res
                    self._active_results[res["mission_id"]] = res
                except Exception as exc:
                    holder["error"] = str(exc)
                finally:
                    holder["done"] = True

            t = Thread(target=_runner, daemon=True)
            t.start()
            deadline = time.monotonic() + wait_seconds
            while not holder["done"] and time.monotonic() < deadline:
                time.sleep(0.15)
            if holder["done"]:
                if holder["error"]:
                    raise RuntimeError(holder["error"])
                return holder["result"]
            return {"state": "running", "message": "Mission running in background; poll with swarm_status()."}

        if name == "swarm_status":
            mid = args.get("mission_id")
            if mid:
                mission = self.cortex.get_mission(mid)
                if mission is None:
                    raise ValueError(f"Unknown mission_id: {mid}")
                return {
                    "mission": mission,
                    "active_blockers": self.cortex.active_blockers(mid),
                }
            return self.cortex.snapshot()

        raise KeyError(f"Unknown tool: {name}")

    def handle_request(self, request: dict) -> dict | None:
        method = request.get("method")
        req_id = request.get("id")
        if req_id is None:
            # JSON-RPC notification (e.g. notifications/initialized) — no response allowed.
            return None
        params = request.get("params") or {}
        try:
            if method == "initialize":
                version = params.get("protocolVersion")
                supported = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
                result = {
                    "protocolVersion": version if version in supported else "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "synapse-cortex", "version": __version__},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                try:
                    out = self._call_tool(params["name"], params.get("arguments") or {})
                    result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}]}
                except (KeyError, TypeError, ValueError, RuntimeError) as exc:
                    result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}

    def serve_stdio(self) -> None:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
        for line in sys.stdin:
            raw = line.strip()
            if not raw:
                continue
            try:
                req = json.loads(raw)
                if not isinstance(req, dict):
                    continue
            except ValueError:
                print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}), flush=True)
                continue
            resp = self.handle_request(req)
            if resp is not None:
                print(json.dumps(resp, ensure_ascii=False), flush=True)
