"""Comprehensive unit & integration test suite for Synapse."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from synapse_core.cortex import Cortex
from synapse_core.engines import EngineResult, MockEngine, discover_executable
from synapse_core.hooks import handle_agy_hook, handle_codex_hook
from synapse_core.mcp_server import SynapseMCPServer
from synapse_core.swarm import SwarmOrchestrator


class TestSynapse(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="synapse_test_"))
        self.cortex = Cortex(self.tmp)
        os.environ.pop("SYNAPSE_ENVELOPE_INJECTED", None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _init_git(self, repo: Path) -> None:
        git = discover_executable("git")
        if not git:
            self.skipTest("git executable not available")
        subprocess.run([git, "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run([git, "config", "user.name", "Synapse Test"], cwd=repo, check=True)
        subprocess.run([git, "config", "user.email", "test@synapse.local"], cwd=repo, check=True)
        (repo / "README.md").write_text("# test\n", encoding="utf-8")
        subprocess.run([git, "add", "README.md"], cwd=repo, check=True)
        subprocess.run([git, "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_cursor_delta_and_zero_token_idle(self):
        n1 = self.cortex.commit("finding", "api", "Found retry handler", author_engine="agy", session_id="s1")
        n2 = self.cortex.commit("contract", "spec", "Keep API minimal", author_engine="agy", session_id="s1")

        d1 = self.cortex.pull_delta("codex:c1", engine="codex")
        self.assertTrue(d1["has_delta"])
        self.assertEqual(d1["events_count"], 2)
        self.assertIn(n1["id"], d1["injected_text"])
        self.assertIn(n2["id"], d1["injected_text"])
        self.assertGreater(d1["est_tokens"], 0)

        # Idle check: 0 tokens injected when nothing new arrived.
        d2 = self.cortex.pull_delta("codex:c1", engine="codex")
        self.assertFalse(d2["has_delta"])
        self.assertEqual(d2["injected_text"], "")
        self.assertEqual(d2["est_tokens"], 0)

        # Peer adds one more node -> consumer receives ONLY node 3.
        n3 = self.cortex.commit("artifact", "impl", "Implemented retry budget", author_engine="codex", session_id="s2")
        d3 = self.cortex.pull_delta("codex:c1", engine="codex")
        self.assertTrue(d3["has_delta"])
        self.assertEqual(d3["events_count"], 1)
        self.assertIn(n3["id"], d3["injected_text"])
        self.assertNotIn(n1["id"], d3["injected_text"])

    def test_self_session_exclusion(self):
        self.cortex.commit("artifact", "feat", "Built module", author_engine="codex", session_id="session-A")

        da = self.cortex.pull_delta("codex:session-A", engine="codex", exclude_own_session="session-A")
        self.assertFalse(da["has_delta"])
        self.assertEqual(da["to_seq"], 1)  # cursor still advanced past own event

        db = self.cortex.pull_delta("agy:session-B", engine="agy", exclude_own_session="session-B")
        self.assertTrue(db["has_delta"])
        self.assertEqual(db["events_count"], 1)
        self.assertIn("Built module", db["injected_text"])

    def test_supersedes_compaction_and_history_recall(self):
        c1 = self.cortex.commit("contract", "budget", "Initial window 5s", author_engine="agy", session_id="s1")
        c2 = self.cortex.commit(
            "contract", "budget", "Updated window 10s",
            author_engine="agy", session_id="s1", supersedes=[c1["id"]]
        )

        snap = self.cortex.snapshot()
        active_ids = [n["id"] for n in snap["contracts"]]
        self.assertIn(c2["id"], active_ids)
        self.assertNotIn(c1["id"], active_ids)

        rec_active = self.cortex.recall("window")
        self.assertEqual([r["id"] for r in rec_active["results"]], [c2["id"]])

        rec_hist = self.cortex.recall("window", include_history=True)
        hist_map = {r["id"]: r for r in rec_hist["results"]}
        self.assertIn(c1["id"], hist_map)
        self.assertIn(c2["id"], hist_map)
        self.assertEqual(hist_map[c1["id"]]["status"], "superseded")
        self.assertEqual(hist_map[c1["id"]]["superseded_by"], c2["id"])

    def test_bilingual_cjk_fts5_recall(self):
        node = self.cortex.commit(
            "decision",
            "RetryBudget",
            "采用滑动窗口重试预算机制防止重试风暴",
            author_engine="agy",
            session_id="s1",
        )
        zh_hits = self.cortex.recall("滑动窗口重试预算风暴")
        self.assertTrue(any(r["id"] == node["id"] for r in zh_hits["results"]))

        en_hits = self.cortex.recall("RetryBudget")
        self.assertTrue(any(r["id"] == node["id"] for r in en_hits["results"]))

    def test_agy_hook_strict_protojson_and_debounce(self):
        self.cortex.commit("artifact", "mod", "Codex finished retry_budget.py", author_engine="codex", session_id="codex-1")

        # invocationNum == 0 injects strict protojson
        in0 = json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "agy-conv-1",
            "workspacePaths": [str(self.tmp)],
            "invocationNum": 0,
        })
        out0 = json.loads(handle_agy_hook(in0))
        self.assertEqual(set(out0.keys()), {"injectSteps", "terminationBehavior"})
        self.assertEqual(out0["terminationBehavior"], "")
        msg = out0["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Codex finished retry_budget.py", msg)

        # invocationNum == 1 must debounce to "{}"
        self.cortex.commit("finding", "extra", "New finding mid-turn", author_engine="codex", session_id="codex-2")
        in1 = json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "agy-conv-1",
            "workspacePaths": [str(self.tmp)],
            "invocationNum": 1,
        })
        self.assertEqual(json.loads(handle_agy_hook(in1)), {})

        # Consume the extra finding on next turn (invocationNum == 0)
        out2 = json.loads(handle_agy_hook(in0))
        self.assertIn("New finding mid-turn", out2["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Idle turn returns "{}"
        self.assertEqual(json.loads(handle_agy_hook(in0)), {})

        # Stop hook returns {"decision": "allow"} and records checkpoint
        stop_in = json.dumps({
            "hookEventName": "Stop",
            "conversationId": "agy-conv-stop",
            "workspacePaths": [str(self.tmp)],
        })
        self.assertEqual(json.loads(handle_agy_hook(stop_in)), {"decision": "allow"})

    def test_codex_stop_to_agy_preinvocation_zero_poll_sync(self):
        self._init_git(self.tmp)
        (self.tmp / "service.py").write_text("VALUE = 42\n", encoding="utf-8")

        codex_stop = json.dumps({
            "hook_event_name": "Stop",
            "session_id": "codex-thread-99",
            "cwd": str(self.tmp),
            "last_assistant_message": "Implemented service.py with VALUE=42; tests pending.",
        })
        self.assertEqual(handle_codex_hook(codex_stop), "")

        # Immediately trigger fresh AGY PreInvocation -> zero manual sync!
        agy_pre = json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "agy-live-1",
            "workspacePaths": [str(self.tmp)],
            "invocationNum": 0,
        })
        out = json.loads(handle_agy_hook(agy_pre))
        self.assertIn("injectSteps", out)
        text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Implemented service.py", text)
        self.assertIn("service.py", text)

        # Duplicate Stop with identical message & files must deduplicate.
        handle_codex_hook(codex_stop)
        snap = self.cortex.snapshot()
        cp_nodes = [n for n in snap["recent_nodes"] if n["kind"] == "checkpoint"]
        self.assertEqual(len(cp_nodes), 1)

    def test_mcp_jsonrpc_protocol(self):
        srv = SynapseMCPServer("agy", self.tmp)
        init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "synapse-cortex")

        # Notification must return None
        self.assertIsNone(srv.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        tools_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
        self.assertIn("cortex_commit", tool_names)
        self.assertIn("cortex_challenge", tool_names)
        self.assertIn("swarm_dispatch", tool_names)

        c_resp = srv.handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "cortex_commit", "arguments": {"kind": "contract", "topic": "auth", "summary": "Use token header"}},
        })
        committed = json.loads(c_resp["result"]["content"][0]["text"])
        self.assertTrue(committed["id"].startswith("C-"))

        ch_resp = srv.handle_request({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "cortex_challenge", "arguments": {"target_id": committed["id"], "severity": "blocker", "claim": "Missing expiry check"}},
        })
        challenge = json.loads(ch_resp["result"]["content"][0]["text"])
        self.assertEqual(len(self.cortex.active_blockers()), 1)

        srv.handle_request({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "cortex_resolve", "arguments": {"challenge_id": challenge["id"], "resolution": "Added exp check"}},
        })
        self.assertEqual(len(self.cortex.active_blockers()), 0)

        rec_resp = srv.handle_request({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "cortex_recall", "arguments": {"query": "token header"}},
        })
        rec = json.loads(rec_resp["result"]["content"][0]["text"])
        self.assertTrue(any(r["id"] == committed["id"] for r in rec["results"]))

    def test_adversarial_swarm_multi_round_convergence(self):
        self._init_git(self.tmp)
        state = {"challenge_id": None}

        def handler(call: dict) -> EngineResult:
            role = call["role"]
            rnd = call["round_num"]
            if role == "architect":
                return EngineResult(
                    engine="agy", session_id="agy-arch-1", exit_code=0, duration_sec=0.1,
                    prompt_chars=len(call["prompt"]), reply_chars=120,
                    reply='```synapse-json\n{"summary":"Define add(a,b)","verify_cmd":"python -m unittest test_calc.py","commits":[{"kind":"contract","topic":"calc-api","summary":"calc.add(a,b) returns a+b"}]}\n```',
                )
            if role == "backend":
                if rnd == 1:
                    self.assertIsNone(call["session_id"])
                    (Path(call["workdir"]) / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
                    (Path(call["workdir"]) / "test_calc.py").write_text(
                        "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2,3), 5)\n",
                        encoding="utf-8",
                    )
                    return EngineResult(
                        engine="codex", session_id="codex-b-1", exit_code=0, duration_sec=0.1,
                        prompt_chars=len(call["prompt"]), reply_chars=90,
                        reply='```synapse-json\n{"summary":"Created calc.py","commits":[{"kind":"artifact","topic":"calc-impl","summary":"Added calc.add","files":["calc.py","test_calc.py"]}]}\n```',
                    )
                # Round 2 must resume warm session and receive delta blocker!
                self.assertEqual(call["session_id"], "codex-b-1")
                self.assertIn("a - b", call["prompt"])
                (Path(call["workdir"]) / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                return EngineResult(
                    engine="codex", session_id="codex-b-1", exit_code=0, duration_sec=0.1,
                    prompt_chars=len(call["prompt"]), reply_chars=90,
                    reply='```synapse-json\n{"summary":"Fixed calc.add","commits":[{"kind":"artifact","topic":"calc-fix","summary":"Changed minus to plus","files":["calc.py"]}]}\n```',
                )
            if role == "tester":
                code = (Path(call["workdir"]) / "calc.py").read_text(encoding="utf-8")
                ok = "a + b" in code
                return EngineResult(
                    engine="shell", session_id=None, exit_code=0 if ok else 1, duration_sec=0.05,
                    prompt_chars=len(call["command"] or ""), reply_chars=20,
                    reply="OK" if ok else "AssertionError: -1 != 5",
                )
            if role == "critic":
                self.assertEqual(call["engine"], "agy")  # auto cross-engine against codex!
                if rnd == 1:
                    return EngineResult(
                        engine="agy", session_id="agy-c-1", exit_code=0, duration_sec=0.1,
                        prompt_chars=len(call["prompt"]), reply_chars=120,
                        reply='```synapse-json\n{"summary":"Subtraction bug","challenges":[{"target_id":"calc.py","severity":"blocker","claim":"add() uses a - b instead of a + b","minimal_fix":"Change return a - b to return a + b"}]}\n```',
                    )
                # Resolve the blocker created in round 1
                blockers = self.cortex.active_blockers()
                cid = blockers[0]["id"] if blockers else ""
                state["challenge_id"] = cid
                return EngineResult(
                    engine="agy", session_id="agy-c-1", exit_code=0, duration_sec=0.1,
                    prompt_chars=len(call["prompt"]), reply_chars=100,
                    reply=f'```synapse-json\n{{"summary":"All green","resolutions":[{{"challenge_id":"{cid}","resolution":"Verified a + b and test pass"}}],"challenges":[]}}\n```',
                )
            raise AssertionError(f"Unexpected role {role}")

        orch = SwarmOrchestrator(self.cortex, engine_runner=MockEngine(handler))
        res = orch.run_mission(
            "Implement calc.add(a, b)",
            roles=("architect", "backend", "tester", "critic"),
            max_rounds=3,
        )
        self.assertTrue(res["converged"])
        self.assertEqual(res["rounds_used"], 2)
        self.assertEqual(res["critic_engine"], "agy")
        self.assertTrue(res["test_passed"])
        self.assertEqual(len(res["active_blockers"]), 0)
        self.assertIsNotNone(state["challenge_id"])

    def test_codex_quota_burnout_seamless_agy_failover(self):
        self._init_git(self.tmp)

        def handler(call: dict) -> EngineResult:
            role = call["role"]
            eng = call["engine"]
            if role == "architect":
                self.assertEqual(eng, "agy")
                return EngineResult(
                    engine="agy", session_id="agy-arch-fo", exit_code=0, duration_sec=0.1,
                    prompt_chars=len(call["prompt"]), reply_chars=120,
                    reply='```synapse-json\n{"summary":"Contract for mul","verify_cmd":"python -m unittest test_mul.py","commits":[{"kind":"contract","topic":"mul-api","summary":"mul.mul(a,b) returns a*b"}]}\n```',
                )
            if role == "backend" and eng == "codex":
                return EngineResult(
                    engine="codex", session_id="dead-codex-thread", reply="", exit_code=1,
                    duration_sec=0.2, prompt_chars=100, reply_chars=0,
                    error="You've hit your usage limit.", quota_exhausted=True,
                )
            if role == "backend" and eng == "agy":
                # Must be fresh isolated AGY session (NOT Codex UUID) with active contract injected!
                self.assertIsNone(call["session_id"])
                self.assertIn("mul.mul(a,b)", call["prompt"])
                (Path(call["workdir"]) / "mul.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
                (Path(call["workdir"]) / "test_mul.py").write_text(
                    "import unittest\nfrom mul import mul\nclass T(unittest.TestCase):\n    def test_m(self): self.assertEqual(mul(3,4), 12)\n",
                    encoding="utf-8",
                )
                return EngineResult(
                    engine="agy", session_id="agy-backend-takeover", exit_code=0, duration_sec=0.1,
                    prompt_chars=len(call["prompt"]), reply_chars=90,
                    reply='```synapse-json\n{"summary":"AGY took over and built mul.py","commits":[{"kind":"artifact","topic":"mul-impl","summary":"Implemented mul.mul","files":["mul.py","test_mul.py"]}]}\n```',
                )
            if role == "tester":
                return EngineResult(
                    engine="shell", session_id=None, exit_code=0, duration_sec=0.05,
                    prompt_chars=len(call["command"] or ""), reply_chars=10, reply="OK",
                )
            if role == "critic":
                self.assertEqual(eng, "agy")
                self.assertNotEqual(call["session_id"], "agy-backend-takeover")
                return EngineResult(
                    engine="agy", session_id="agy-critic-fo", exit_code=0, duration_sec=0.1,
                    prompt_chars=len(call["prompt"]), reply_chars=60,
                    reply='```synapse-json\n{"summary":"Clean implementation, tests pass","challenges":[],"resolutions":[]}\n```',
                )
            raise AssertionError(f"Unexpected call {role}/{eng}")

        orch = SwarmOrchestrator(self.cortex, engine_runner=MockEngine(handler))
        res = orch.run_mission(
            "Implement mul.mul(a, b)",
            roles=("architect", "backend", "tester", "critic"),
            max_rounds=2,
            quota_failover=True,
        )
        self.assertTrue(res["converged"])
        self.assertEqual(res["rounds_used"], 1)
        self.assertEqual(len(res["failovers"]), 1)
        self.assertEqual(res["failovers"][0]["from_engine"], "codex")
        self.assertEqual(res["failovers"][0]["to_engine"], "agy")
        self.assertEqual(res["exhausted_engines"], ["codex"])
        self.assertEqual(res["metrics"]["failovers_count"], 1)
        rec = self.cortex.recall("quota-failover", mission_id=res["mission_id"])
        self.assertTrue(any("quota-failover:codex->agy" in r["topic"] for r in rec["results"]))

    def test_all_same_engine_multi_role_playbook(self):
        seen: list[tuple[str, str, str]] = []

        def handler(call: dict) -> EngineResult:
            role = call["role"]
            eng = call["engine"]
            # Must honor all_engine="codex" on EVERY role with distinct isolated sessions!
            self.assertEqual(eng, "codex")
            self.assertNotIn("over-engineering", call["prompt"].lower())
            self.assertNotIn("defensive bloat", call["prompt"].lower())
            sid = f"codex-{role}-iso"
            seen.append((role, eng, sid))
            if role in ("pm", "scout"):
                return EngineResult(
                    engine=eng, session_id=sid, exit_code=0, duration_sec=0.05,
                    prompt_chars=len(call["prompt"]), reply_chars=80,
                    reply=json.dumps({"summary": f"{role} done", "commits": [{"kind": "finding" if role == "scout" else "decision", "topic": role, "summary": f"{role} baseline"}]}),
                )
            if role == "creator":
                return EngineResult(
                    engine=eng, session_id=sid, exit_code=0, duration_sec=0.05,
                    prompt_chars=len(call["prompt"]), reply_chars=90,
                    reply=json.dumps({"summary": "Drafted proposal", "commits": [{"kind": "artifact", "topic": "draft", "summary": "Clean v1 draft"}]}),
                )
            return EngineResult(
                engine=eng, session_id=sid, exit_code=0, duration_sec=0.05,
                prompt_chars=len(call["prompt"]), reply_chars=70,
                reply=json.dumps({"summary": f"{role} approved", "challenges": [], "resolutions": []}),
            )

        orch = SwarmOrchestrator(self.cortex, engine_runner=MockEngine(handler))
        res = orch.run_mission(
            "Write a crisp multi-agent strategy brief",
            playbook="research-creative",
            all_engine="codex",
            max_rounds=1,
            use_worktrees=False,
        )
        self.assertTrue(res["converged"])
        self.assertEqual(res["playbook"], "research-creative")
        self.assertEqual([r for r, _, _ in seen[:3]], ["pm", "scout", "creator"])
        self.assertEqual({r for r, _, _ in seen[3:]}, {"creative_reviewer", "red_team"})
        self.assertEqual(len({sid for _, _, sid in seen}), 5)
        for role_key in ("pm", "scout", "creator", "creative_reviewer", "red_team"):
            self.assertTrue(res["resolved_bindings"][role_key].startswith("codex:"))

    def test_custom_role_bindings_and_roster_persistence(self):
        from synapse_core.roster import load_roster, parse_model_slot, resolve_slot, save_roster

        slot = parse_model_slot("codex:gpt-6.3-astra:medium")
        self.assertEqual(slot.engine, "codex")
        self.assertEqual(slot.model, "gpt-6.3-astra")
        self.assertEqual(slot.effort, "medium")
        self.assertEqual(slot.to_spec(), "codex:gpt-6.3-astra:medium")

        save_roster(self.tmp, {
            "active_playbook": "full-stack",
            "all_engine": "agy",
            "bindings": {"backend": "codex:gpt-6.3-astra:high"},
        })
        loaded = load_roster(self.tmp)
        self.assertEqual(loaded["active_playbook"], "full-stack")
        self.assertEqual(loaded["all_engine"], "agy")
        self.assertEqual(loaded["bindings"]["backend"], "codex:gpt-6.3-astra:high")

        # Explicit binding overrides all_engine; other LLM roles follow all_engine; tester stays shell
        eff_backend, pinned_b = resolve_slot("backend", saved_roster=loaded)
        self.assertTrue(pinned_b)
        self.assertEqual(eff_backend.to_spec(), "codex:gpt-6.3-astra:high")

        eff_frontend, pinned_f = resolve_slot("frontend", saved_roster=loaded)
        self.assertTrue(pinned_f)
        self.assertEqual(eff_frontend.engine, "agy")

        eff_tester, _ = resolve_slot("tester", saved_roster=loaded)
        self.assertEqual(eff_tester.engine, "shell")

    def test_mission_control_api_stream_and_demo(self):
        from threading import Thread
        import time
        import urllib.request
        from synapse_core.radar import make_radar_server

        server = make_radar_server(self.tmp, host="127.0.0.1", port=0)
        port = server.server_address[1]
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
            self.assertIn("Synapse Mission Control", html)
            import re
            config = json.loads(re.search(r"window\.__SYNAPSE_BOOTSTRAP__\s*=\s*(\{.*?\});", html)[1])
            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + config["token"]}

            req_bind = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/bindings",
                data=json.dumps({"active_playbook": "research-creative", "all_engine": "agy"}).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req_bind, timeout=5) as resp:
                roster_data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(roster_data["saved"]["active_playbook"], "research-creative")
            self.assertEqual(roster_data["saved"]["all_engine"], "agy")

            req_demo = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/demo",
                data=json.dumps({"goal": "Test live demo stream"}).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req_demo, timeout=5) as resp:
                self.assertEqual(resp.status, 202)

            deadline = time.monotonic() + 10.0
            state_data = {}
            while time.monotonic() < deadline:
                with urllib.request.urlopen(urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/state", headers=headers), timeout=5) as resp:
                    state_data = json.loads(resp.read().decode("utf-8"))
                missions = state_data.get("missions") or []
                if missions and missions[0]["state"] == "converged":
                    break
                time.sleep(0.25)

            self.assertTrue(state_data["missions"])
            self.assertEqual(state_data["missions"][0]["state"], "converged")
            self.assertGreater(len(state_data["stream"]), 5)
            self.assertTrue(any(ev["kind"] == "thinking" for ev in state_data["stream"]))
            self.assertTrue(any(ev["kind"] == "done" for ev in state_data["stream"]))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
