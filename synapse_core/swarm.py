"""Decoupled, contract-first multi-role Swarm orchestrator (Role != ModelSlot != Playbook)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Callable

from .cortex import Cortex, estimate_tokens
from .engines import (
    EngineResult,
    build_runtime_env,
    discover_executable,
    is_quota_error,
    run_agy_turn,
    run_codex_turn,
    run_shell_verdict,
)
from .hooks import git_dirty_files
from .roster import (
    DEFAULT_ROLES,
    PLAYBOOKS,
    ModelSlot,
    RoleSpec,
    load_roster,
    resolve_role,
    resolve_slot,
)


def parse_role_report(text: str) -> dict:
    """Extract trailing structured ```synapse-json or ```json block; fall back gracefully."""
    raw = (text or "").strip()
    parsed = None

    for pattern in (
        r"```synapse-json\s*(\{.*?\})\s*```",
        r"```json\s*(\{.*?\})\s*```",
    ):
        matches = re.findall(pattern, raw, flags=re.DOTALL | re.IGNORECASE)
        for candidate in reversed(matches):
            try:
                obj = json.loads(candidate)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except ValueError:
                continue
        if parsed is not None:
            break

    if parsed is None and raw.startswith("{") and raw.endswith("}"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            pass

    if parsed is None:
        return {
            "summary": raw[:600] if raw else "(empty response)",
            "verify_cmd": None,
            "commits": [],
            "challenges": [],
            "resolutions": [],
            "parsed_json": False,
        }

    return {
        "summary": str(parsed.get("summary") or raw[:400]).strip(),
        "verify_cmd": str(parsed["verify_cmd"]).strip() if parsed.get("verify_cmd") else None,
        "commits": [c for c in (parsed.get("commits") or []) if isinstance(c, dict)],
        "challenges": [c for c in (parsed.get("challenges") or []) if isinstance(c, dict)],
        "resolutions": [r for r in (parsed.get("resolutions") or []) if isinstance(r, dict)],
        "parsed_json": True,
    }


def _git_status_fingerprint(workdir: Path, git_exe: str | None) -> str:
    if not git_exe:
        return ""
    try:
        proc = subprocess.run(
            [git_exe, "status", "--porcelain"],
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
        )
        lines = [ln for ln in proc.stdout.splitlines() if ".synapse" not in ln]
        return hashlib.sha256("\n".join(sorted(lines)).encode("utf-8")).hexdigest()
    except (OSError, subprocess.SubprocessError):
        return ""


def _capture_diff_preview(workdir: Path, git_exe: str | None, max_chars: int = 12000) -> str:
    """Capture git diff + previews of untracked non-.synapse files for read-only review."""
    chunks: list[str] = []
    dirty = git_dirty_files(workdir, git_exe)
    if git_exe and (workdir / ".git").exists():
        try:
            proc = subprocess.run(
                [git_exe, "diff", "--no-color"],
                cwd=workdir,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            if proc.stdout.strip():
                chunks.append("[git diff]\n" + proc.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass

    if dirty:
        chunks.append("[dirty/untracked files: " + ", ".join(dirty) + "]")
        for rel in dirty[:10]:
            fp = (workdir / rel).resolve()
            if not fp.is_file() or not str(fp).startswith(str(workdir.resolve())):
                continue
            if fp.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".sqlite3", ".db", ".pyc"):
                continue
            try:
                content = fp.read_text(encoding="utf-8", errors="replace")
                if len(content) > 4000:
                    content = content[:4000] + "\n...<truncated>"
                chunks.append(f"--- FILE: {rel} ---\n{content}")
            except OSError:
                continue

    combined = "\n\n".join(chunks)
    if len(combined) > max_chars:
        combined = combined[:max_chars] + "\n\n[...diff preview truncated]"
    return combined or "(no file changes detected)"


class WorktreePool:
    """On-demand ephemeral git worktrees ONLY when >1 writable roles run concurrently."""

    def __init__(self, primary_workdir: Path, mission_id: str, git_exe: str | None):
        self.primary = primary_workdir.resolve()
        self.mission_id = mission_id
        self.git_exe = git_exe
        self.base_dir = self.primary / ".synapse" / "worktrees"
        self.active: dict[str, Path] = {}

    def available(self) -> bool:
        return bool(self.git_exe and (self.primary / ".git").exists())

    def create(self, role: str) -> Path:
        wt_path = self.base_dir / f"{self.mission_id}-{role}"
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        if wt_path.exists():
            self.remove_one(wt_path)
        proc = subprocess.run(
            [self.git_exe, "worktree", "add", "--detach", str(wt_path), "HEAD"],
            cwd=self.primary,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=build_runtime_env(),
            timeout=15,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git worktree add failed for {role}: {proc.stdout}")
        self.active[role] = wt_path
        return wt_path

    def collect_changes(self) -> tuple[dict[str, list[str]], list[dict]]:
        changed_by_role: dict[str, list[str]] = {}
        file_writers: dict[str, list[tuple[str, str]]] = {}
        conflicts: list[dict] = []

        for role, wt in self.active.items():
            files = git_dirty_files(wt, self.git_exe)
            changed_by_role[role] = files
            for rel in files:
                src = wt / rel
                if not src.is_file():
                    continue
                digest = hashlib.sha256(src.read_bytes()).hexdigest()
                file_writers.setdefault(rel, []).append((role, digest))

        for rel, writers in file_writers.items():
            if len({d for _, d in writers}) > 1:
                conflicts.append({"file": rel, "roles": [r for r, _ in writers]})
                continue
            src = self.active[writers[0][0]] / rel
            dst = self.primary / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

        return changed_by_role, conflicts

    def remove_one(self, wt_path: Path) -> None:
        if self.git_exe and (self.primary / ".git").exists():
            subprocess.run(
                [self.git_exe, "worktree", "remove", "--force", str(wt_path)],
                cwd=self.primary,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)

    def cleanup(self) -> None:
        for role in list(self.active.keys()):
            self.remove_one(self.active.pop(role))


class SwarmOrchestrator:
    """Runs model-neutral, contract-first, delta-fed multi-role Swarm missions."""

    def __init__(
        self,
        cortex: Cortex,
        engine_runner: Callable[..., EngineResult] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ):
        self.cortex = cortex
        self.engine_runner = engine_runner
        self.on_progress = on_progress
        self.git_exe = discover_executable("git")

    def _emit(self, msg: str) -> None:
        if self.on_progress:
            try:
                self.on_progress(msg)
            except Exception:
                pass

    def _peer_llm_engine(self, eng: str) -> str | None:
        if eng == "codex":
            return "agy"
        if eng == "agy":
            return "codex"
        return None

    def _invoke(
        self,
        *,
        engine: str,
        role: str,
        round_num: int,
        prompt: str,
        workdir: Path,
        session_id: str | None = None,
        effort: str = "high",
        model: str | None = None,
        timeout: int = 240,
        command: str | None = None,
        on_event: Callable[[dict], None] | None = None,
    ) -> EngineResult:
        if self.engine_runner is not None:
            return self.engine_runner(
                engine=engine,
                role=role,
                round_num=round_num,
                prompt=prompt,
                workdir=workdir,
                session_id=session_id,
                effort=effort,
                model=model,
                timeout=timeout,
                command=command,
                on_event=on_event,
            )
        if engine == "shell":
            return run_shell_verdict(command or "", workdir, timeout=min(timeout, 120))
        if engine == "agy":
            return run_agy_turn(
                prompt, workdir, session_id=session_id, effort=effort, model=model, timeout=timeout, on_event=on_event
            )
        if engine == "codex":
            return run_codex_turn(
                prompt, workdir, session_id=session_id, effort=effort, model=model, timeout=timeout, on_event=on_event
            )
        raise ValueError(f"Unsupported engine: {engine}")

    def _build_prompt(
        self,
        *,
        role: str,
        charter: str,
        goal: str,
        delta_text: str,
        round_num: int,
        extra_context: str = "",
        is_resume: bool = False,
    ) -> str:
        schema_hint = (
            "End your response with ONE fenced block:\n"
            "```synapse-json\n"
            "{\n"
            '  "summary": "1-2 sentence outcome",\n'
            '  "verify_cmd": "deterministic shell test command (architect only, else omit/null)",\n'
            '  "commits": [{"kind": "contract|finding|decision|artifact", "topic": "short-topic", "summary": "concise fact", "files": ["path"], "supersedes": []}],\n'
            '  "challenges": [{"target_id": "A-0002", "severity": "blocker|warning", "claim": "specific defect", "proof": "line/evidence", "minimal_fix": "minimal fix"}],\n'
            '  "resolutions": [{"challenge_id": "X-0005", "resolution": "how fixed", "evidence": "test/diff proof"}]\n'
            "}\n"
            "```"
        )
        parts: list[str] = []
        if not is_resume:
            parts.append(f"[ROLE: {role.upper()}]\n{charter}")
            parts.append(f"[MISSION GOAL]\n{goal}")
        else:
            parts.append(
                f"[ROUND {round_num} DELTA UPDATE — role={role.upper()}] "
                "Address only the open blockers/failures below. Keep changes minimal."
            )
        if delta_text:
            parts.append(delta_text)
        if extra_context:
            parts.append(extra_context)
        parts.append("[OUTPUT CONTRACT]\n" + schema_hint)
        return "\n\n".join(parts)

    def _ingest_report(
        self,
        report: dict,
        *,
        engine: str,
        role: str,
        session_id: str,
        mission_id: str,
        default_kind: str,
        auto_files: list[str] | None = None,
        allow_challenges: bool = False,
        allow_resolutions: bool = False,
    ) -> list[str]:
        committed_ids: list[str] = []
        valid_commit_kinds = {"contract", "finding", "decision", "artifact"}

        if allow_resolutions:
            for res in report.get("resolutions", []):
                cid = str(res.get("challenge_id") or "").strip()
                desc = str(res.get("resolution") or "").strip()
                if cid and desc:
                    try:
                        self.cortex.resolve(
                            cid,
                            desc,
                            evidence=str(res.get("evidence") or ""),
                            author_engine=engine,
                            author_role=role,
                            session_id=session_id,
                            mission_id=mission_id,
                        )
                        committed_ids.append(f"resolved:{cid}")
                    except ValueError:
                        pass

        commits = report.get("commits", [])
        for c in commits:
            k = str(c.get("kind") or default_kind).strip().lower()
            if k not in valid_commit_kinds:
                k = default_kind
            topic = str(c.get("topic") or f"{role}-output").strip()
            summary = str(c.get("summary") or report.get("summary") or "").strip()
            if not summary:
                continue
            payload = {}
            c_files = c.get("files") if isinstance(c.get("files"), list) else []
            merged_files = sorted({str(f) for f in (c_files + (auto_files or [])) if f})
            if merged_files:
                payload["files"] = merged_files
            if k == "contract" and report.get("verify_cmd"):
                payload["verify_cmd"] = report["verify_cmd"]
            supersedes = c.get("supersedes") if isinstance(c.get("supersedes"), list) else []
            node = self.cortex.commit(
                k,
                topic=topic,
                summary=summary,
                author_engine=engine,
                author_role=role,
                session_id=session_id,
                payload=payload,
                supersedes=supersedes,
                mission_id=mission_id,
            )
            committed_ids.append(node["id"])

        if not commits and default_kind in valid_commit_kinds and not allow_challenges:
            payload = {}
            if auto_files:
                payload["files"] = sorted(set(auto_files))
            if default_kind == "contract" and report.get("verify_cmd"):
                payload["verify_cmd"] = report["verify_cmd"]
            node = self.cortex.commit(
                default_kind,
                topic=f"{role}-summary",
                summary=report.get("summary") or f"{role} completed",
                author_engine=engine,
                author_role=role,
                session_id=session_id,
                payload=payload,
                mission_id=mission_id,
            )
            committed_ids.append(node["id"])

        if allow_challenges:
            for ch in report.get("challenges", []):
                sev = str(ch.get("severity") or "warning").strip().lower()
                if sev not in ("blocker", "warning"):
                    sev = "warning"
                claim = str(ch.get("claim") or "").strip()
                if not claim:
                    continue
                node = self.cortex.challenge(
                    target_id=str(ch.get("target_id") or "diff"),
                    severity=sev,
                    claim=claim,
                    proof=str(ch.get("proof") or ""),
                    minimal_fix=str(ch.get("minimal_fix") or ""),
                    author_engine=engine,
                    author_role=role,
                    session_id=session_id,
                    mission_id=mission_id,
                )
                committed_ids.append(node["id"])

        return committed_ids

    def _plan_default_kind(self, spec: RoleSpec) -> str:
        if spec.name == "scout":
            return "finding"
        if spec.name == "pm":
            return "decision"
        return "contract"

    def run_mission(
        self,
        goal: str,
        *,
        roles: tuple[str, ...] | list[str] | None = None,
        playbook: str | None = None,
        bindings: dict[str, str | dict | ModelSlot] | None = None,
        all_engine: str | None = None,
        verify_cmd: str | None = None,
        max_rounds: int = 2,
        use_worktrees: bool = True,
        turn_timeout: int = 240,
        quota_failover: bool = True,
    ) -> dict:
        saved_roster = load_roster(self.cortex.workdir)
        chosen_playbook = playbook or saved_roster.get("active_playbook") or "code-delivery"
        if chosen_playbook not in PLAYBOOKS:
            raise ValueError(f"Unknown playbook {chosen_playbook!r}; valid: {list(PLAYBOOKS)}")

        raw_roles = list(roles) if roles is not None else list(PLAYBOOKS[chosen_playbook]["roles"])
        role_entries: list[tuple[str, RoleSpec]] = []
        for r in raw_roles:
            key = r.strip().lower()
            if not key:
                continue
            spec = resolve_role(key)
            role_entries.append((key, spec))

        if not role_entries:
            raise ValueError("Mission requires at least one role")

        # Resolve ModelSlot per role (Role != Model!)
        resolved_slots: dict[str, ModelSlot] = {}
        pinned_flags: dict[str, bool] = {}
        for role_key, spec in role_entries:
            slot, pinned = resolve_slot(
                role_key,
                bindings=bindings,
                all_engine=all_engine,
                saved_roster=saved_roster,
            )
            resolved_slots[role_key] = slot
            pinned_flags[role_key] = pinned

        # Optional engine diversity fallback ONLY for unpinned red_team/critic roles
        build_engines = {
            resolved_slots[rk].engine
            for rk, sp in role_entries
            if sp.phase == "build" and resolved_slots[rk].engine in ("agy", "codex")
        }
        for role_key, spec in role_entries:
            if spec.name == "red_team" and not pinned_flags[role_key]:
                if build_engines == {"codex"}:
                    resolved_slots[role_key] = ModelSlot("agy", None, spec.default_slot.effort)
                elif build_engines == {"agy"}:
                    resolved_slots[role_key] = ModelSlot("codex", None, spec.default_slot.effort)

        max_rounds = max(1, min(int(max_rounds), 6))
        role_keys = [rk for rk, _ in role_entries]
        mission = self.cortex.create_mission(goal, role_keys, max_rounds)
        mid = mission["id"]
        sessions: dict[str, str] = {}
        role_engine_sessions: dict[tuple[str, str], str] = {}
        exhausted_engines: set[str] = set()
        failovers: list[dict] = []
        turns_log: list[dict] = []
        actual_prompt_chars = 0
        raw_transcript_chars = len(goal)
        naive_full_transcript_chars = 0
        discovered_verify_cmd = verify_cmd

        review_roles = [rk for rk, sp in role_entries if sp.phase == "review"]
        primary_critic_engine = (
            resolved_slots[review_roles[0]].engine if review_roles else None
        )

        self._emit(
            f"[{mid}] Mission started (playbook={chosen_playbook}, roles={role_keys}, "
            f"bindings={ {k: v.to_spec() for k, v in resolved_slots.items()} })"
        )

        def record_turn(
            role_name: str,
            round_num: int,
            res: EngineResult,
            committed: list[str],
            *,
            save_session: bool = True,
        ) -> None:
            nonlocal actual_prompt_chars, raw_transcript_chars, naive_full_transcript_chars
            if res.engine != "shell":
                actual_prompt_chars += res.prompt_chars
                naive_full_transcript_chars += raw_transcript_chars
            raw_transcript_chars += res.reply_chars
            turns_log.append(
                {
                    "role": role_name,
                    "engine": res.engine,
                    "model": resolved_slots[role_name].model if role_name in resolved_slots else None,
                    "round": round_num,
                    "session_id": res.session_id,
                    "exit_code": res.exit_code,
                    "duration_sec": res.duration_sec,
                    "prompt_chars": res.prompt_chars,
                    "reply_chars": res.reply_chars,
                    "est_prompt_tokens": estimate_tokens("x" * res.prompt_chars) if res.prompt_chars else 0,
                    "committed": committed,
                    "error": res.error,
                    "quota_exhausted": bool(res.quota_exhausted),
                }
            )
            if save_session and res.session_id:
                sessions[role_name] = res.session_id
                role_engine_sessions[(role_name, res.engine)] = res.session_id

        def _make_stream_cb(role_name: str, eng: str, model_name: str | None) -> Callable[[dict], None]:
            def _cb(ev: dict) -> None:
                kind = str(ev.get("kind") or "step")
                status = str(ev.get("status") or ("thinking" if kind in ("thinking", "session") else "acting"))
                text = str(ev.get("text") or ev.get("step_type") or kind)
                self.cortex.emit_stream(mid, role_name, eng, status, kind, text, model=model_name)
            return _cb

        def _run_llm_role(
            *,
            role_key: str,
            spec: RoleSpec,
            round_num: int,
            target_dir: Path,
            include_contracts_on_fresh: bool = False,
            extra_context: str = "",
        ) -> tuple[str, EngineResult]:
            slot = resolved_slots[role_key]
            active_engine = slot.engine
            active_model = slot.model

            if quota_failover and active_engine in exhausted_engines:
                alt = self._peer_llm_engine(active_engine)
                if alt and alt not in exhausted_engines:
                    active_engine = alt
                    active_model = None

            prior_sid = role_engine_sessions.get((role_key, active_engine))
            consumer = f"swarm:{mid}:{role_key}:{active_engine}"
            delta = self.cortex.pull_delta(
                consumer,
                engine=active_engine,
                role=role_key,
                exclude_own_session=prior_sid,
                include_contracts=(include_contracts_on_fresh or not prior_sid),
                mission_id=mid,
            )
            prompt = self._build_prompt(
                role=role_key,
                charter=spec.charter,
                goal=goal,
                delta_text=delta["injected_text"],
                round_num=round_num,
                extra_context=extra_context,
                is_resume=bool(prior_sid),
            )
            self.cortex.emit_stream(
                mid, role_key, active_engine, "thinking", "start",
                f"Round {round_num}: starting {spec.label} ({active_engine}{':' + active_model if active_model else ''})",
                model=active_model,
            )
            self._emit(
                f"[{mid}] {'Phase 0' if round_num == 0 else f'Round {round_num}'}: "
                f"{role_key} ({active_engine}, resume={bool(prior_sid)}) ..."
            )
            res = self._invoke(
                engine=active_engine,
                role=role_key,
                round_num=round_num,
                prompt=prompt,
                workdir=target_dir,
                session_id=prior_sid,
                effort=slot.effort,
                model=active_model,
                timeout=turn_timeout,
                on_event=_make_stream_cb(role_key, active_engine, active_model),
            )

            hit_quota = (res.quota_exhausted or is_quota_error(res.error)) and not res.reply.strip()
            if hit_quota and quota_failover:
                exhausted_engines.add(active_engine)
                record_turn(role_key, round_num, res, [], save_session=False)
                alt = self._peer_llm_engine(active_engine)
                if alt and alt not in exhausted_engines:
                    self.cortex.commit(
                        "decision",
                        topic=f"quota-failover:{active_engine}->{alt}",
                        summary=(
                            f"{active_engine} hit usage limit on role '{role_key}'; "
                            f"auto-failing over to isolated {alt} session with Cortex state intact."
                        ),
                        author_engine="synapse",
                        author_role="router",
                        session_id=f"swarm:{mid}:router",
                        mission_id=mid,
                    )
                    self.cortex.emit_stream(
                        mid, role_key, alt, "thinking", "failover",
                        f"Quota hit on {active_engine}; hot-swapped to isolated {alt} session.",
                    )
                    failovers.append(
                        {
                            "round": round_num,
                            "role": role_key,
                            "from_engine": active_engine,
                            "to_engine": alt,
                            "reason": (res.error or "")[:240],
                        }
                    )
                    self._emit(f"[{mid}] QUOTA FAILOVER on {role_key}: {active_engine} -> {alt}")
                    alt_consumer = f"swarm:{mid}:{role_key}:{alt}"
                    alt_delta = self.cortex.pull_delta(
                        alt_consumer,
                        engine=alt,
                        role=role_key,
                        include_contracts=True,
                        mission_id=mid,
                    )
                    alt_prompt = self._build_prompt(
                        role=role_key,
                        charter=spec.charter,
                        goal=goal,
                        delta_text=alt_delta["injected_text"],
                        round_num=round_num,
                        extra_context=extra_context,
                        is_resume=False,
                    )
                    res = self._invoke(
                        engine=alt,
                        role=role_key,
                        round_num=round_num,
                        prompt=alt_prompt,
                        workdir=target_dir,
                        session_id=None,
                        effort=slot.effort,
                        model=None,
                        timeout=turn_timeout,
                        on_event=_make_stream_cb(role_key, alt, None),
                    )
                    return alt, res

            return active_engine, res

        # --- Phase 0: Plan roles (pm, scout, architect) ---
        plan_entries = [(rk, sp) for rk, sp in role_entries if sp.phase == "plan"]
        for role_key, spec in plan_entries:
            used_engine, res = _run_llm_role(
                role_key=role_key,
                spec=spec,
                round_num=0,
                target_dir=self.cortex.workdir,
                include_contracts_on_fresh=(spec.name in ("architect", "pm")),
            )
            consumer = f"swarm:{mid}:{role_key}:{used_engine}"
            if res.error and not res.reply.strip():
                self.cortex.emit_stream(mid, role_key, used_engine, "error", "error", res.error[:260])
                self.cortex.commit(
                    "decision",
                    topic=f"{role_key}-error",
                    summary=f"{role_key} failed: {res.error}",
                    author_engine=used_engine,
                    author_role=role_key,
                    session_id=res.session_id or consumer,
                    mission_id=mid,
                )
                record_turn(role_key, 0, res, [], save_session=False)
                metrics = self._compute_metrics(0, turns_log, actual_prompt_chars, naive_full_transcript_chars, len(failovers))
                self.cortex.update_mission(
                    mid, state="failed", round_num=0, sessions=sessions, metrics=metrics,
                    summary=f"{role_key} error: {res.error}", finished=True,
                )
                return {
                    "mission_id": mid,
                    "playbook": chosen_playbook,
                    "state": "failed",
                    "converged": False,
                    "rounds_used": 0,
                    "error": res.error,
                    "resolved_bindings": {k: v.to_spec() for k, v in resolved_slots.items()},
                    "turns": turns_log,
                    "metrics": metrics,
                    "failovers": failovers,
                    "exhausted_engines": sorted(exhausted_engines),
                    "active_blockers": self.cortex.active_blockers(mid),
                }

            report = parse_role_report(res.reply)
            if spec.name == "architect" and not discovered_verify_cmd and report.get("verify_cmd"):
                discovered_verify_cmd = report["verify_cmd"]
            committed = self._ingest_report(
                report,
                engine=used_engine,
                role=role_key,
                session_id=res.session_id or consumer,
                mission_id=mid,
                default_kind=self._plan_default_kind(spec),
            )
            self.cortex.emit_stream(
                mid, role_key, used_engine, "done", "done",
                f"{report['summary'][:240]} -> {committed}",
            )
            record_turn(role_key, 0, res, committed)
            self._emit(f"[{mid}] {role_key} ({used_engine}) done ({res.duration_sec}s) -> {committed}")

        # --- Phase 1..K: Build -> Verify (0-token shell) -> Review ---
        build_entries = [(rk, sp) for rk, sp in role_entries if sp.phase == "build"]
        verify_entries = [(rk, sp) for rk, sp in role_entries if sp.phase == "verify"]
        review_entries = [(rk, sp) for rk, sp in role_entries if sp.phase == "review"]

        final_state = "escalated"
        rounds_used = 0
        last_verdict_passed = not bool(verify_entries)

        for rnd in range(1, max_rounds + 1):
            rounds_used = rnd
            self.cortex.update_mission(mid, round_num=rnd, sessions=sessions)

            # Build roles
            if build_entries:
                parallel_wt = use_worktrees and len(build_entries) > 1
                wt_pool = WorktreePool(self.cortex.workdir, mid, self.git_exe) if parallel_wt else None
                use_pool = bool(wt_pool and wt_pool.available())

                def _run_builder(entry: tuple[str, RoleSpec]) -> tuple[str, str, EngineResult, Path]:
                    rk, sp = entry
                    target_dir = wt_pool.create(rk) if use_pool else self.cortex.workdir
                    used_eng, b_res = _run_llm_role(
                        role_key=rk,
                        spec=sp,
                        round_num=rnd,
                        target_dir=target_dir,
                        include_contracts_on_fresh=(rnd == 1),
                    )
                    return rk, used_eng, b_res, target_dir

                try:
                    results: list[tuple[str, str, EngineResult, Path]] = []
                    if use_pool:
                        with ThreadPoolExecutor(max_workers=len(build_entries)) as pool:
                            futs = [pool.submit(_run_builder, entry) for entry in build_entries]
                            for fut in as_completed(futs):
                                results.append(fut.result())
                        changed_map, conflicts = wt_pool.collect_changes()
                        for conf in conflicts:
                            self.cortex.challenge(
                                target_id=conf["file"],
                                severity="blocker",
                                claim=f"Parallel worktree conflict on {conf['file']} between {conf['roles']}",
                                minimal_fix="Reconcile changes into a single consistent file.",
                                author_engine="swarm",
                                author_role="worktree-pool",
                                session_id=f"swarm:{mid}:wt",
                                mission_id=mid,
                            )
                    else:
                        for entry in build_entries:
                            results.append(_run_builder(entry))
                        changed_map = {
                            rk: git_dirty_files(self.cortex.workdir, self.git_exe) for rk, _ in build_entries
                        }

                    for rk, used_eng, b_res, _ in results:
                        consumer = f"swarm:{mid}:{rk}:{used_eng}"
                        if b_res.error and not b_res.reply.strip():
                            self.cortex.emit_stream(mid, rk, used_eng, "error", "error", b_res.error[:260])
                            record_turn(rk, rnd, b_res, [], save_session=False)
                            self.cortex.challenge(
                                target_id=rk,
                                severity="blocker",
                                claim=f"Builder {rk} failed: {b_res.error}",
                                author_engine=used_eng,
                                author_role=rk,
                                session_id=b_res.session_id or consumer,
                                mission_id=mid,
                            )
                            continue
                        report = parse_role_report(b_res.reply)
                        committed = self._ingest_report(
                            report,
                            engine=used_eng,
                            role=rk,
                            session_id=b_res.session_id or consumer,
                            mission_id=mid,
                            default_kind="artifact",
                            auto_files=changed_map.get(rk, []),
                        )
                        self.cortex.emit_stream(
                            mid, rk, used_eng, "done", "done",
                            f"{report['summary'][:240]} -> {committed}",
                        )
                        record_turn(rk, rnd, b_res, committed)
                        self._emit(f"[{mid}] {rk} ({used_eng}) r{rnd} done ({b_res.duration_sec}s) -> {committed}")
                finally:
                    if use_pool and wt_pool:
                        wt_pool.cleanup()

            # Verify roles (deterministic shell, 0 LLM tokens)
            for v_key, _ in verify_entries:
                if discovered_verify_cmd:
                    self.cortex.emit_stream(mid, v_key, "shell", "acting", "tool", f"Running: {discovered_verify_cmd}")
                    self._emit(f"[{mid}] Round {rnd}: {v_key} (shell) `{discovered_verify_cmd}` ...")
                    t_res = self._invoke(
                        engine="shell",
                        role=v_key,
                        round_num=rnd,
                        prompt=discovered_verify_cmd,
                        workdir=self.cortex.workdir,
                        timeout=turn_timeout,
                        command=discovered_verify_cmd,
                    )
                    passed = t_res.exit_code == 0
                    last_verdict_passed = passed
                    tail = t_res.reply.strip()[-1200:]
                    summary = f"{'PASS' if passed else 'FAIL'} (exit {t_res.exit_code}): {discovered_verify_cmd}"
                    v_node = self.cortex.commit(
                        "verdict",
                        topic=f"test:r{rnd}",
                        summary=summary,
                        author_engine="shell",
                        author_role=v_key,
                        session_id=f"swarm:{mid}:{v_key}",
                        payload={
                            "passed": passed,
                            "exit_code": t_res.exit_code,
                            "verify_cmd": discovered_verify_cmd,
                            "output": tail,
                        },
                        mission_id=mid,
                    )
                    self.cortex.emit_stream(
                        mid, v_key, "shell", "done" if passed else "error", "verdict", summary
                    )
                    record_turn(v_key, rnd, t_res, [v_node["id"]])
                    self._emit(f"[{mid}] {v_key} r{rnd}: {'PASS' if passed else 'FAIL'} ({t_res.duration_sec}s)")
                else:
                    last_verdict_passed = True
                    v_node = self.cortex.commit(
                        "verdict",
                        topic=f"test:r{rnd}",
                        summary="SKIPPED (no verify_cmd provided)",
                        author_engine="shell",
                        author_role=v_key,
                        session_id=f"swarm:{mid}:{v_key}",
                        payload={"passed": True, "exit_code": 0, "skipped": True},
                        mission_id=mid,
                    )
                    self.cortex.emit_stream(mid, v_key, "shell", "done", "verdict", "SKIPPED (no verify_cmd)")
                    self._emit(f"[{mid}] {v_key} r{rnd}: skipped (no verify_cmd)")

            # Review roles (creative_reviewer, red_team / critic) — read-only
            if review_entries:
                diff_preview = _capture_diff_preview(self.cortex.workdir, self.git_exe)
                for r_key, r_spec in review_entries:
                    fp_before = _git_status_fingerprint(self.cortex.workdir, self.git_exe)
                    used_rev_eng, c_res = _run_llm_role(
                        role_key=r_key,
                        spec=r_spec,
                        round_num=rnd,
                        target_dir=self.cortex.workdir,
                        include_contracts_on_fresh=(rnd == 1),
                        extra_context=f"[CURRENT WORKSPACE DIFF & FILES — READ-ONLY REVIEW]\n{diff_preview}",
                    )
                    consumer = f"swarm:{mid}:{r_key}:{used_rev_eng}"
                    fp_after = _git_status_fingerprint(self.cortex.workdir, self.git_exe)
                    if fp_before and fp_after and fp_before != fp_after:
                        self.cortex.commit(
                            "decision",
                            topic="reviewer-readonly-violation",
                            summary=f"Warning: working tree changed during read-only {r_key} turn.",
                            author_engine=used_rev_eng,
                            author_role=r_key,
                            session_id=c_res.session_id or consumer,
                            mission_id=mid,
                        )

                    if c_res.error and not c_res.reply.strip():
                        self.cortex.emit_stream(mid, r_key, used_rev_eng, "error", "error", c_res.error[:260])
                        record_turn(r_key, rnd, c_res, [], save_session=False)
                        self.cortex.challenge(
                            target_id=r_key,
                            severity="warning",
                            claim=f"Reviewer {r_key} errored: {c_res.error}",
                            author_engine=used_rev_eng,
                            author_role=r_key,
                            session_id=c_res.session_id or consumer,
                            mission_id=mid,
                        )
                    else:
                        report = parse_role_report(c_res.reply)
                        committed = self._ingest_report(
                            report,
                            engine=used_rev_eng,
                            role=r_key,
                            session_id=c_res.session_id or consumer,
                            mission_id=mid,
                            default_kind="decision",
                            allow_challenges=True,
                            allow_resolutions=True,
                        )
                        self.cortex.emit_stream(
                            mid, r_key, used_rev_eng, "done", "done",
                            f"{report['summary'][:240]} -> {committed}",
                        )
                        record_turn(r_key, rnd, c_res, committed)
                        self._emit(f"[{mid}] {r_key} ({used_rev_eng}) r{rnd} done ({c_res.duration_sec}s) -> {committed}")

            open_blockers = self.cortex.active_blockers(mid)
            if last_verdict_passed and not open_blockers:
                final_state = "converged"
                self._emit(f"[{mid}] CONVERGED in round {rnd}!")
                break
            if rnd < max_rounds:
                self._emit(
                    f"[{mid}] Round {rnd} not converged (test_pass={last_verdict_passed}, blockers={len(open_blockers)}); looping..."
                )

        open_blockers = self.cortex.active_blockers(mid)
        metrics = self._compute_metrics(rounds_used, turns_log, actual_prompt_chars, naive_full_transcript_chars, len(failovers))
        summary_text = (
            f"{final_state.upper()} in {rounds_used}/{max_rounds} round(s); "
            f"test_pass={last_verdict_passed}; open_blockers={len(open_blockers)}"
            + (f"; failovers={len(failovers)}" if failovers else "")
        )
        self.cortex.update_mission(
            mid,
            state=final_state,
            round_num=rounds_used,
            sessions=sessions,
            metrics=metrics,
            summary=summary_text,
            finished=True,
        )
        return {
            "mission_id": mid,
            "playbook": chosen_playbook,
            "goal": goal,
            "state": final_state,
            "converged": final_state == "converged",
            "rounds_used": rounds_used,
            "max_rounds": max_rounds,
            "critic_engine": primary_critic_engine,
            "resolved_bindings": {k: v.to_spec() for k, v in resolved_slots.items()},
            "verify_cmd": discovered_verify_cmd,
            "test_passed": last_verdict_passed,
            "sessions": sessions,
            "turns": turns_log,
            "metrics": metrics,
            "failovers": failovers,
            "exhausted_engines": sorted(exhausted_engines),
            "active_blockers": open_blockers,
            "summary": summary_text,
        }

    def _compute_metrics(
        self,
        rounds_used: int,
        turns_log: list[dict],
        actual_prompt_chars: int,
        naive_full_transcript_chars: int,
        failovers_count: int = 0,
    ) -> dict:
        ratio = (
            round(actual_prompt_chars / naive_full_transcript_chars, 3)
            if naive_full_transcript_chars > 0
            else 1.0
        )
        return {
            "rounds_used": rounds_used,
            "turns_count": len(turns_log),
            "llm_turns": sum(1 for t in turns_log if t["engine"] != "shell"),
            "zero_token_turns": sum(1 for t in turns_log if t["engine"] == "shell"),
            "failovers_count": failovers_count,
            "actual_prompt_chars": actual_prompt_chars,
            "naive_full_transcript_chars": naive_full_transcript_chars,
            "compression_ratio": ratio,
            "total_duration_sec": round(sum(t["duration_sec"] for t in turns_log), 2),
        }
