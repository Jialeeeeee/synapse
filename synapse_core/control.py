"""Application service shared by the CLI, MCP and authenticated loopback API."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import threading
import time

from .cortex import Cortex, sha256_text
from .roster import PLAYBOOKS, parse_model_slot, resolve_role, roster_catalog, save_roster
from .supervisor import CancellationToken, ProcessSupervisor
from .swarm import TERMINAL, SwarmOrchestrator, queue_mission, scheduling_lock, validate_options


class Conflict(ValueError):
    """The operation is incompatible with the current mission state."""


def _alive(pid):
    if not pid:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # os.kill(pid, 0) on Windows would terminate the other coordinator.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            return kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 258
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _recover(c):
    # The M1 bulk recovery helper assumes exclusive startup. An MCP process
    # can also start while a CLI/UI coordinator still owns a live mission.
    with scheduling_lock(c):
        with c.db() as db:
            rows = db.execute("SELECT id,state,metrics_json FROM missions WHERE finished_at IS NULL").fetchall()
        stale = [row for row in rows if row["state"] not in TERMINAL
                 and not _alive(json.loads(row["metrics_json"]).get("owner_pid"))]
        if len(stale) == len(rows):
            c.recover_orphaned_missions()
        else:
            for row in stale:
                c.update_mission(row["id"], state="cancelled" if row["state"] == "cancelling" else "failed",
                                 finished=True, summary="Coordinator interrupted")


class SynapseControlService:
    def __init__(self, workdir: Path | str, *, engine_runner=None):
        self.cortex = Cortex(workdir)
        self.workdir = self.cortex.workdir
        self.engine_runner = engine_runner
        self._tokens = {}
        _recover(self.cortex)

    def get_state(self):
        return {**self.cortex.snapshot(), "roster": self.get_roster()}

    def get_roster(self):
        return roster_catalog(self.workdir)

    def update_bindings(self, patch):
        if not isinstance(patch, dict) or set(patch) - {"active_playbook", "bindings", "all_engine"}:
            raise ValueError("Invalid roster patch")
        if "active_playbook" in patch and patch["active_playbook"] not in PLAYBOOKS:
            raise ValueError("Unknown playbook")
        if patch.get("all_engine") not in (None, "agy", "codex") or not isinstance(patch.get("bindings", {}), dict):
            raise ValueError("Invalid engine or bindings")
        with scheduling_lock(self.cortex):
            save_roster(self.workdir, patch)
            return self.get_roster()

    def run_mission(self, goal, *, on_progress=None, **options):
        return SwarmOrchestrator(self.cortex, self.engine_runner, on_progress).run_mission(goal, **options)

    def dispatch_mission(self, goal, *, playbook=None, roles=None, strategy="single", bindings=None,
                         all_engine=None, verification_profile=None, verification_targets=None,
                         verify_cmd=None, max_rounds=4, quota_failover=True, cognitive_pivot=True, demo=False):
        if not all(type(v) is bool for v in (demo, quota_failover, cognitive_pivot)):
            raise ValueError("Expected boolean routing flags")
        playbook, roles, _ = validate_options(self.workdir, goal, playbook, roles, strategy, bindings,
                                              all_engine, verification_profile, verification_targets, max_rounds)
        c = self.cortex
        token = CancellationToken()
        mid = queue_mission(c, goal, roles, max_rounds)
        self._tokens[mid] = token

        def finish_error(exc):
            if c.get_mission(mid)["state"] not in TERMINAL:
                c.update_mission(mid, state="cancelled" if token.is_cancelled() else "failed",
                                 summary=str(exc), finished=True)

        def coordinate():
            try:
                if demo:
                    self._simulate(mid, token, roles, strategy)
                else:
                    self.run_mission(goal, mission_id=mid, playbook=playbook, roles=roles, strategy=strategy,
                                     bindings=bindings, all_engine=all_engine, verification_profile=verification_profile,
                                     verification_targets=verification_targets, verify_cmd=verify_cmd,
                                     max_rounds=max_rounds, quota_failover=quota_failover,
                                     cognitive_pivot=cognitive_pivot, cancel_token=token)
            except BaseException as exc:
                finish_error(exc)
            finally:
                self._tokens.pop(mid, None)

        try:
            seq = c.head_seq()
            threading.Thread(target=coordinate, name=f"synapse-{mid}", daemon=True).start()
        except BaseException as exc:
            self._tokens.pop(mid, None)
            finish_error(exc)
            raise
        return dict(status="started", mission_id=mid, state="queued", event_seq=seq)

    def run_demo_mission(self, goal="Demonstrate blind review and candidate selection", **options):
        return self.dispatch_mission(goal, demo=True, **options)

    def _simulate(self, mid, token, roles, strategy):
        c = self.cortex
        start = time.monotonic()
        slots = {r: resolve_role(r).default_slot.engine for r in roles}
        stop = threading.Event()
        detach = token.register_killer(stop.set)
        builder = next((r for r in roles if resolve_role(r).phase == "build"), "backend")
        reviewer = next((r for r in roles if resolve_role(r).phase == "review"), "red_team")
        planner = next((r for r in roles if resolve_role(r).phase == "plan"), "architect")

        def step(phase, role, kind, text):
            with scheduling_lock(c):
                for item in c.list_controls(mid, pending_only=True):
                    data = item["payload"]
                    if item["kind"] == "cancel":
                        token.cancel()
                    elif item["kind"] == "override":
                        slots[data["role"]] = parse_model_slot(data["binding"]).engine
                    else:
                        c.emit_stream(mid, "human", "human", "acting", "steer", data["text"])
                    c.mark_control_applied(item["id"])
                if token.is_cancelled():
                    raise InterruptedError
                c.update_mission(mid, state=phase, round_num=1)
                c.emit_stream(mid, role, slots.get(role, "shell"), "thinking" if kind == "thinking" else "acting",
                              kind, "[Demo] " + text)
            if phase != "integrating":
                stop.wait(0.18)

        try:
            step("planning", planner, "thinking", "Define retry limits and the zero-budget case")
            c.commit("contract", "Demo / retry budget", "Allow retries only below the limit.",
                     mission_id=mid, author_engine="system", author_role=planner)
            step("building", builder, "tool", "Inspect retry.py and boundary tests")
            board = []
            for engine, op in (("agy", "<="), ("codex", "<")):
                body = f"def can_retry(attempt, limit):\n    return attempt {op} limit\n"
                diff = ("diff --git a/retry.py b/retry.py\nnew file mode 100644\n--- /dev/null\n"
                        "+++ b/retry.py\n@@ -0,0 +1,2 @@\n" + "".join("+" + line for line in body.splitlines(True)))
                sha = c.store_artifact(diff, "text/x-diff")["sha256"]
                winner = engine == "codex"
                row = c.record_candidate(mid, 1, builder, "demo", sha256_text(body), sha, "simulated")
                board.append(dict(candidate_id=row["id"], engine=engine, role=builder,
                                  snapshot_hash=row["snapshot_hash"], verification_outcome="PASS" if winner else "FAIL",
                                  blockers=int(not winner), score=100 if winner else 50, winner=winner))
            c.commit("artifact", "Demo / retry.py", "Retry predicate and zero-budget example",
                     artifact_body=body + "\nassert not can_retry(0, 0)\n", author_engine="codex",
                     author_role=builder, mission_id=mid)
            step("building", builder, "file_change", "Two independent retry.py implementations")
            step("verifying", "tester", "verdict", "FAIL · limit=0 still allows retry in candidate A")
            challenge = c.challenge("retry.py", "blocker", "At the boundary candidate A retries once too often.",
                                    mission_id=mid, author_engine="agy", author_role=reviewer)
            step("reviewing", reviewer, "obligation", challenge["summary"])
            slots[builder] = "codex"
            step("building", builder, "pivot", "Fresh session with boundary failure and contract")
            step("verifying", "tester", "verdict", "PASS · zero, below and at limit in candidate B")
            verified = time.monotonic() - start
            step("reviewing", reviewer, "thinking", "Check candidate B against the frozen evidence")
            c.resolve(challenge["id"], "Strict comparison excludes the boundary.", author_engine="agy",
                      author_role=reviewer, mission_id=mid)
            step("integrating", builder, "tool", "Select candidate B in simulation only")
            elapsed = time.monotonic() - start
            metrics = dict(demo=True, strategy=strategy, arena=board, wall_clock_seconds=elapsed,
                           total_duration_sec=elapsed, time_to_first_verified_candidate=verified,
                           first_pass_acceptance_rate=0, reviewer_unique_valid_findings=1,
                           pivots_count=1, failovers_count=0, compression_ratio=1, llm_turns=0)
            c.emit_stream(mid, builder, "codex", "done", "done", "Demo complete · primary unchanged")
            c.update_mission(mid, state="converged", metrics=metrics, summary="Simulation complete", finished=True)
        except InterruptedError:
            c.update_mission(mid, state="cancelling")
            c.update_mission(mid, state="cancelled", finished=True, summary="Demo cancelled")
        finally:
            detach()

    def _mission(self, mid, *, active=False):
        if not isinstance(mid, str) or not mid:
            raise ValueError("mission_id required")
        row = self.cortex.get_mission(mid)
        if not row:
            raise KeyError("Unknown mission")
        if active and row["state"] in (*TERMINAL, "cancelling", "integrating"):
            raise Conflict("Mission no longer accepts changes")
        return row

    def cancel_mission(self, mission_id):
        with scheduling_lock(self.cortex):
            state = self._mission(mission_id)["state"]
            if state == "integrating":
                raise Conflict("Integration already committed")
            if state not in TERMINAL and state != "cancelling":
                self.cortex.enqueue_control(mission_id, "cancel")
                self.cortex.update_mission(mission_id, state="cancelling")
                state = "cancelling"
            token = self._tokens.get(mission_id)
            if token and state == "cancelling":
                token.cancel()
            return dict(mission_id=mission_id, state=state, status=state)

    def override_mission(self, mission_id, payload):
        c = self.cortex
        with scheduling_lock(c):
            row = self._mission(mission_id, active=True)
            if payload.get("action") == "set_binding":
                if not isinstance(payload.get("role"), str):
                    raise ValueError("A role is required")
                spec = resolve_role(payload.get("role"))
                role = next((r for r in row["roles"] if resolve_role(r).name == spec.name), None)
                slot = parse_model_slot(payload.get("binding") or payload)
                if not role or spec.phase == "verify" or slot.engine == "shell":
                    raise ValueError("Expected an active LLM role and engine")
                data = dict(role=role, binding=slot.to_dict(), action="set_binding")
                for key in ("allow_pivot", "allow_failover"):
                    if type(payload.get(key, False)) is not bool:
                        raise ValueError("Expected boolean permission")
                    data[key] = payload.get(key, False)
                return c.enqueue_control(mission_id, "override", data)
            if payload.get("action") != "waive_obligation":
                raise ValueError("Unknown override action")
            oid, reason = payload.get("obligation_id"), payload.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError("A nonempty waiver reason is required")
            with c.db() as db:
                item = db.execute("""SELECT o.source,n.payload FROM obligations o JOIN nodes n ON n.id=o.node_id
                    WHERE o.mission_id=? AND o.node_id=? AND o.state='open'""", (mission_id, oid)).fetchone()
            if not item or item["source"] in ("verification", "acceptance") or json.loads(item["payload"]).get("mandatory"):
                raise ValueError("Unknown or mandatory obligation")
            return c.waive_obligation(oid, reason)

    def steer_mission(self, mission_id, text, *, scope="mission", pinned=True):
        if not isinstance(text, str) or not text.strip() or type(pinned) is not bool:
            raise ValueError("Expected nonempty guidance and boolean pinned")
        with scheduling_lock(self.cortex):
            self._mission(mission_id, active=True)
            node = self.cortex.commit("decision", "Human guidance", text, author_role="human", author_engine="human",
                                      mission_id=mission_id if scope == "mission" else None, scope=scope,
                                      authority="human", pinned=pinned, allow_human=True)
            self.cortex.enqueue_control(mission_id, "steer", dict(node_id=node["id"], text=text, scope=scope))
            return node

    def get_mission_detail(self, mission_id):
        c = self.cortex
        mission = self._mission(mission_id)
        with c.db() as db:
            items = [c._row_to_node(r) for r in db.execute("""SELECT n.*,o.* FROM obligations o
                JOIN nodes n ON n.id=o.node_id WHERE o.mission_id=? ORDER BY n.seq""", (mission_id,))]
        return dict(mission=mission, attempts=c.list_attempts(mission_id), candidates=c.list_candidates(mission_id),
                    obligations=items, active_blockers=c.active_blockers(mission_id), controls=c.list_controls(mission_id))

    def get_artifact(self, artifact_id_or_sha):
        item = self.cortex.read_artifact(artifact_id_or_sha)
        if item and isinstance(item["content"], bytes):
            item.update(content=base64.b64encode(item["content"]).decode("ascii"), encoding="base64")
        return item

    def get_candidate_diff(self, mission_id=None, candidate_id=None):
        c = self.cortex
        if candidate_id:
            candidate = c.get_candidate(candidate_id)
            if not candidate or (mission_id and candidate["mission_id"] != mission_id):
                raise KeyError("Unknown candidate")
            mission_id = candidate["mission_id"]
        if mission_id:
            self._mission(mission_id)
        else:
            latest = c.list_missions(1)
            mission_id = latest[0]["id"] if latest else None
        candidates = c.list_candidates(mission_id) if mission_id else []
        if not candidate_id:
            ready = [x for x in candidates if x["diff_sha256"]]
            candidate = next((x for x in ready if x["state"] == "integrated"), ready[-1] if ready else None)
        if candidate:
            if not candidate["diff_sha256"]:
                raise Conflict("Candidate has not been frozen")
            diff = self.get_artifact(candidate["diff_sha256"])["content"]
            return dict(mission_id=mission_id, candidate_id=candidate["id"], snapshot_hash=candidate["snapshot_hash"],
                        diff=diff, candidates=candidates)
        git = shutil.which("git")
        diff = ""
        if git and (self.workdir / ".git").exists():
            result = ProcessSupervisor.run([git, "-c", "core.fsmonitor=false", "diff", "--no-ext-diff",
                                            "--no-textconv", "HEAD", "--", ".", ":(exclude).synapse"],
                                           cwd=self.workdir, timeout=5, max_capture_bytes=32000)
            if result.exit_code == 0:
                diff = result.stdout
        return dict(mission_id=mission_id, diff=diff, candidates=candidates, preview=True)
