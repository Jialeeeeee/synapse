"""Cross-engine execution runtime for AGY CLI, Codex CLI, Shell, and Mock tests."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import time
from typing import Callable

from .supervisor import CancellationToken, ProcessSupervisor
from .workspace import parse_legacy_verify_cmd, run_verification


@dataclass
class EngineResult:
    engine: str
    session_id: str | None
    reply: str
    exit_code: int
    duration_sec: float
    prompt_chars: int
    reply_chars: int
    events: list[dict] = field(default_factory=list)
    error: str | None = None
    quota_exhausted: bool = False
    cancelled: bool = False


_QUOTA_PATTERNS = (
    "usage limit",
    "hit your usage limit",
    "insufficient_quota",
    "quota exceeded",
    "quota exhausted",
    "rate limit exceeded",
    "billing hard limit",
    "purchase more credits",
)


def is_quota_error(text: str | None) -> bool:
    """Return True if an engine error indicates exhausted usage quota or billing cap."""
    if not text:
        return False
    low = text.lower()
    return any(p in low for p in _QUOTA_PATTERNS)


def discover_executable(name: str) -> str | None:
    """Locate agy, codex, or git reliably on Windows (including WindowsApps & Codex runtime)."""
    key = name.lower().strip()
    override = os.environ.get(f"SYNAPSE_{key.upper()}_EXE", "").strip()
    if override and Path(override).is_file():
        return override
    on_path = shutil.which(key)
    if on_path:
        return on_path

    if sys.platform == "win32":
        if key == "agy":
            candidate = Path.home() / "AppData/Local/agy/bin/agy.exe"
            if candidate.is_file():
                return str(candidate)
        elif key == "git":
            candidates = [
                Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/native/git/cmd/git.exe",
                Path("C:/Program Files/Git/cmd/git.exe"),
                Path("C:/Program Files (x86)/Git/cmd/git.exe"),
            ]
            for c in candidates:
                if c.is_file():
                    return str(c)
        elif key == "codex":
            import winreg

            apps = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "WindowsApps"
            packages: set[str] = set()
            registrations = (
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\AppxAllUserStore\Applications"),
                (winreg.HKEY_CURRENT_USER, r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"),
            )
            for hive, reg_path in registrations:
                try:
                    with winreg.OpenKey(hive, reg_path) as reg_key:
                        for idx in range(winreg.QueryInfoKey(reg_key)[0]):
                            pkg = winreg.EnumKey(reg_key, idx)
                            if pkg.startswith("OpenAI.Codex_"):
                                packages.add(pkg)
                except OSError:
                    continue
            for pkg in sorted(packages, reverse=True):
                codex = apps / pkg / "app/resources/codex.exe"
                if codex.is_file():
                    return str(codex)
    return None


def _proxy_reachable(host: str = "127.0.0.1", port: int = 10808, timeout: float = 0.15) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def build_runtime_env(extra: dict | None = None) -> dict[str, str]:
    """Assemble clean child env with git/agy/python/node on PATH, proxy auto-detect, and hook guards."""
    env = dict(os.environ)
    path_entries: list[str] = []
    for exe_name in ("git", "agy"):
        exe = discover_executable(exe_name)
        if exe:
            path_entries.append(str(Path(exe).resolve().parent))
    path_entries.append(str(Path(sys.executable).resolve().parent))
    node_dir = Path("C:/Program Files/nodejs")
    if node_dir.is_dir():
        path_entries.append(str(node_dir))

    existing_path = env.get("PATH", "")
    merged = []
    seen = set()
    for p in path_entries + ([existing_path] if existing_path else []):
        if p and p not in seen:
            seen.add(p)
            merged.append(p)
    env["PATH"] = os.pathsep.join(merged)

    if (os.environ.get("SYNAPSE_AUTO_PROXY", "1") != "0"
            and not any(k.lower() in ("http_proxy", "https_proxy", "all_proxy") for k in env)
            and _proxy_reachable("127.0.0.1", 10808)):
        env["HTTP_PROXY"] = "http://127.0.0.1:10808"
        env["HTTPS_PROXY"] = "http://127.0.0.1:10808"
        env.setdefault("NO_PROXY", "localhost,127.0.0.1")

    env["SYNAPSE_ACTIVE"] = "1"
    env["SYNAPSE_ENVELOPE_INJECTED"] = "1"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra:
        env.update(extra)
    return env


def run_agy_turn(
    prompt: str,
    workdir: Path | str,
    *,
    session_id: str | None = None,
    effort: str = "high",
    model: str | None = None,
    mode: str = "accept-edits",
    timeout: int = 240,
    on_event: Callable[[dict], None] | None = None,
    cancel_token: CancellationToken | None = None,
    readonly: bool = False,
) -> EngineResult:
    """Execute one streaming turn on AGY CLI (`agy.exe`), resuming conversation when session_id is set."""
    t0 = time.monotonic()
    exe = discover_executable("agy")
    if not exe:
        return EngineResult(
            engine="agy",
            session_id=session_id,
            reply="",
            exit_code=-1,
            duration_sec=0.0,
            prompt_chars=len(prompt),
            reply_chars=0,
            error="agy executable not found",
        )
    wd = Path(workdir).resolve()
    cmd = [
        exe,
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--mode", "plan" if readonly else mode,
        "--effort", effort,
        "--add-dir", str(wd),
    ]
    if not readonly:
        cmd.append("--dangerously-skip-permissions")
    if model and model.lower() not in ("default", "none", ""):
        cmd += ["--model", model]
    if readonly:
        session_id = None
    if session_id:
        cmd += ["--conversation", session_id]

    payload = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
    env = build_runtime_env()
    events: list[dict] = []
    thread_id = session_id or ""
    reply = ""
    buf = ""
    thought_buf = ""
    last_thought_emit = 0.0
    last_out_emit = 0.0
    completed = False

    def receive(raw_line):
        nonlocal thread_id, reply, buf, thought_buf, last_thought_emit, last_out_emit, completed
        try:
            ev = json.loads(raw_line)
            if not isinstance(ev, dict):
                return
        except ValueError:
            return
        ev_type = ev.get("event")
        if ev_type == "init":
            cid = ev.get("conversation_id")
            if cid:
                thread_id = cid
            rec = {"kind": "session", "status": "thinking", "session_id": thread_id, "text": f"Session connected ({thread_id[:8]})"}
            events.append(rec)
            if on_event:
                on_event(rec)
        elif ev_type == "step_update":
            su = ev.get("step_update") or {}
            cid = su.get("conversation_id")
            if cid and not thread_id:
                thread_id = cid
            stype = su.get("step_type") or ""
            slow = stype.lower()
            delta = su.get("text_delta") or ""
            now_m = time.monotonic()
            if any(tok in slow for tok in ("thought", "reason", "think")) and delta:
                thought_buf = (thought_buf + delta)[-520:]
                if now_m - last_thought_emit >= 0.7:
                    last_thought_emit = now_m
                    rec = {"kind": "thinking", "status": "thinking", "text": thought_buf.strip()[-260:]}
                    events.append(rec)
                    if on_event:
                        on_event(rec)
            elif stype == "agent_response" and delta:
                buf += delta
                if now_m - last_out_emit >= 0.8:
                    last_out_emit = now_m
                    rec = {"kind": "output", "status": "acting", "text": buf.strip()[-260:]}
                    events.append(rec)
                    if on_event:
                        on_event(rec)
            elif stype and stype not in ("user_input", "agent_response"):
                rec = {"kind": "tool", "status": "acting", "step_type": stype, "step_index": su.get("step_index"), "text": f"Step #{su.get('step_index')}: {stype}"}
                events.append(rec)
                if on_event:
                    on_event(rec)
        elif ev_type == "result":
            turn = ev.get("result") or {}
            completed = turn.get("status") == "SUCCESS"
            thread_id = turn.get("conversation_id") or thread_id
            reply = turn.get("response") or buf or ""
            rec = {"kind": "done", "status": "done", "chars": len(reply), "text": f"Completed ({len(reply)} chars)"}
            events.append(rec)
            if on_event:
                on_event(rec)

    try:
        proc = ProcessSupervisor.run(cmd, cwd=wd, env=env, stdin_text=payload, timeout=timeout,
                                     cancel_token=cancel_token, on_stdout_line=receive)
    except OSError as exc:
        return EngineResult("agy", thread_id or None, "", -1, time.monotonic() - t0,
                            len(prompt), 0, events=events, error=str(exc))
    rc = proc.exit_code
    dur = round(time.monotonic() - t0, 2)
    err = None
    if proc.cancelled:
        err = "AGY cancelled"
    elif proc.timed_out:
        err = f"AGY timed out after {timeout}s"
    elif rc != 0 or not completed or not (reply or buf).strip():
        tail = proc.stderr.strip()[-400:]
        err = f"AGY exited {rc} (completed={completed}). {tail}".strip()
    return EngineResult(
        engine="agy",
        session_id=thread_id or None,
        reply="" if err else (reply or buf),
        exit_code=-2 if proc.timed_out else rc,
        cancelled=proc.cancelled,
        duration_sec=dur,
        prompt_chars=len(prompt),
        reply_chars=0 if err else len(reply or buf),
        events=events,
        error=err,
        quota_exhausted=is_quota_error(err),
    )


def run_codex_turn(
    prompt: str,
    workdir: Path | str,
    *,
    session_id: str | None = None,
    effort: str = "high",
    model: str | None = None,
    sandbox: str = "danger-full-access",
    timeout: int = 240,
    on_event: Callable[[dict], None] | None = None,
    cancel_token: CancellationToken | None = None,
    readonly: bool = False,
) -> EngineResult:
    """Execute one streaming turn on Codex CLI (`codex.exe`), distinguishing exec vs exec resume flags."""
    t0 = time.monotonic()
    exe = discover_executable("codex")
    if not exe:
        return EngineResult(
            engine="codex",
            session_id=session_id,
            reply="",
            exit_code=-1,
            duration_sec=0.0,
            prompt_chars=len(prompt),
            reply_chars=0,
            error="codex executable not found",
        )
    wd = Path(workdir).resolve()
    is_git = (wd / ".git").exists()
    chosen_model = model or os.environ.get("SYNAPSE_CODEX_MODEL", "").strip() or None

    if readonly:
        session_id, sandbox = None, "read-only"
    if session_id:
        cmd = [exe, "--ask-for-approval", "never", "exec", "resume", "--json", "--effort", effort, "-c", 'approval_policy="never"']
        if sandbox == "danger-full-access":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        if chosen_model:
            cmd += ["-m", chosen_model]
        if not is_git:
            cmd.append("--skip-git-repo-check")
        cmd += [session_id, "-"]
    else:
        cmd = [exe, "--ask-for-approval", "never", "exec", "--json", "-c", 'approval_policy="never"', "--no-subagents", "--effort", effort]
        if sandbox == "danger-full-access":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            cmd += ["-s", sandbox]
        if chosen_model:
            cmd += ["-m", chosen_model]
        if not is_git:
            cmd.append("--skip-git-repo-check")
        cmd.append("-")

    env = build_runtime_env()
    events: list[dict] = []
    stream_errors: list[str] = []
    thread_id = session_id or ""
    reply = ""
    completed = False
    failed = False

    def receive(raw_line):
        nonlocal thread_id, reply, completed, failed
        try:
            ev = json.loads(raw_line)
            if not isinstance(ev, dict):
                return
        except ValueError:
            return
        kind = ev.get("type")
        if kind == "thread.started":
            tid = ev.get("thread_id")
            if tid:
                thread_id = tid
            rec = {"kind": "session", "status": "thinking", "session_id": thread_id, "text": f"Thread connected ({thread_id[:8]})"}
            events.append(rec)
            if on_event:
                on_event(rec)
        elif kind == "item.started":
            item = ev.get("item") or {}
            itype = item.get("type")
            if itype == "command_execution":
                cmd_s = (item.get("command") or "").strip().replace("\n", " ")[:180]
                rec = {"kind": "tool", "status": "acting", "text": f"Run: {cmd_s}"}
                events.append(rec)
                if on_event:
                    on_event(rec)
            elif itype == "mcp_tool_call":
                rec = {"kind": "tool", "status": "acting", "text": f"MCP: {item.get('server', '')}.{item.get('tool', '')}"}
                events.append(rec)
                if on_event:
                    on_event(rec)
        elif kind == "item.completed":
            item = ev.get("item") or {}
            itype = item.get("type")
            if itype == "reasoning":
                r_txt = (item.get("text") or "").strip()
                if not r_txt and isinstance(item.get("summary"), list):
                    r_txt = " ".join(s.get("text", "") for s in item["summary"] if isinstance(s, dict)).strip()
                if r_txt:
                    rec = {"kind": "thinking", "status": "thinking", "text": r_txt[:300]}
                    events.append(rec)
                    if on_event:
                        on_event(rec)
            elif itype == "agent_message":
                txt = item.get("text") or ""
                if txt.strip():
                    reply = txt
                    rec = {"kind": "output", "status": "acting", "text": txt.strip()[:260]}
                    events.append(rec)
                    if on_event:
                        on_event(rec)
            elif itype == "file_change":
                paths = [c.get("path", "") for c in (item.get("changes") or []) if isinstance(c, dict)]
                rec = {"kind": "file_change", "status": "acting", "paths": paths, "text": "Modified: " + ", ".join(paths)[:220]}
                events.append(rec)
                if on_event:
                    on_event(rec)
            elif itype == "command_execution":
                rec = {"kind": "tool", "status": "acting", "exit_code": item.get("exit_code"), "text": f"Command exit {item.get('exit_code')}"}
                events.append(rec)
                if on_event:
                    on_event(rec)
        elif kind == "turn.completed":
            completed = True
        elif kind == "turn.failed":
            failed = True
            err_obj = ev.get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                stream_errors.append(str(err_obj["message"]))
            elif err_obj:
                stream_errors.append(str(err_obj))
        elif kind == "error":
            failed = True
            msg = ev.get("message") or (ev.get("error") or {}).get("message") if isinstance(ev.get("error"), dict) else ev.get("message")
            if msg:
                stream_errors.append(str(msg))

    try:
        proc = ProcessSupervisor.run(cmd, cwd=wd, env=env, stdin_text=prompt, timeout=timeout,
                                     cancel_token=cancel_token, on_stdout_line=receive)
    except OSError as exc:
        return EngineResult("codex", thread_id or None, "", -1, time.monotonic() - t0,
                            len(prompt), 0, events=events, error=str(exc))
    rc = proc.exit_code
    dur = round(time.monotonic() - t0, 2)
    err = None
    if proc.cancelled:
        err = "Codex cancelled"
    elif proc.timed_out:
        err = f"Codex timed out after {timeout}s"
    elif rc != 0 or failed or not completed or not reply.strip():
        stream_detail = " | ".join(stream_errors)[-400:]
        tail = proc.stderr.strip()[-600:]
        parts = [f"Codex exited {rc} (completed={completed}, failed={failed})."]
        if stream_detail:
            parts.append(f"stream_error={stream_detail}")
        if tail:
            parts.append(f"stderr={tail}")
        err = " ".join(parts)
    return EngineResult(
        engine="codex",
        session_id=thread_id or None,
        reply="" if err else reply,
        exit_code=-2 if proc.timed_out else rc,
        cancelled=proc.cancelled,
        duration_sec=dur,
        prompt_chars=len(prompt),
        reply_chars=0 if err else len(reply),
        events=events,
        error=err,
        quota_exhausted=is_quota_error(err),
    )


def run_shell_verdict(command: str, workdir: Path | str, timeout: int = 120, *,
                      cancel_token: CancellationToken | None = None) -> EngineResult:
    """Compatibility adapter. Never execute agent-provided command text."""
    parsed = parse_legacy_verify_cmd(command)
    if not parsed:
        return EngineResult("shell", None, "", -1, 0.0, len(command), 0,
                            error="Unsupported verification command")
    result = run_verification(*parsed, cwd=workdir, timeout=timeout, cancel_token=cancel_token)
    out = result["output"]
    passed = result["outcome"] == "PASS"
    # Legacy callers test exit_code alone, including for zero-test runs.
    code = result["exit_code"] if passed else (result["exit_code"] or -1)
    return EngineResult("shell", None, out, code, result["duration_sec"], len(command), len(out),
                        events=[{"kind": "shell", "exit_code": code, "outcome": result["outcome"]}],
                        error=None if passed else f"Verification {result['outcome']} (exit {code})",
                        cancelled=bool(cancel_token and cancel_token.is_cancelled()))


class MockEngine:
    """Programmable runner for deterministic Swarm unit tests."""

    def __init__(self, handler: Callable[[dict], EngineResult]):
        self.handler = handler
        self.calls: list[dict] = []

    def __call__(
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
        call = {
            "engine": engine,
            "role": role,
            "round_num": round_num,
            "prompt": prompt,
            "workdir": str(workdir),
            "session_id": session_id,
            "effort": effort,
            "model": model,
            "command": command,
            "on_event": on_event,
        }
        self.calls.append(call)
        return self.handler(call)
