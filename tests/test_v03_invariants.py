"""M3/M4 release invariants. Mock missions use plain directories without Git or LLM CLIs."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from synapse_core.api import make_api_server
from synapse_core.control import SynapseControlService
from synapse_core.cortex import Cortex
from synapse_core.engines import EngineResult, MockEngine
from synapse_core.installer import init_workspace
from synapse_core.supervisor import CancellationToken, ProcessSupervisor
from synapse_core.swarm import SwarmOrchestrator


def answer(call, text=None, *, code=0, error=None):
    if text is None:
        text = "OK" if call["role"] == "tester" else {"summary": "done", "challenges": []}
    if not isinstance(text, str):
        text = json.dumps(text)
    return EngineResult(call["engine"], "warm-" + call["role"], text, code, 0.01,
                        len(call["prompt"]), len(text), error=error)


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.c = Cortex(self.root)


class LedgerTests(WorkspaceTest):
    def test_concurrent_cursor_reads(self):
        nodes = [self.c.commit("finding", "event", f"payload {n}", author_engine="agy") for n in range(8)]
        barrier = threading.Barrier(2)
        advanced = threading.Event()

        def consumer(slow):
            pack = self.c.prepare_delta("shared", engine="codex", upper_seq=2 if slow else 5)
            barrier.wait(timeout=5)
            if slow:
                self.assertTrue(advanced.wait(5))
            through = self.c.ack_delta("shared", pack["to_seq"])
            advanced.set()
            return through, pack

        with ThreadPoolExecutor(2) as pool:
            slow, fast = pool.map(consumer, [True, False])
        self.assertEqual((slow[0], fast[0]), (5, 5))
        rest = self.c.pull_delta("shared", engine="codex")
        self.assertEqual(rest["from_seq"], 5)
        delivered = fast[1]["injected_text"] + rest["injected_text"]
        self.assertEqual(re.findall(r"F-\d+", delivered), [n["id"] for n in nodes])

    def test_delta_boundary_and_continuation(self):
        ids = [self.c.commit("finding", "payload", str(i) * 400, author_engine="agy")["id"] for i in range(3)]
        for i in range(3):
            pack = self.c.pull_delta("tiny", engine="codex", budget_chars=600)
            self.assertEqual(pack["events_count"], 1)
            self.assertIn(ids[i], pack["injected_text"])
            self.assertIn(str(i) * 400, pack["injected_text"])
            self.assertEqual(pack["has_more"], i < 2)
            self.assertEqual(pack["to_seq"], i + 1)

    def test_cross_mission_recall_and_resolution(self):
        a, b = [self.c.create_mission(goal, ["builder"], 1)["id"] for goal in ("a", "b")]
        item = self.c.challenge("spec", "blocker", "privatefoo", mission_id=a, author_engine="agy")
        self.assertFalse(self.c.recall("privatefoo", mission_id=b)["results"])
        self.assertFalse(self.c.prepare_delta("B", engine="codex", mission_id=b)["has_delta"])
        with self.assertRaises(ValueError):
            self.c.resolve(item["id"], "fixed", mission_id=b, author_engine="codex")
        self.assertEqual(len(self.c.active_blockers(a)), 1)

    def test_invalid_installer_json_preserved(self):
        path = self.root / ".agents" / "hooks.json"
        path.parent.mkdir()
        original = b'{"bad": \r\n'
        path.write_bytes(original)
        with self.assertRaises(ValueError):
            init_workspace(self.root, Path(__file__))
        self.assertEqual(path.read_bytes(), original)


class CoordinatorTests(WorkspaceTest):
    def mission(self, handler=answer, **kwargs):
        self.runner = MockEngine(handler)
        opts = dict(roles=["backend", "tester", "critic"], verification_profile="python-unittest", max_rounds=1)
        with patch.dict(os.environ, {"PATH": ""}):
            return SwarmOrchestrator(self.c, self.runner).run_mission("Fix boundary", **(opts | kwargs))

    def test_missing_verification(self):
        result = self.mission(verification_profile=None)
        self.assertFalse(result["converged"])
        self.assertEqual(result["verification_outcome"], "SKIPPED")
        for outcome in ("SKIPPED", "NOT_REQUIRED"):
            result = self.mission(lambda j: answer(j, outcome) if j["role"] == "tester" else answer(j))
            self.assertFalse(result["converged"])

    def test_partial_reply_nonzero(self):
        result = self.mission(lambda j: answer(j, code=1 if j["role"] == "backend" else 0))
        self.assertFalse(result["converged"])
        attempt, = self.c.list_attempts(result["mission_id"])
        self.assertEqual(attempt["outcome"], "ERROR")
        self.assertTrue(attempt["failure_fingerprint"])

    def test_reviewer_timeout_error_or_protocol_failure(self):
        for error in ("timed out", "protocol error", None):
            def handler(j):
                if j["role"] == "critic":
                    return answer(j, None if error else "looks good", error=error)
                return answer(j)
            result = self.mission(handler)
            self.assertFalse(result["converged"])
            self.assertNotEqual(self.c.list_attempts(result["mission_id"])[-1]["outcome"], "PASS")

    def test_stagnation_pivots_once(self):
        def handler(j):
            if j["role"] == "backend":
                (Path(j["workdir"]) / "retry.py").write_text("candidate = 42")
                return answer(j, {"summary": "predecessor speculation"})
            if j["role"] == "tester":
                return answer(j, "FAIL: test_boundary", code=1)
            return answer(j)
        result = self.mission(handler, max_rounds=4)
        builds = [j for j in self.runner.calls if j["role"] == "backend"]
        self.assertEqual([j["engine"] for j in builds], ["codex", "codex", "agy", "agy"])
        self.assertIsNone(builds[2]["session_id"])
        self.assertIn("candidate = 42", builds[2]["prompt"])
        self.assertIn("test_boundary", builds[2]["prompt"])
        self.assertNotIn("predecessor speculation", builds[2]["prompt"])
        self.assertEqual(result["metrics"]["pivots_count"], 1)
        self.assertEqual(sum(r["kind"] == "pivot" for r in self.c.recent_stream()), 1)
        self.assertFalse(result["converged"])

    def test_improving_failure_count_prevents_pivot(self):
        def handler(j):
            if j["role"] == "tester" and j["round_num"] < 3:
                ids = [str(n) for n in range(18 if j["round_num"] == 1 else 2)]
                return answer(j, {"failing_test_ids": ids, "outcome": "FAIL"}, code=1)
            return answer(j)
        result = self.mission(handler, max_rounds=3)
        self.assertTrue(result["converged"], result["summary"])
        self.assertEqual(result["metrics"]["pivots_count"], 0)
        self.assertEqual([len(x["failing_test_ids"]) for x in result["metrics"]["progress"]], [18, 2])

    def test_newly_accepted_criteria_break_stagnation(self):
        def handler(j):
            if j["role"] == "critic":
                return answer(j, dict(summary="coverage", challenges=[], approved=j["round_num"] == 3,
                                      passed_acceptance_ids=["boundary"] if j["round_num"] > 1 else []))
            return answer(j)
        result = self.mission(handler, max_rounds=3)
        self.assertTrue(result["converged"], result["summary"])
        self.assertEqual(result["metrics"]["pivots_count"], 0)

    def test_parallel_blind_review_same_frozen_pack(self):
        barrier = threading.Barrier(2)
        packs = {}

        def handler(j):
            if j["role"] == "backend":
                (Path(j["workdir"]) / "test.py").write_text("value = 22")
                return answer(j, {"summary": "private-builder", "commits": [
                    {"kind": "decision", "topic": "notes", "summary": "private-builder"}]})
            if j["role"] in ("red_team", "creative_reviewer"):
                packs[j["role"]] = j["prompt"].split("Guidance: []\n")[1]
                barrier.wait(timeout=5)
                return answer(j, {"summary": "private-peer", "challenges": []})
            return answer(j)

        result = self.mission(handler, roles=["backend", "tester", "red_team", "creative_reviewer"])
        self.assertTrue(result["converged"], result["summary"])
        self.assertEqual(packs["red_team"], packs["creative_reviewer"])
        pack = packs["red_team"]
        self.assertIn(self.c.list_candidates(result["mission_id"])[0]["snapshot_hash"], pack)
        self.assertIn("value = 22", pack)
        self.assertNotIn("private-", pack)
        self.assertEqual([t["role"] for t in result["turns"]][-2:], ["creative_reviewer", "red_team"])

    def test_failed_builder_leaves_primary_untouched(self):
        path = self.root / "source"
        path.write_bytes(b"unsaved")
        def handler(j):
            root = Path(j["workdir"])
            (root / "source").unlink()
            (root / "leak").write_text("leak")
            return answer(j, code=2)
        self.assertFalse(self.mission(handler)["converged"])
        self.assertEqual(path.read_bytes(), b"unsaved")
        self.assertFalse((self.root / "leak").exists())

    def test_coordinator_exception_is_durably_failed(self):
        with patch("synapse_core.swarm.CandidateWorkspace", side_effect=RuntimeError("boom")):
            result = self.mission()
        row = Cortex(self.root).get_mission(result["mission_id"])
        self.assertEqual(row["state"], "failed")
        self.assertIn("boom", row["summary"])
        self.assertIsNotNone(row["finished_at"])

    def test_reviewer_rewrite_rejected_even_with_same_file_names(self):
        def handler(j):
            if j["role"] != "tester":
                (Path(j["workdir"]) / "same.txt").write_text(j["role"])
            return answer(j)
        self.assertFalse(self.mission(handler)["converged"])
        self.assertFalse((self.root / "same.txt").exists())

    def test_arena_winner_only(self):
        barrier = threading.Barrier(2)
        def handler(j):
            path = Path(j["workdir"])
            if j["role"] == "backend":
                (path / j["engine"]).write_text(j["engine"])
                barrier.wait(timeout=5)
            if j["role"] == "tester" and (path / "agy").exists():
                return answer(j, "FAIL: boundary", code=1)
            return answer(j)
        result = self.mission(handler, strategy="arena")
        self.assertTrue(result["converged"], result["summary"])
        self.assertFalse((self.root / "agy").exists())
        self.assertEqual((self.root / "codex").read_text(), "codex")
        board = result["metrics"]["arena"]
        self.assertEqual([r["engine"] for r in board if r["winner"]], ["codex"])
        self.assertEqual(len(board), 2)
        for row in board:
            prompt, = [j["prompt"] for j in self.runner.calls if j["role"] == "critic"
                       and row["snapshot_hash"] in j["prompt"]]
            self.assertIn(row["verification_outcome"], prompt)

    def test_partitioned_combined_review(self):
        def handler(j):
            if j["role"] in ("frontend", "backend"):
                (Path(j["workdir"]) / j["role"]).write_text("ok")
            return answer(j)
        result = self.mission(handler, strategy="partitioned", roles=["frontend", "backend", "tester", "critic"])
        self.assertTrue(result["converged"], result["summary"])
        for role in ("frontend", "backend"):
            self.assertEqual((self.root / role).read_text(), "ok")
            self.assertIn("a/" + role, self.runner.calls[-1]["prompt"])

    def test_pinned_engine_and_disabled_pivot(self):
        def handler(j):
            return answer(j, "FAIL: broken", code=1) if j["role"] == "tester" else answer(j)

        for options in ({"bindings": {"backend": "codex"}}, {"cognitive_pivot": False}):
            result = self.mission(handler, max_rounds=3, **options)
            self.assertEqual(result["metrics"]["pivots_count"], 0)
            self.assertEqual(result["state"], "escalated")

    def test_stale_primary_never_overwritten(self):
        source = self.root / "source"
        source.write_text("original")
        def handler(j):
            if j["role"] == "backend":
                (Path(j["workdir"]) / "source").write_text("candidate")
            elif j["role"] == "critic":
                source.write_text("new primary edit")
            return answer(j)
        result = self.mission(handler)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(source.read_text(), "new primary edit")



class ProcessIntegrationTests(WorkspaceTest):
    def test_real_unittest_verification_isolated_and_allowlisted(self):
        def build(prompt, workdir, **kwargs):
            self.assertFalse(kwargs["readonly"])
            (workdir / "test_real.py").write_text(
                "import unittest, pathlib\nclass Test(unittest.TestCase):\n"
                "    def test_boundary(self):\n"
                "        pathlib.Path('generated').write_text('test side effect')\n"
                "        self.assertEqual(2+2, 4)\n")
            return answer({"role": "backend", "engine": "codex", "prompt": prompt})

        def review(prompt, workdir, **kwargs):
            self.assertTrue(kwargs["readonly"])
            self.assertIsNone(kwargs["session_id"])
            self.assertIn("Ran 1 test", prompt)
            self.assertFalse((workdir / "generated").exists())
            return answer({"role": "critic", "engine": "agy", "prompt": prompt})

        with patch("synapse_core.swarm.run_codex_turn", build), patch("synapse_core.swarm.run_agy_turn", review):
            result = SwarmOrchestrator(self.c).run_mission("verify", roles=["backend", "tester", "critic"],
                                                           verify_cmd="python -m unittest discover -s .", max_rounds=1)
        self.assertTrue(result["converged"], result["summary"])
        self.assertTrue((self.root / "test_real.py").is_file())
        self.assertFalse((self.root / "generated").exists())

    def test_descendant_process_tree_cancellation(self):
        # The grandchild holds its own listening socket. Rebinding after
        # cancellation also works on Unix hosts with unreaped zombie PIDs.
        child = ("import socket,time; s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(); "
                 "print(s.getsockname()[1],flush=True); time.sleep(20)")
        parent = ("import subprocess,sys,time; "
                  f"p=subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(20)")
        token = CancellationToken()
        ports = []
        def ready(line):
            ports.append(int(line))
            token.cancel()
        result = ProcessSupervisor.run([sys.executable, "-c", parent], cwd=self.root, timeout=10,
                                       cancel_token=token, on_stdout_line=ready)
        self.assertTrue(result.cancelled)
        self.assertFalse(result.timed_out)
        self.assertEqual(len(ports), 1)
        deadline = time.monotonic() + 3
        with socket.socket() as sock:
            while True:
                try:
                    sock.bind(("127.0.0.1", ports[0]))
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        self.fail("Descendant still owns its socket")
                    time.sleep(0.05)


class ControlTests(WorkspaceTest):
    def setUp(self):
        super().setUp()
        self.server = make_api_server(self.root, port=0)
        self.control = self.server.control
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def request(self, path, body=None, auth=True, **extra):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(client.close)
        headers = {"Content-Type": "application/json", **extra}
        if auth:
            headers["Authorization"] = "Bearer " + self.server.auth_token
        client.request("GET" if body is None else "POST", path,
                       body=None if body is None else json.dumps(body), headers=headers)
        response = client.getresponse()
        self.addCleanup(response.close)
        return response

    def wait_terminal(self, mid):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            mission = self.c.get_mission(mid)
            if mission["finished_at"]:
                return mission
            time.sleep(0.05)
        self.fail("Coordinator did not terminate")

    def test_double_cancel(self):
        mid = json.load(self.request("/api/demo", {}))["mission_id"]
        for _ in range(2):
            self.assertIn(self.request("/api/cancel", {"mission_id": mid}).status, (200, 202))
        self.assertEqual(self.wait_terminal(mid)["state"], "cancelled")
        self.assertEqual(len(self.c.list_controls(mid)), 1)

    def test_recovery_and_scoped_waiver(self):
        stale = self.c.create_mission("stale", ["backend"], 1)["id"]
        service = SynapseControlService(self.root)
        self.assertEqual(self.c.get_mission(stale)["state"], "failed")
        mid = self.c.create_mission("manual", ["backend"], 1)["id"]
        finding = self.c.challenge("test", "blocker", "Check assumption", proof="actual evidence",
                                   author_engine="agy", mission_id=mid)
        action = {"action": "waive_obligation", "obligation_id": finding["id"]}
        with self.assertRaises(ValueError):
            service.override_mission(mid, action)
        service.override_mission(mid, dict(action, reason="Reviewed with owner"))
        row, = service.get_mission_detail(mid)["obligations"]
        self.assertEqual(row["state"], "waived")
        self.assertEqual(row["payload"]["proof"], "actual evidence")
        required = self.c.commit("obligation", "tests", "Missing verification", author_engine="system",
                                 mission_id=mid, payload={"source": "verification"})
        with self.assertRaises(ValueError):
            service.override_mission(mid, dict(action, obligation_id=required["id"], reason="override"))

    def test_sse_replay_and_auth(self):
        self.assertEqual(self.request("/api/events", auth=False).status, 401)
        self.assertEqual(self.request("/api/run", dict(goal="g", verify_cmd="python -m unittest")).status, 400)
        for n in range(5):
            self.c.commit("finding", "replay", f"item {n}", author_engine="agy")
        initial = self.request("/api/events")
        self.assertEqual(initial.readline().strip(), b"id: 5")
        self.assertEqual(initial.readline().strip(), b"event: snapshot")
        initial.close()
        res = self.request("/api/events", **{"Last-Event-ID": "2"})
        self.assertEqual(res.status, 200)
        for seq in range(3, 6):
            self.assertEqual(res.readline().strip(), f"id: {seq}".encode())
            self.assertTrue(res.readline().startswith(b"event: "))
            row = json.loads(res.readline().decode().removeprefix("data: "))
            self.assertEqual(row["seq"], seq)
            self.assertEqual(res.readline(), b"\n")
        res.close()

    def test_http_boundaries_demo_and_idempotency(self):
        self.assertEqual(self.request("/", Host="spoof.invalid").status, 403)
        self.assertEqual(self.request("/assets/%2e%2e/index.html").status, 403)
        self.assertEqual(self.request("/api/demo", {}, Origin="null").status, 403)
        self.assertEqual(self.request("/api/demo", {"goal": "x"*262144}).status, 413)
        self.assertEqual(self.request("/api/run", {"goal": "x", "verification_profile": "pytest",
                                                  "verification_targets": ["../outside"]}).status, 400)
        key = {"Idempotency-Key": "demo-1"}
        first = self.request("/api/demo", {}, **key)
        self.assertEqual(first.status, 202)
        mid = json.load(first)["mission_id"]
        self.assertEqual(mid, json.load(self.request("/api/demo", {}, **key))["mission_id"])
        self.assertEqual(self.wait_terminal(mid)["state"], "converged")
        data = json.load(self.request("/api/diff?mission_id=" + mid))
        self.assertIn("diff --git", data["diff"])
        self.assertEqual(len(data["candidates"]), 2)
        node = next(n for n in self.c.snapshot()["recent_nodes"] if n["kind"] == "artifact")
        artifact = json.load(self.request("/api/artifacts/" + node["id"]))
        self.assertEqual(node["artifact_sha256"], artifact["sha256"])
        self.assertIn("can_retry", artifact["content"])
        self.assertFalse((self.root / "retry.py").exists())

    def test_steer_and_override_invalidate_previous_approval(self):
        started, release = threading.Event(), threading.Event()

        def handler(j):
            if j["role"] == "backend" and j["round_num"] == 1:
                started.set()
                release.wait(5)
            return answer(j)
        self.control.engine_runner = MockEngine(handler)
        mid = self.control.dispatch_mission("task", roles=["backend", "tester", "critic"],
                                            verification_profile="python-unittest")["mission_id"]
        try:
            self.assertTrue(started.wait(5))
            peer = SynapseControlService(self.root)
            peer.override_mission(mid, {"action": "set_binding", "role": "backend", "engine": "agy"})
            node = peer.steer_mission(mid, "Apply new scope")
            self.assertEqual(node["authority"], "human")
        finally:
            release.set()
        result = self.wait_terminal(mid)
        self.assertEqual(result["state"], "converged", result["summary"])
        self.assertEqual(result["round"], 2)
        second = [j for j in self.control.engine_runner.calls if j["role"] == "backend"][1]
        self.assertIsNone(second["session_id"])
        self.assertIn("Apply new scope", second["prompt"])
        self.assertEqual(second["engine"], "agy")
        self.assertFalse(self.control.get_roster()["saved"]["bindings"])
        self.assertFalse(self.c.list_controls(mid, pending_only=True))
