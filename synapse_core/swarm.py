"""Single-owner mission scheduling, candidate evaluation and integration."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import tempfile
import threading
import time
from uuid import uuid4

from .cortex import Cortex, compact_json, sha256_text
from .engines import is_quota_error, run_agy_turn, run_codex_turn
from .roster import PLAYBOOKS, ModelSlot, load_roster, parse_model_slot, resolve_role, resolve_slot
from .supervisor import CancellationToken
from .workspace import (
    CandidateHandle, CandidateWorkspace, VERIFICATION_PROFILES, _check_path, _copy_file,
    _entry, _test_evidence, _tree_hash, _validate, parse_legacy_verify_cmd, run_verification,
)

TERMINAL = ("converged", "cancelled", "failed", "escalated")
_LOCK = threading.Lock()


@contextmanager
def scheduling_lock(cortex):
    """Serialize short lifecycle decisions across CLI, MCP and HTTP processes."""
    with _LOCK, (cortex.db_path.parent / "coordinator.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield  # closing the file releases the OS lock


def queue_mission(cortex, goal, roles, max_rounds, mission_id=None):
    """Publish the owner and queued state in the same transaction."""
    mid = mission_id or "M-" + uuid4().hex
    with scheduling_lock(cortex), cortex.db(write=True) as db:
        db.execute("""INSERT INTO missions
            (id,goal,state,round,max_rounds,roles_json,sessions_json,metrics_json,started_at)
            VALUES (?,?,'queued',0,?,?,'{}',?,?)""",
            (mid, goal, max_rounds, compact_json(roles), compact_json({"owner_pid": os.getpid()}), time.time()))
    return mid


def validate_options(workdir, goal, playbook, roles, strategy, bindings, all_engine,
                     verification_profile, verification_targets, max_rounds):
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("A goal is required")
    if type(max_rounds) is not int or not 1 <= max_rounds <= 6:
        raise ValueError("max_rounds must be between 1 and 6")
    if strategy not in ("single", "partitioned", "arena") or all_engine not in (None, "agy", "codex"):
        raise ValueError("Invalid strategy or engine")
    saved = load_roster(workdir)
    pb = saved["active_playbook"] if playbook is None else playbook
    if pb not in PLAYBOOKS:
        raise ValueError("Unknown playbook")
    if roles is None:
        roles = PLAYBOOKS[pb]["roles"]
    if not isinstance(roles, (tuple, list)) or not roles or not all(isinstance(r, str) for r in roles):
        raise ValueError("Expected a nonempty role list")
    roles = [r.strip().lower() for r in roles]
    if len(set(roles)) != len(roles):
        raise ValueError("Duplicate role")
    if bindings is not None and not isinstance(bindings, dict):
        raise ValueError("Invalid bindings")
    for role, value in (bindings or {}).items():
        if (resolve_role(role).phase == "verify") != (parse_model_slot(value).engine == "shell"):
            raise ValueError("Only tester may run deterministic verification")
    slots = {r: resolve_slot(r, bindings=bindings, all_engine=all_engine, saved_roster=saved) for r in roles}
    if verification_targets is not None and not isinstance(verification_targets, list):
        raise ValueError("Expected a list of verification targets")
    if verification_profile is not None:
        _validate(verification_profile, verification_targets or [])
    elif verification_targets:
        raise ValueError("Targets require a verification profile")
    return pb, roles, slots


def parse_role_report(text: str) -> dict:
    """Only a complete final JSON object constitutes a report."""
    raw = (text or "").strip()
    if raw.endswith("```"):
        raw = re.split(r"```(?:synapse-json|json)\s*", raw[:-3], flags=re.I)[-1]
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    invalid = {"parsed_json": False}
    if not isinstance(data, dict) or not isinstance(data.get("summary"), str) or not data["summary"].strip():
        return invalid
    for name in ("commits", "challenges", "resolutions"):
        items = data.setdefault(name, [])
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            return invalid
    for item in data["challenges"]:
        if (item.get("severity", "blocker") not in ("warning", "blocker")
                or not isinstance(item.get("claim"), str) or not item["claim"].strip()):
            return invalid
    for item in data["resolutions"]:
        if not all(isinstance(item.get(k), str) and item[k].strip() for k in ("challenge_id", "resolution")):
            return invalid
    for item in data["commits"]:
        if not isinstance(item.get("summary"), str) or not item["summary"].strip():
            return invalid
    for key in ("acceptance_ids", "passed_acceptance_ids"):
        ids = data.get(key, [])
        if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
            return invalid
    data["parsed_json"] = True
    return data


def _peer(engine):
    return "agy" if engine == "codex" else "codex"


def _invalid(result):
    return (result.exit_code != 0 or result.error or result.cancelled or result.quota_exhausted
            or getattr(result, "timed_out", False) or getattr(result, "protocol_error", False)
            or not getattr(result, "completed", True) or not getattr(result, "protocol_ok", True)
            or not getattr(result, "protocol_complete", True))


def _digest_directory(root):
    return _tree_hash({p.relative_to(root).as_posix(): _entry(p) for p in root.rglob("*")
                       if p.is_symlink() or not p.is_dir()})


@dataclass(frozen=True)
class _Job:
    role: str
    slot: ModelSlot
    path: Path
    prompt: str
    seq: int
    session: str | None = None
    consumer: str | None = None
    candidate_id: str | None = None


@dataclass(frozen=True)
class _Answer:
    job: _Job
    started: float
    finished: float
    outcome: str
    session: str | None
    reply: str
    duration: float
    error: str = ""


@dataclass
class _Candidate:
    handle: CandidateHandle
    engine: str
    snapshot: dict = field(default_factory=dict)
    built: bool = True
    verdict: dict = field(default_factory=lambda: {"outcome": "SKIPPED"})
    reports: list = field(default_factory=list)
    reviews_ok: bool = False
    accepted: bool = True
    passed_ids: set = field(default_factory=set)
    blockers: int = 0

    @property
    def digest(self):
        return self.snapshot["snapshot_hash"]

    @property
    def simplicity(self):
        return len(self.snapshot["diff_text"].splitlines())


class _Cancelled(Exception):
    pass


class SwarmOrchestrator:
    def __init__(self, cortex: Cortex, engine_runner=None, on_progress=None):
        self.cortex = cortex
        self.engine_runner = engine_runner
        self.on_progress = on_progress

    def _invoke(self, *, engine, role, round_num, prompt, workdir, session_id=None,
                effort="high", model=None, timeout=240, command=None, on_event=None, cancel_token=None):
        kwargs = dict(prompt=prompt, workdir=workdir, session_id=session_id, effort=effort,
                      model=model, timeout=timeout, on_event=on_event)
        if self.engine_runner is not None:
            return self.engine_runner(engine=engine, role=role, round_num=round_num, command=command, **kwargs)
        runner = {"agy": run_agy_turn, "codex": run_codex_turn}[engine]
        return runner(**kwargs, readonly=not resolve_role(role).writable, cancel_token=cancel_token)

    def run_mission(self, goal: str, *, roles=None, playbook=None, bindings=None, all_engine=None,
                    verify_cmd=None, max_rounds=4, use_worktrees=True, turn_timeout=240,
                    quota_failover=True, strategy: str = "single", verification_profile: str | None = None,
                    verification_targets: list[str] | None = None, cancel_token: CancellationToken | None = None,
                    mission_id: str | None = None, cognitive_pivot: bool = True, stagnation_rounds: int = 2):
        # The legacy use_worktrees flag never grants access to the primary.
        c = self.cortex
        mid = mission_id
        existing = c.get_mission(mid) if mid else None
        if existing and existing["state"] not in ("running", "queued", "cancelling"):
            raise ValueError("Mission already started or terminal")
        try:
            pb, names, slots = validate_options(c.workdir, goal, playbook, roles, strategy, bindings,
                                               all_engine, verification_profile, verification_targets, max_rounds)
        except Exception as exc:
            if existing:
                c.update_mission(mid, state="failed", finished=True, summary=str(exc))
            raise
        if not existing:
            mid = queue_mission(c, goal, names, max_rounds, mid)
        state, reason, run = "failed", "Coordinator interrupted", None
        try:
            run = _Mission(self, mid, goal, pb, names, slots, strategy, max_rounds, turn_timeout,
                           quota_failover, cognitive_pivot, stagnation_rounds, cancel_token or CancellationToken(),
                           verification_profile, verification_targets, verify_cmd)
            state, reason = run.execute()
        except _Cancelled:
            state, reason = "cancelled", "Cancellation requested"
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
        finally:
            with scheduling_lock(c):
                if run and (run.token.is_cancelled() or c.get_mission(mid)["state"] == "cancelling"):
                    state, reason = "cancelled", "Cancellation requested"
                if state == "cancelled":
                    c.update_mission(mid, state="cancelling")
                    for control in c.list_controls(mid, pending_only=True):
                        if control["kind"] == "cancel":
                            c.mark_control_applied(control["id"])
                metrics = run.metrics(state) if run else {}
                c.update_mission(mid, state=state, summary=reason, finished=True,
                                 metrics=metrics, sessions=run.sessions if run else {})
            c.emit_stream(mid, "coordinator", "system", state, "done", reason)
        result = dict(state=state, mission_id=mid, playbook=pb, goal=goal, max_rounds=max_rounds,
                      converged=state == "converged", summary=reason, metrics=metrics,
                      active_blockers=c.active_blockers(mid))
        if run:
            result.update(rounds_used=run.rnd, sessions=run.sessions, turns=run.turns,
                          resolved_bindings={k: v.to_spec() for k, v in run.slots.items()},
                          critic_engine=run.slots[run.reviewers[0]].engine if run.reviewers else None,
                          verify_cmd=run.command, verification_outcome=run.outcome,
                          test_passed=run.outcome == "PASS", failovers=run.failovers,
                          exhausted_engines=sorted(run.exhausted))
        return result


class _Mission:
    def __init__(self, orch, mid, goal, pb, names, slots, strategy, rounds, timeout,
                 failover, pivot, stagnation, token, profile, targets, command):
        self.started = time.monotonic()
        self.orch, self.c, self.mid, self.goal = orch, orch.cortex, mid, goal
        self.strategy, self.rounds, self.timeout, self.token = strategy, rounds, timeout, token
        self.failover, self.pivot, self.stagnation = failover, pivot, max(2, stagnation)
        self.required = PLAYBOOKS[pb]["verification_required"] or strategy == "arena"
        self.mock_tester = "tester" in names and orch.engine_runner is not None
        self.profile, self.targets, self.command = profile, targets or [], command
        self.slots = {r: slots[r][0] for r in names}
        self.pins = {r for r in names if slots[r][1]}
        self.planners = [r for r in names if resolve_role(r).phase == "plan"]
        self.builders = [r for r in names if resolve_role(r).phase == "build"]
        self.reviewers = sorted(r for r in names if resolve_role(r).phase == "review")
        engines = {self.slots[r].engine for r in self.builders}
        for r in self.reviewers:
            if resolve_role(r).name == "red_team" and r not in self.pins and len(engines) == 1:
                self.slots[r] = ModelSlot(_peer(next(iter(engines))))
        self.rnd = self.revision = 0
        self.sessions, self.history, self.overrides = {}, {}, {}
        self.turns, self.arena, self.failovers, self.progress = [], [], [], []
        self.pivoted, self.exhausted, self.findings = set(), set(), set()
        self.criteria, self.guidance = set(), []
        self.outcome, self.first_verified = "SKIPPED", None
        self.naive, self.transcript = 0, len(goal)
        self.previous = None

    def controls(self):
        for item in self.c.list_controls(self.mid, pending_only=True):
            data = item["payload"]
            if item["kind"] == "cancel":
                self.token.cancel()
            elif item["kind"] == "override":
                role = data["role"]
                self.slots[role] = parse_model_slot(data.get("binding") or data)
                self.overrides[role] = data
                self.sessions.pop(role, None)
                self.history.pop(role, None)
            elif item["kind"] == "steer":
                self.guidance.append(data["text"])
                self.revision += 1
                self.history.clear()
            self.c.mark_control_applied(item["id"])
        if self.token.is_cancelled() or self.c.get_mission(self.mid)["state"] == "cancelling":
            raise _Cancelled

    def phase(self, state):
        with scheduling_lock(self.c):
            self.controls()
            self.c.update_mission(self.mid, state=state, round_num=self.rnd, sessions=self.sessions)
        if self.orch.on_progress:
            self.orch.on_progress(f"[{self.mid}] {state} (round {self.rnd})")

    def stream(self, role, engine, kind, text, status="acting"):
        self.c.emit_stream(self.mid, role, engine, status, kind, text)

    def prompt(self, role, evidence):
        spec = resolve_role(role)
        charter = spec.charter.replace("shell `verify_cmd`", "verification profile")
        rules = ("Return one JSON object with nonempty summary, commits [{kind,topic,summary,files}], "
                 "challenges [{target_id,severity,claim,proof,minimal_fix}], resolutions "
                 "[{challenge_id,resolution,evidence}]. Use empty lists when applicable. ")
        if spec.phase == "plan":
            rules += (f"Specify verification: {{profile, targets}} using {list(VERIFICATION_PROFILES)}. "
                      "List acceptance_ids for mandatory criteria. ")
        if spec.phase == "review":
            rules += ("Read only. Evaluate independently. No MCP, modifications or other sessions. "
                      "Return challenges even if empty, acceptance_criteria_satisfied and passed_acceptance_ids. ")
        return f"{charter}\n{rules}\nGoal: {self.goal}\nGuidance: {compact_json(self.guidance)}\n{evidence}"

    def worker(self, job, telemetry):
        """Workers own no ledger, routing, session or score updates."""
        def notify(event):
            # Only public tool activity is streamed during a turn. In
            # particular, partial reviewer reports never cross the barrier.
            if event.get("kind") in ("tool", "file_change"):
                try:
                    telemetry.put_nowait((job.role, job.slot.engine, event["kind"], str(event.get("text", ""))))
                except Full:
                    pass  # The final report and attempt are always durable.

        start = time.time()
        try:
            result = self.orch._invoke(engine=job.slot.engine, role=job.role, round_num=self.rnd,
                                       prompt=job.prompt, workdir=job.path, session_id=job.session,
                                       model=job.slot.model, effort=job.slot.effort, timeout=self.timeout,
                                       cancel_token=self.token, on_event=notify)
        except (OSError, TimeoutError, RuntimeError) as exc:
            return _Answer(job, start, time.time(), "ERROR", None, "", time.time() - start, str(exc))
        if result.cancelled:
            outcome = "CANCELLED"
        elif result.quota_exhausted or is_quota_error(result.error):
            outcome = "QUOTA"
        elif _invalid(result):
            outcome = "ERROR"
        elif not (report := parse_role_report(result.reply))["parsed_json"]:
            outcome = "PROTOCOL_ERROR"
        elif (report.get("success", True) is not True or report.get("error")
              or report.get("cancelled") or report.get("timed_out")
              or str(report.get("outcome", "")).upper() in ("FAIL", "FAILED", "ERROR", "CANCELLED")):
            outcome = "ERROR"
        else:
            outcome = "PASS"
        return _Answer(job, start, time.time(), outcome, result.session_id, result.reply,
                       result.duration_sec, result.error or "")

    def batch(self, jobs):
        for job in jobs:
            self.stream(job.role, job.slot.engine, "thinking", f"Round {self.rnd}", "thinking")
        telemetry = Queue(maxsize=128)
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = [pool.submit(self.worker, j, telemetry) for j in jobs]
            next_check = time.monotonic() + 0.5
            while not all(f.done() for f in futures) or not telemetry.empty():
                try:
                    self.stream(*telemetry.get(timeout=0.05))
                except Empty:
                    pass
                # Another CLI/MCP process can enqueue a cancellation without
                # access to this process's token. Leave routing until the barrier.
                if time.monotonic() >= next_check:
                    if any(i["kind"] == "cancel" for i in self.c.list_controls(self.mid, pending_only=True)):
                        self.token.cancel()
                    next_check = time.monotonic() + 0.5
        # All workers have exited. Never ingest in completion order.
        return [f.result() for f in futures]

    def record(self, answer, fingerprint=None):
        job = answer.job
        if answer.outcome not in ("PASS", "NOT_REQUIRED") and not fingerprint:
            fingerprint = sha256_text(answer.outcome + answer.error)
        self.c.record_attempt(self.mid, job.role, job.slot.engine, self.rnd, job.seq, answer.outcome,
                              candidate_id=job.candidate_id, model=job.slot.model, failure_fingerprint=fingerprint,
                              started_at=answer.started, finished_at=answer.finished)
        self.turns.append(dict(role=job.role, engine=job.slot.engine, round=self.rnd, outcome=answer.outcome,
                               prompt_chars=len(job.prompt), reply_chars=len(answer.reply), duration_sec=answer.duration))
        self.naive += self.transcript + len(job.prompt)
        self.transcript += len(answer.reply)
        if answer.outcome == "PASS":
            if job.consumer:
                self.c.ack_delta(job.consumer, job.seq, engine=job.slot.engine, role=job.role)
            if answer.session and resolve_role(job.role).writable:
                self.sessions[job.role] = answer.session
        elif answer.outcome == "CANCELLED":
            self.token.cancel()
        self.stream(job.role, job.slot.engine, "done", answer.error or answer.outcome,
                    "done" if answer.outcome in ("PASS", "NOT_REQUIRED") else "error")

    def switch(self, answer):
        job = answer.job
        role, engine = job.role, job.slot.engine
        self.exhausted.add(engine)
        other = _peer(engine)
        if (not self.failover or other in self.exhausted or
                (role in self.overrides and not self.overrides[role].get("allow_failover"))):
            return False
        self.slots[role] = ModelSlot(other)
        self.sessions.pop(role, None)
        self.history.pop(role, None)
        self.failovers.append(dict(role=role, from_engine=engine, to_engine=other, round=self.rnd))
        self.c.commit("decision", f"quota-failover:{engine}->{other}", f"Quota failover for {role}",
                      mission_id=self.mid, author_engine="system", author_role="coordinator", authority="system")
        self.stream(role, other, "failover", f"{engine} -> {other}")
        return True

    def ingest(self, answer, report, *, planning=False, review=False):
        role = answer.job.role
        author = dict(mission_id=self.mid, author_engine=answer.job.slot.engine, author_role=role,
                      session_id=answer.session or self.mid)
        if not review:
            for node in report["commits"] or [{"summary": report["summary"]}]:
                kind = node.get("kind", "contract" if planning else "artifact")
                if kind not in ("contract", "decision", "finding", "artifact") or (not planning and kind == "contract"):
                    kind = "finding"
                self.c.commit(kind, node.get("topic") or role, node["summary"],
                              payload={k: node[k] for k in ("files", "evidence") if k in node},
                              artifact_body=node.get("body"), **author)
        if review:
            for item in report["resolutions"]:
                cid = item["challenge_id"]
                if cid in self.review_obligations:
                    self.c.resolve(cid, item["resolution"], evidence=item.get("evidence", ""), **author)
                    self.review_obligations.remove(cid)
        for finding in report["challenges"]:
            node = self.c.challenge(finding.get("target_id") or "general", finding.get("severity", "blocker"),
                                    finding["claim"], proof=finding.get("proof", ""),
                                    minimal_fix=finding.get("minimal_fix", ""), **author)
            self.stream(role, answer.job.slot.engine, "obligation", node["summary"])

    def delta_job(self, role, handle, slot, upper, *, planning=False, arena=False):
        consumer = f"{self.mid}:{role}:{slot.engine}"
        session = None if planning or arena else self.sessions.get(role)
        clean = role in self.pivoted or arena or role in self.overrides
        if clean:
            consumer += f":fresh:{handle.id}"
        delta = self.c.prepare_delta(consumer, engine=slot.engine, role=role, upper_seq=upper,
                                     mission_id=self.mid, include_contracts=True, exclude_own_session=session,
                                     visibility="blind_reviewer" if clean else "swarm_builder")
        evidence = delta["injected_text"]
        if self.previous and not arena:
            evidence += "\nCurrent diff:\n" + self.previous.snapshot["diff_text"]
            evidence += "\nVerification:\n" + compact_json(self.previous.verdict)
        if not planning:
            evidence += "\nOpen obligations: " + compact_json(self.obligations())
            evidence += "\nAcceptance IDs: " + compact_json(sorted(self.criteria))
        return _Job(role, slot, handle.path, self.prompt(role, evidence), delta["to_seq"], session,
                    consumer, None if planning else handle.id)

    def plan(self):
        for role in self.planners:
            while True:
                self.controls()
                h = self.ws.create_candidate(self.mid, 0, role)
                job = self.delta_job(role, h, self.slots[role], self.c.head_seq(), planning=True)
                answer, = self.batch([job])
                self.record(answer)
                self.ws.cleanup_candidate(h)
                if answer.outcome == "QUOTA" and self.switch(answer):
                    continue
                if answer.outcome != "PASS":
                    return False
                report = parse_role_report(answer.reply)
                self.ingest(answer, report, planning=True)
                self.criteria.update(report.get("acceptance_ids", []))
                if not self.profile and not self.command:
                    verify = report.get("verification") or {}
                    if verify:
                        self.profile, self.targets = verify["profile"], verify.get("targets", [])
                        _validate(self.profile, self.targets)
                    else:
                        self.command = report.get("verify_cmd")
                break
        if not self.profile and self.command:
            parsed = parse_legacy_verify_cmd(self.command)
            if parsed:
                self.profile, self.targets = parsed
        return True

    def new(self, role, engine, *, carry=True):
        h = self.ws.create_candidate(self.mid, self.rnd, role)
        if carry and self.previous:
            self.copy_changes(self.previous, h, self.previous.snapshot["changed_files"])
        self.c.record_candidate(self.mid, self.rnd, role, h.base_ref, candidate_id=h.id, state="building")
        return _Candidate(h, engine)

    @staticmethod
    def copy_changes(source, dest, files):
        for name in sorted(files, key=lambda n: -len(Path(n).parts)):
            path = _check_path(dest.path, name)
            if path.is_file() or path.is_symlink():
                path.unlink()
        for name in files:
            if name in source.snapshot["deleted_files"]:
                continue
            path = _check_path(dest.path, name)
            if path.is_dir():
                path.rmdir()
            _copy_file(_check_path(source.handle.path, name), path)

    def freeze(self, candidate, state=None):
        snap = candidate.snapshot = self.ws.snapshot_candidate(candidate.handle)
        sha = self.c.store_artifact(snap["diff_text"], "text/x-diff")["sha256"]
        self.c.update_candidate(candidate.handle.id, snapshot_hash=candidate.digest, diff_sha256=sha,
                                state=state or ("built" if candidate.built else "failed"))
        if snap["changed_files"]:
            self.stream(candidate.handle.role, candidate.engine, "file_change", ", ".join(snap["changed_files"]))

    def build(self):
        arena = self.strategy == "arena"
        split = self.strategy == "partitioned" and len(self.builders) > 1
        if arena:
            candidates = [self.new(self.builders[0], e, carry=False) for e in ("agy", "codex")]
        elif split:
            candidates = [self.new(r, self.slots[r].engine) for r in self.builders]
        else:
            candidates = [self.new(self.builders[0], self.slots[self.builders[0]].engine)]
        # A single candidate has one writer at a time. Parallel writers always
        # have independent directories, including on a quota retry.
        for role in ([None] if split else self.builders):
            self.controls()
            upper = self.c.head_seq()
            live = [x for x in candidates if x.built]
            if not live:
                break
            jobs = []
            for x in live:
                name = role or x.handle.role
                slot = self.slots[name]
                if arena and slot.engine != x.engine:
                    slot = ModelSlot(x.engine)
                jobs.append(self.delta_job(name, x.handle, slot, upper, arena=arena))
            answers = self.batch(jobs)
            for answer in answers:
                self.record(answer)
            for x, answer in zip(live, answers):
                if answer.outcome != "PASS":
                    x.built = False
                    if answer.outcome == "QUOTA" and not arena and self.switch(answer):
                        for old in candidates:
                            self.freeze(old, "discarded")
                        return self.build()
                else:
                    report = parse_role_report(answer.reply)
                    x.accepted &= all(report.get(k, True) is True for k in ("acceptance_criteria_satisfied", "passed"))
                    if not arena:
                        self.ingest(answer, report)
                    else:
                        x.blockers += sum(f.get("severity", "blocker") == "blocker" for f in report["challenges"])
        for x in candidates:
            self.freeze(x)
        if not split or not all(x.built for x in candidates):
            return candidates
        combined = self.new("partitioned", "system")
        owners = {}
        for x in candidates:
            # Compare to the round input, so a deletion of a file introduced
            # in an earlier round is also a real change.
            names = set(x.snapshot["changed_files"])
            if self.previous:
                names.update(self.previous.snapshot["changed_files"])
            for name in sorted(names):
                entry = _entry(x.handle.path / name)
                if self.previous and entry == _entry(self.previous.handle.path / name):
                    continue
                if name in owners and owners[name] != entry:
                    raise ValueError(f"Conflicting partitions: {name}")
                owners[name] = entry
                if entry is None and name not in x.snapshot["deleted_files"]:
                    _check_path(combined.handle.path, name).unlink(missing_ok=True)
                else:
                    self.copy_changes(x, combined.handle, [name])
            combined.accepted &= x.accepted
            combined.passed_ids.update(x.passed_ids)
            self.c.update_candidate(x.handle.id, state="partition")
        self.freeze(combined)
        return [combined]

    def mock_verdict(self, path):
        cmd = self.command or compact_json({"profile": self.profile, "targets": self.targets})
        res = self.orch._invoke(engine="shell", role="tester", round_num=self.rnd, prompt=cmd,
                                command=cmd, workdir=path, timeout=self.timeout, cancel_token=self.token)
        if res.cancelled:
            self.token.cancel()
        try:
            data = json.loads(res.reply)
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        output = data.get("output") or res.error or res.reply
        outcome = data.get("outcome", res.reply.strip().upper())
        if _invalid(res):
            outcome = ("FAIL" if res.exit_code > 0 and not res.error and not res.cancelled
                       and not getattr(res, "timed_out", False) else "ERROR")
        elif outcome == "NOT_REQUIRED" or not res.reply.strip() or data.get("error") or data.get("timed_out"):
            outcome = "ERROR"
        elif outcome not in ("PASS", "FAIL", "ERROR", "SKIPPED"):
            positive, _ = _test_evidence(self.profile or "python-unittest", output)
            if data.get("passed") is False:
                outcome = "FAIL"
            elif data.get("passed") is True or positive or outcome in ("OK", "PASSED"):
                outcome = "PASS"
            else:
                outcome = "ERROR"
        ids = data.get("failing_test_ids") or getattr(res, "failing_test_ids", None)
        if not ids:
            ids = _test_evidence(self.profile or "python-unittest", output)[1]
        if not ids and outcome == "FAIL":
            count = re.search(r"(\d+)\s+(?:failed|failures?)|failures=(\d+)", output, re.I)
            if count:
                ids = [f"failure-{i}" for i in range(min(10000, int(count[1] or count[2])))]
        if outcome == "PASS" and (ids or data.get("passed") is False or data.get("exit_code", 0) != 0):
            outcome = "FAIL"
        return dict(outcome=outcome, output=output, exit_code=res.exit_code,
                    failing_test_ids=ids, duration_sec=res.duration_sec)

    def verify(self, x):
        start, seq = time.time(), self.c.head_seq()
        verdict = {"outcome": "SKIPPED", "output": "No allowed verification configured"}
        if x.built:
            if self.profile or self.mock_tester or (self.command and self.orch.engine_runner is not None):
                # Generated files and test side effects must never enter the candidate.
                check = self.ws.create_candidate(self.mid, self.rnd, "tester")
                self.copy_changes(x, check, x.snapshot["changed_files"])
                if self.ws.snapshot_candidate(check)["snapshot_hash"] != x.digest:
                    raise RuntimeError("Verification input differs from candidate")
                if self.orch.engine_runner is not None:
                    verdict = self.mock_verdict(check.path)
                    if not self.profile and not self.command and verdict["outcome"] == "PASS":
                        verdict["outcome"] = "SKIPPED"
                else:
                    verdict = run_verification(self.profile, self.targets, cwd=check.path,
                                               timeout=self.timeout, cancel_token=self.token)
                self.ws.cleanup_candidate(check)
                if (verdict["outcome"] not in ("PASS", "FAIL", "ERROR", "SKIPPED")
                        or verdict.get("timed_out") or verdict.get("cancelled") or verdict.get("error")
                        or verdict.get("snapshot_hash", x.digest) != x.digest
                        or (verdict["outcome"] == "PASS" and verdict.get("exit_code") != 0)):
                    verdict["outcome"] = "ERROR"
            elif not self.required and not self.command:
                verdict = {"outcome": "NOT_REQUIRED"}
        x.verdict = verdict
        outcome = verdict["outcome"]
        if outcome == "PASS" and self.first_verified is None:
            self.first_verified = time.monotonic() - self.started
        payload = dict(verdict, snapshot_hash=x.digest, candidate_id=x.handle.id, profile=self.profile)
        self.c.commit("verdict", "verification", f"{outcome} {x.digest}", mission_id=self.mid,
                      author_role="tester", author_engine="shell", authority="system", payload=payload)
        job = _Job("tester", ModelSlot("shell"), x.handle.path, "", seq, candidate_id=x.handle.id)
        fp = sha256_text(compact_json([outcome, sorted(verdict.get("failing_test_ids", []))]))
        self.record(_Answer(job, start, time.time(), outcome, None, verdict.get("output", ""),
                            verdict.get("duration_sec", 0)), fp if outcome == "FAIL" else None)
        self.stream("tester", "shell", "verdict", outcome)

    def obligations(self, upper=None):
        with self.c.db() as db:
            return [dict(id=r["id"], claim=r["summary"], severity=r["severity"], fingerprint=r["fingerprint"])
                    for r in self.c._open_rows(db, self.mid) if upper is None or r["seq"] <= upper]

    def evidence(self, x, upper, obligations):
        delta = self.c.prepare_delta(f"blind:{x.handle.id}", engine="system", role="reviewer",
                                     mission_id=self.mid, visibility="blind_reviewer",
                                     upper_seq=upper, include_contracts=True, budget_chars=1_000_000)
        # Cortex's legacy verdict filter refers to the latest candidate. In
        # Arena that can be a sibling. Project structured contract rows at
        # the frozen watermark and attach only this candidate's verdict.
        context = delta["injected_text"]
        if self.strategy == "arena" or delta["has_more"]:
            predicate, params = self.c._visibility("blind_reviewer", self.mid)
            with self.c.db() as db:
                context = [dict(r) for r in db.execute(f"""SELECT n.id,n.kind,n.topic,n.summary FROM nodes n
                    WHERE n.seq<=? AND {predicate} AND n.kind IN ('contract','decision','finding')
                    ORDER BY n.seq""", [delta["upper_seq"], *params])]
        return compact_json(dict(upper_seq=delta["upper_seq"], context=context, obligations=obligations,
                                 acceptance_ids=sorted(self.criteria), snapshot_hash=x.digest,
                                 verification=x.verdict)) + "\nCandidate diff:\n" + x.snapshot["diff_text"]

    def review(self, candidates):
        upper = self.c.head_seq()
        obligations = self.obligations(upper)
        self.review_obligations = {o["id"] for o in obligations}
        with ExitStack() as stack:
            jobs, owners, before = [], [], {}
            for x in candidates:
                if not x.built:
                    continue
                pack = self.evidence(x, upper, obligations)
                tree = self.ws._scan(x.handle.path)
                if _tree_hash(tree) != x.digest:
                    raise RuntimeError("Review input differs from verified snapshot")
                x.reviews_ok = True
                for role in self.reviewers:
                    # No repository metadata, configured workspace MCP servers,
                    # peer output or conversational history in the review room.
                    room = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="synapse-review-"))).resolve()
                    for name in tree:
                        if not {".agents", ".codex", ".gemini"}.intersection(p.lower() for p in Path(name).parts):
                            _copy_file(_check_path(x.handle.path, name), room / name)
                    before[room] = _digest_directory(room)
                    jobs.append(_Job(role, self.slots[role], room, self.prompt(role, pack), upper,
                                     candidate_id=x.handle.id))
                    owners.append(x)
            if not jobs:
                return
            answers = self.batch(jobs)
            for x, answer in zip(owners, answers):
                job = answer.job
                if _digest_directory(job.path) != before[job.path]:
                    answer = replace(answer, outcome="ERROR", error="Reviewer modified read-only files")
                self.record(answer)
                if answer.outcome == "QUOTA" and self.switch(answer):
                    self.controls()
                    retry = _Job(job.role, self.slots[job.role], job.path, job.prompt, upper,
                                 candidate_id=x.handle.id)
                    answer, = self.batch([retry])
                    if _digest_directory(job.path) != before[job.path]:
                        answer = replace(answer, outcome="ERROR", error="Reviewer modified read-only files")
                    self.record(answer)
                if answer.outcome != "PASS":
                    x.reviews_ok = False
                    continue
                report = parse_role_report(answer.reply)
                x.reports.append((answer, report))
                for finding in report["challenges"]:
                    self.findings.add(self.c._fingerprint({"target_id": finding.get("target_id") or "general",
                                                          "severity": finding.get("severity", "blocker")},
                                                         finding["claim"]))
                x.accepted &= all(report.get(k, True) is True for k in
                                  ("acceptance_criteria_satisfied", "approved", "passed"))
                x.accepted &= str(report.get("verdict", "")).lower() not in ("fail", "reject", "rejected", "error")
                x.passed_ids.update(report.get("passed_acceptance_ids", []))
                x.blockers += sum(f.get("severity", "blocker") == "blocker" for f in report["challenges"])
            for x in candidates:
                if x.built and self.ws.snapshot_candidate(x.handle)["snapshot_hash"] != x.digest:
                    raise RuntimeError("Reviewed snapshot changed")
                x.accepted &= self.criteria <= x.passed_ids

    def verified(self, x):
        return x.verdict["outcome"] == "PASS" or (not self.required and x.verdict["outcome"] == "NOT_REQUIRED")

    def rank(self, candidates):
        def key(x):
            return (not self.verified(x), not x.accepted, not x.reviews_ok, x.blockers, x.simplicity, x.engine)
        best = min(candidates, key=key)
        if self.strategy == "arena":
            for rank, x in enumerate(sorted(candidates, key=key), 1):
                self.arena.append(dict(candidate_id=x.handle.id, role=x.handle.role, engine=x.engine,
                                       round=self.rnd, snapshot_hash=x.digest, verification_outcome=x.verdict["outcome"],
                                       blockers=x.blockers, simplicity=x.simplicity, reviews_ok=x.reviews_ok,
                                       acceptance_criteria_satisfied=x.accepted, rank=rank, winner=False,
                                       reviews={a.job.role: r for a, r in x.reports}))
        return best

    def track(self, x, blockers):
        verdict = x.verdict
        ids = sorted(set(verdict.get("failing_test_ids", [])))
        fingerprints = sorted(o["fingerprint"] for o in blockers)
        fingerprint = sha256_text(compact_json([verdict["outcome"], ids, fingerprints, x.accepted,
                                                sorted(x.passed_ids), sorted(self.criteria - x.passed_ids)]))
        point = dict(round=self.rnd, candidate_hash=x.digest, failing_test_ids=ids,
                     open_blocker_fingerprints=fingerprints, passed_acceptance_ids=sorted(x.passed_ids),
                     failure_fingerprint=fingerprint)
        self.progress.append(point)
        if (not self.pivot or self.strategy == "arena" or not x.reviews_ok or not x.built
                or verdict["outcome"] not in ("FAIL", "PASS", "NOT_REQUIRED")):
            self.history.clear()
            return
        for role in self.builders:
            override = self.overrides.get(role, {})
            if role in self.pivoted or ((role in self.pins or override) and not override.get("allow_pivot")):
                continue
            # A reduction in any unresolved set breaks stagnation, even if
            # another check has started failing in the meantime.
            counts = (len(ids) or int(verdict["outcome"] == "FAIL"), len(fingerprints),
                      len(self.criteria - x.passed_ids), int(not x.accepted), -len(x.passed_ids))
            identity = (x.digest, fingerprint)
            last, previous, streak = self.history.get(role, (None, None, 0))
            stagnant = identity == previous or (last and all(n >= old for n, old in zip(counts, last)))
            streak = streak + 1 if stagnant else 1
            self.history[role] = (counts, identity, streak)
            other = _peer(self.slots[role].engine)
            if streak >= self.stagnation and self.rnd < self.rounds and other not in self.exhausted:
                self.pivoted.add(role)
                self.slots[role] = ModelSlot(other)
                self.sessions.pop(role, None)
                self.stream(role, other, "pivot", f"Fresh session after {streak} stagnant attempts: {fingerprint}")

    def execute(self):
        self.phase("planning")
        if not self.builders or not self.reviewers:
            return "failed", "A builder and independent reviewer are required"
        self.ws = CandidateWorkspace(self.c.workdir)
        try:
            if not self.plan():
                return "failed", "Planning attempt failed"
            for self.rnd in range(1, self.rounds + 1):
                self.phase("building")
                revision = self.revision
                candidates = self.build()
                if not any(x.built for x in candidates) or (
                        self.strategy != "arena" and not all(x.built for x in candidates)):
                    return "failed", "Required builder failed"
                self.phase("verifying")
                for x in candidates:
                    self.controls()
                    self.verify(x)
                self.phase("reviewing")
                self.review(candidates)
                best = self.rank(candidates)
                self.outcome = best.verdict["outcome"]
                self.controls()
                # Losing candidates retain reports in the scorecard. They
                # cannot resolve or create obligations for the winning tree.
                if self.strategy != "arena" or (best.accepted and not best.blockers and best.reviews_ok):
                    for answer, report in best.reports:
                        self.ingest(answer, report, review=True)
                for x in candidates:
                    self.c.update_candidate(x.handle.id, state="reviewed" if x.reviews_ok else "failed")
                with scheduling_lock(self.c):
                    self.controls()
                    blockers = self.c.active_blockers(self.mid)
                    if (best.built and self.verified(best) and best.reviews_ok and best.accepted
                            and not best.blockers and not blockers and self.revision == revision):
                        self.c.update_mission(self.mid, state="integrating")
                        if self.token.is_cancelled():
                            raise _Cancelled
                        published = self.ws.integrate_candidate(best.handle,
                                                               expected_primary_hash=best.snapshot["primary_hash"])
                        if not published["integrated"] or published["integrated_hash"] != best.digest:
                            raise RuntimeError("Integration hash mismatch")
                        self.c.update_candidate(best.handle.id, state="integrated")
                        for row in self.arena:
                            row["winner"] = row["candidate_id"] == best.handle.id
                        return "converged", f"Integrated {best.digest} in round {self.rnd}"
                if not any(x.reviews_ok for x in candidates) or self.outcome in ("ERROR", "SKIPPED"):
                    return "failed", f"Review or verification unavailable ({self.outcome})"
                if revision == self.revision:
                    self.track(best, blockers)
                self.previous = best
                for x in candidates:
                    if x is not best:
                        self.ws.cleanup_candidate(x.handle)
            return "escalated", "Round budget exhausted with unresolved criteria"
        finally:
            self.ws.cleanup_all()

    def metrics(self, state):
        elapsed = time.monotonic() - self.started
        chars = sum(t["prompt_chars"] for t in self.turns)
        llm = sum(t["engine"] != "shell" for t in self.turns)
        return dict(rounds_used=self.rnd, turns_count=len(self.turns), llm_turns=llm,
                    zero_token_turns=len(self.turns) - llm, wall_clock_seconds=elapsed,
                    total_duration_sec=sum(t["duration_sec"] for t in self.turns),
                    time_to_first_verified_candidate=self.first_verified,
                    first_pass_acceptance_rate=float(state == "converged" and self.rnd == 1),
                    pivots_count=len(self.pivoted), failovers_count=len(self.failovers),
                    pivot_recovery_rate=float(state == "converged") if self.pivoted else None,
                    reviewer_unique_valid_findings=len(self.findings), actual_prompt_chars=chars,
                    naive_full_transcript_chars=self.naive, compression_ratio=chars / self.naive if self.naive else 1,
                    strategy=self.strategy, arena=self.arena, progress=self.progress, verification_outcome=self.outcome)
