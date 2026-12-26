"""Zero-poll native lifecycle hooks for AGY and Codex."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from .cortex import Cortex, resolve_repo_root
from .engines import discover_executable


def _dirty_state(cwd: Path, git_exe: str | None = None) -> tuple[list[str], str]:
    exe = git_exe or discover_executable("git")
    if not exe or not cwd.is_dir():
        return [], ""

    def git(*args):
        return subprocess.run([exe, "-c", "core.quotepath=false", *args], cwd=cwd,
                              capture_output=True, check=True, timeout=2).stdout

    files = []
    digest = hashlib.sha256()
    try:
        records = iter(git("status", "--porcelain", "-z", "-uall", "--", ".", ":(exclude).synapse").split(b"\0"))
        for record in records:
            if not record:
                continue
            digest.update(record + b"\0")
            if b"R" in record[:2] or b"C" in record[:2]:
                digest.update(next(records) + b"\0")
            name = record[3:].decode("utf-8", "replace")
            if len(files) < 25:
                files.append(name)
            if record.startswith(b"??"):
                path = cwd / name
                if path.is_symlink():
                    digest.update(os.fsencode(os.readlink(path)))
                elif path.is_file():
                    with path.open("rb") as stream:
                        digest.update(hashlib.file_digest(stream, "sha256").digest())
        if files:
            for flags in ([], ["--cached"]):
                digest.update(git("diff", "--no-ext-diff", "--no-textconv", "--binary", *flags,
                                  "--", ".", ":(exclude).synapse"))
    except (OSError, subprocess.SubprocessError, StopIteration):
        pass
    return files, digest.hexdigest()


def git_dirty_files(cwd: Path, git_exe: str | None = None) -> list[str]:
    """Legacy display sample. Deduplication also covers files outside this list."""
    return _dirty_state(cwd, git_exe)[0]


def _deliver(cortex, engine, session, event):
    consumer = f"{engine}:{session}"
    pack = cortex.prepare_delta(consumer, engine=engine, exclude_own_session=session,
                                include_contracts=event == "SessionStart")
    output = "{}" if engine == "agy" else ""
    if pack["has_delta"]:
        text = pack["injected_text"]
        if engine == "agy":
            obj = {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
            if event == "PreInvocation":
                obj["terminationBehavior"] = ""
        else:
            obj = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
        output = json.dumps(obj, ensure_ascii=False)
    # The v0.2 CLI writes any nonempty return value. Emit here to flush before
    # ack, returning an empty string so it cannot print the same envelope twice.
    if sys.argv[1:3] == ["hook", engine]:
        if output:
            sys.stdout.write(output)
            sys.stdout.flush()
        output = ""
    if pack["delivered_through_seq"] > pack["from_seq"]:
        try:
            cortex.ack_delta(consumer, pack["delivered_through_seq"], engine=engine, role="interactive")
        except Exception as exc:
            print(f"Synapse hook ack failed: {type(exc).__name__}", file=sys.stderr)
    return output


def _checkpoint(cortex, engine, session, message):
    if not cortex.has_recent_commit(session):
        files, digest = _dirty_state(cortex.workdir)
        if message or files:
            cortex.commit("checkpoint", topic=f"session:{session[:8]}",
                          summary=message or f"Session touched {len(files)} file(s)",
                          author_engine=engine, session_id=session, scope="repo",
                          payload={"files": files, "dirty_hash": digest}, render_md=False)
    cortex.render_live_state_md(force=True)


def _extract_agy_transcript_tail(transcript_path: str | None) -> str:
    """Best-effort tail extraction of last assistant response from AGY transcript.jsonl."""
    if not transcript_path:
        return ""
    p = Path(transcript_path)
    if not p.is_file():
        return ""
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > 65536:
                f.seek(size - 65536)
            raw = f.read().decode("utf-8", errors="replace")
        lines = [ln for ln in raw.splitlines() if ln.strip()]
        for ln in reversed(lines[-40:]):
            try:
                obj = json.loads(ln)
            except ValueError:
                continue
            role = str(obj.get("role") or obj.get("type") or "").lower()
            if "assistant" in role or "planner_response" in role or "model" in role:
                txt = (
                    obj.get("text")
                    or obj.get("content")
                    or (obj.get("message") or {}).get("content")
                    or ""
                )
                if isinstance(txt, list):
                    txt = " ".join(str(x.get("text", "")) for x in txt if isinstance(x, dict))
                txt = str(txt).strip()
                if txt:
                    return txt[:800]
    except OSError:
        pass
    return ""


def _resolve_agy_workspace(payload: dict) -> Path:
    ws = payload.get("workspacePaths") or []
    if isinstance(ws, list) and ws and ws[0]:
        return Path(str(ws[0])).resolve()
    cwd = payload.get("cwd") or os.getcwd()
    return Path(str(cwd)).resolve()


def handle_agy_hook(raw_stdin: str) -> str:
    """Handle AGY SessionStart / PreInvocation / Stop with strict protojson output."""
    event = ""
    try:
        if os.environ.get("SYNAPSE_ENVELOPE_INJECTED") == "1":
            try:
                tmp = json.loads(raw_stdin or "{}")
                if tmp.get("hookEventName") == "Stop":
                    return json.dumps({"decision": "allow"})
            except ValueError:
                pass
            return "{}"

        payload = json.loads(raw_stdin or "{}")
        event = str(payload.get("hookEventName") or "")
        conv_id = str(payload.get("conversationId") or "agy-default")
        if event == "PreInvocation" and int(payload.get("invocationNum", 0) or 0) != 0:
            return "{}"
        cortex = Cortex(resolve_repo_root(_resolve_agy_workspace(payload)))
        if event in ("SessionStart", "PreInvocation"):
            return _deliver(cortex, "agy", conv_id, event)
        if event == "Stop":
            _checkpoint(cortex, "agy", conv_id, _extract_agy_transcript_tail(payload.get("transcriptPath")))
            return json.dumps({"decision": "allow"})
        return "{}"
    except Exception as exc:
        print(f"Synapse AGY hook skipped: {type(exc).__name__}", file=sys.stderr)
        return json.dumps({"decision": "allow"}) if event == "Stop" else "{}"


def handle_codex_hook(raw_stdin: str) -> str:
    """Handle Codex SessionStart / UserPromptSubmit / Stop with zero-token idle output."""
    try:
        if os.environ.get("SYNAPSE_ENVELOPE_INJECTED") == "1":
            return ""

        payload = json.loads(raw_stdin or "{}")
        event = str(payload.get("hook_event_name") or "")
        session_id = str(payload.get("session_id") or "codex-default")
        cortex = Cortex(resolve_repo_root(payload.get("cwd") or os.getcwd()))
        if event in ("SessionStart", "UserPromptSubmit"):
            return _deliver(cortex, "codex", session_id, event)
        if event == "Stop":
            _checkpoint(cortex, "codex", session_id, str(payload.get("last_assistant_message") or "").strip())
        return ""
    except Exception as exc:
        print(f"Synapse Codex hook skipped: {type(exc).__name__}", file=sys.stderr)
        return ""
