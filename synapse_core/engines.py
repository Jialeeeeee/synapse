"""Cross-engine execution runtime for AGY CLI, Codex CLI, Shell, and Mock tests."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from threading import Thread, Timer
import time
from typing import Callable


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

    if not env.get("HTTP_PROXY") and not env.get("HTTPS_PROXY") and _proxy_reachable("127.0.0.1", 10808):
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
        "--mode", mode,
        "--dangerously-skip-permissions",
        "--effort", effort,
        "--add-dir", str(wd),
    ]
    if model and model.lower() not in ("default", "none", ""):
        cmd += ["--model", model]
    if session_id:
        cmd += ["--conversation", session_id]

    payload = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
    env = build_runtime_env()
    events: list[dict] = []
    stderr_chunks: list[str] = []
    timed_out = [False]
    thread_id = session_id or ""
    reply = ""
    buf = ""
    thought_buf = ""
    last_thought_emit = 0.0
    last_out_emit = 0.0
    completed = False

    proc = subprocess.Popen(
        cmd,
        cwd=wd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )

    def drain_stderr():
        try:
            for line in proc.stderr:
                stderr_chunks.append(line)
        except Exception:
            pass

    err_t = Thread(target=drain_stderr, daemon=True)
    err_t.start()
    watchdog = None
    if timeout and timeout > 0:
        def _kill():
            timed_out[0] = True
            try:
                proc.kill()
            except OSError:
                pass
        watchdog = Timer(timeout, _kill)
        watchdog.daemon = True
        watchdog.start()

    try:
        if proc.stdin:
            proc.stdin.write(payload)
            proc.stdin.close()
        for raw_line in proc.stdout:
            try:
                ev = json.loads(raw_line)
            except ValueError:
                continue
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
                    thought_buf += delta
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
        rc = proc.wait()
        err_t.join(timeout=2)
    finally:
        if watchdog:
            watchdog.cancel()

    dur = round(time.monotonic() - t0, 2)
    err = None
    if timed_out[0]:
        err = f"AGY timed out after {timeout}s"
    elif rc != 0 or not completed:
        tail = "".join(stderr_chunks).strip()[-400:]
        err = f"AGY exited {rc} (completed={completed}). {tail}".strip()
    return EngineResult(
        engine="agy",
        session_id=thread_id or None,
        reply=reply or buf,
        exit_code=-2 if timed_out[0] else rc,
        duration_sec=dur,
        prompt_chars=len(prompt),
        reply_chars=len(reply or buf),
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
    stderr_chunks: list[str] = []
    stream_errors: list[str] = []
    timed_out = [False]
    thread_id = session_id or ""
    reply = ""
    completed = False
    failed = False

    proc = subprocess.Popen(
        cmd,
        cwd=wd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )

    def drain_stderr():
        try:
            for line in proc.stderr:
                stderr_chunks.append(line)
        except Exception:
            pass

    err_t = Thread(target=drain_stderr, daemon=True)
    err_t.start()
    watchdog = None
    if timeout and timeout > 0:
        def _kill():
            timed_out[0] = True
            try:
                proc.kill()
            except OSError:
                pass
        watchdog = Timer(timeout, _kill)
        watchdog.daemon = True
        watchdog.start()

    try:
        if proc.stdin:
            proc.stdin.write(prompt)
            proc.stdin.close()
        for raw_line in proc.stdout:
            try:
                ev = json.loads(raw_line)
            except ValueError:
                continue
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
                msg = ev.get("message") or (ev.get("error") or {}).get("message") if isinstance(ev.get("error"), dict) else ev.get("message")
                if msg:
                    stream_errors.append(str(msg))
        rc = proc.wait()
        err_t.join(timeout=2)
    finally:
        if watchdog:
            watchdog.cancel()

    dur = round(time.monotonic() - t0, 2)
    err = None
    if timed_out[0]:
        err = f"Codex timed out after {timeout}s"
    elif rc != 0 or failed or not completed:
        stream_detail = " | ".join(stream_errors)[-400:]
        tail = "".join(stderr_chunks).strip()[-600:]
        parts = [f"Codex exited {rc} (completed={completed}, failed={failed})."]
        if stream_detail:
            parts.append(f"stream_error={stream_detail}")
        if tail:
            parts.append(f"stderr={tail}")
        err = " ".join(parts)
    return EngineResult(
        engine="codex",
        session_id=thread_id or None,
        reply=reply,
        exit_code=-2 if timed_out[0] else rc,
        duration_sec=dur,
        prompt_chars=len(prompt),
        reply_chars=len(reply),
        events=events,
        error=err,
        quota_exhausted=is_quota_error(err),
    )


def run_shell_verdict(command: str, workdir: Path | str, timeout: int = 120) -> EngineResult:
    """Run deterministic verification command with zero LLM tokens."""
    t0 = time.monotonic()
    wd = Path(workdir).resolve()
    env = build_runtime_env()
    try:
        proc = subprocess.run(
            command,
            cwd=wd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        out = proc.stdout or ""
        dur = round(time.monotonic() - t0, 2)
        return EngineResult(
            engine="shell",
            session_id=None,
            reply=out,
            exit_code=proc.returncode,
            duration_sec=dur,
            prompt_chars=len(command),
            reply_chars=len(out),
            events=[{"kind": "shell", "exit_code": proc.returncode}],
            error=None if proc.returncode == 0 else f"exit code {proc.returncode}",
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        return EngineResult(
            engine="shell",
            session_id=None,
            reply=out,
            exit_code=-2,
            duration_sec=round(time.monotonic() - t0, 2),
            prompt_chars=len(command),
            reply_chars=len(out),
            error=f"Shell verification timed out after {timeout}s",
        )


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
