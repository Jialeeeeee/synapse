"""Zero-poll native lifecycle hooks for AGY and Codex."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from .cortex import Cortex
from .engines import discover_executable


def git_dirty_files(cwd: Path, git_exe: str | None = None) -> list[str]:
    """Return up to 25 dirty/untracked paths relative to cwd, ignoring .synapse/."""
    exe = git_exe or discover_executable("git")
    if not exe or not cwd.exists():
        return []
    try:
        proc = subprocess.run(
            [exe, "status", "--porcelain"],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
        )
        if proc.returncode != 0:
            return []
        files: list[str] = []
        for line in proc.stdout.splitlines():
            if len(line) < 4:
                continue
            path_part = line[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            norm = path_part.replace("\\", "/")
            if norm.startswith(".synapse/") or norm == ".synapse":
                continue
            files.append(norm)
            if len(files) >= 25:
                break
        return files
    except (OSError, subprocess.SubprocessError):
        return []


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
        workdir = _resolve_agy_workspace(payload)
        cortex = Cortex(workdir)
        consumer_id = f"agy:{conv_id}"

        if event == "SessionStart":
            delta = cortex.pull_delta(
                consumer_id,
                engine="agy",
                role="interactive",
                exclude_own_session=conv_id,
                include_contracts=True,
            )
            if delta["has_delta"]:
                return json.dumps(
                    {"injectSteps": [{"systemMessage": {"systemMessage": delta["injected_text"]}}]},
                    ensure_ascii=False,
                )
            return "{}"

        if event == "PreInvocation":
            # Critical debounce: fire ONLY once per user turn, not on every tool-loop model call.
            if int(payload.get("invocationNum", 0) or 0) != 0:
                return "{}"
            delta = cortex.pull_delta(
                consumer_id,
                engine="agy",
                role="interactive",
                exclude_own_session=conv_id,
                include_contracts=False,
            )
            if delta["has_delta"]:
                return json.dumps(
                    {
                        "injectSteps": [{"systemMessage": {"systemMessage": delta["injected_text"]}}],
                        "terminationBehavior": "",
                    },
                    ensure_ascii=False,
                )
            return "{}"

        if event == "Stop":
            if not cortex.has_recent_commit(conv_id):
                snippet = _extract_agy_transcript_tail(payload.get("transcriptPath"))
                dirty = git_dirty_files(workdir)
                if snippet or dirty:
                    summary = snippet[:600] if snippet else f"Session touched {len(dirty)} file(s)"
                    cortex.commit(
                        "checkpoint",
                        topic=f"session:{conv_id[:8]}",
                        summary=summary,
                        author_engine="agy",
                        author_role="interactive",
                        session_id=conv_id,
                        payload={"files": dirty},
                    )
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
        cwd = Path(str(payload.get("cwd") or os.getcwd())).resolve()
        cortex = Cortex(cwd)
        consumer_id = f"codex:{session_id}"

        if event in ("SessionStart", "UserPromptSubmit"):
            delta = cortex.pull_delta(
                consumer_id,
                engine="codex",
                role="interactive",
                exclude_own_session=session_id,
                include_contracts=(event == "SessionStart"),
            )
            if delta["has_delta"]:
                return json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": event,
                            "additionalContext": delta["injected_text"],
                        }
                    },
                    ensure_ascii=False,
                )
            return ""

        if event == "Stop":
            if not cortex.has_recent_commit(session_id):
                last_msg = str(payload.get("last_assistant_message") or "").strip()
                dirty = git_dirty_files(cwd)
                if last_msg or dirty:
                    summary = last_msg[:800] if last_msg else f"Session touched {len(dirty)} file(s)"
                    cortex.commit(
                        "checkpoint",
                        topic=f"session:{session_id[:8]}",
                        summary=summary,
                        author_engine="codex",
                        author_role="interactive",
                        session_id=session_id,
                        payload={"files": dirty},
                    )
            return ""

        return ""
    except Exception as exc:
        print(f"Synapse Codex hook skipped: {type(exc).__name__}", file=sys.stderr)
        return ""
