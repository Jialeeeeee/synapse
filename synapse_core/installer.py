"""Zero-intrusion workspace initializer wiring AGY & Codex hooks + MCP servers."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tomllib

from .cortex import Cortex, _atomic_write


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return data


def _write_json(path: Path, data: dict) -> None:
    _atomic_write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


def _ensure_synapse_ignored(target_dir: Path, exclude_only: bool = False) -> str:
    if exclude_only:
        gitdir = target_dir / ".git"
        if gitdir.is_file():
            marker, _, value = gitdir.read_text(encoding="utf-8").partition(":")
            if marker != "gitdir" or not value.strip():
                raise ValueError(f"Invalid worktree pointer in {gitdir}")
            gitdir = (target_dir / value.strip()).resolve()
        common = gitdir / "commondir"
        if common.is_file():
            value = common.read_text(encoding="utf-8").strip()
            if not value:
                raise ValueError(f"Invalid commondir in {common}")
            gitdir = (gitdir / value).resolve()
        if not gitdir.is_dir():
            raise ValueError(f"--exclude-only requires a valid Git directory: {gitdir}")
        ignore_file = gitdir / "info" / "exclude"
    else:
        ignore_file = target_dir / ".gitignore"
    existing = ignore_file.read_text(encoding="utf-8") if ignore_file.is_file() else ""
    lines = [ln.strip() for ln in existing.splitlines()]
    if ".synapse/" not in lines and ".synapse" not in lines:
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        _atomic_write(ignore_file, (existing + sep + ".synapse/\n").encode())
    return str(ignore_file)


def _merge_codex_config_toml(path: Path, py_exe: str, synapse_script: str, target_dir: str) -> None:
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    tomllib.loads(existing)
    args = ["-B", synapse_script, "mcp", "--caller", "codex", "--workdir", target_dir]
    block = (
        "[mcp_servers.synapse-cortex]\n"
        f"command = {json.dumps(py_exe, ensure_ascii=False)}\n"
        f"args = {json.dumps(args, ensure_ascii=False)}\n"
        "tool_timeout_sec = 180\n"
    )
    start = end = None
    for match in re.finditer(r"(?m)^[ \t]*\[.*$", existing):
        try:
            # Exclude table-like lines inside multiline strings and arrays.
            table = tomllib.loads(match.group())
            tomllib.loads(existing[:match.start()])
        except tomllib.TOMLDecodeError:
            continue
        if start is not None:
            end = match.start()
            break
        if table == {"mcp_servers": {"synapse-cortex": {}}}:
            start = match.start()
    if start is None:
        updated = existing + ("\n" * max(0, 2 - (len(existing) - len(existing.rstrip("\n")))) if existing else "") + block
    else:
        section = existing[start:end].splitlines(keepends=True)
        while section and (not section[-1].strip() or section[-1].lstrip().startswith("#")):
            end = (end if end is not None else len(existing)) - len(section.pop())
        updated = existing[:start] + block + (existing[end:] if end is not None else "")
    tomllib.loads(updated)
    _atomic_write(path, updated.encode())


def init_workspace(
    target_dir: Path | str,
    synapse_script: Path | str,
    *,
    exclude_only: bool = False,
) -> dict:
    """Attach Synapse shared cortex hooks & MCP to target_dir without clobbering existing configs."""
    target = Path(target_dir).resolve()
    script = Path(synapse_script).resolve()
    py_exe = str(Path(sys.executable).resolve()).replace("\\", "/")
    script_posix = str(script).replace("\\", "/")
    target_posix = str(target).replace("\\", "/")

    target.mkdir(parents=True, exist_ok=True)
    # Validate all inputs before publishing the first managed file.
    agy_hooks_path = target / ".agents" / "hooks.json"
    agy_mcp_path = target / ".agents" / "mcp_config.json"
    codex_hooks_path = target / ".codex" / "hooks.json"
    agy_hooks = _read_json(agy_hooks_path)
    agy_mcp = _read_json(agy_mcp_path)
    codex_hooks = _read_json(codex_hooks_path)
    if not isinstance(agy_mcp.get("mcpServers", {}), dict) or not isinstance(codex_hooks.get("hooks", {}), dict):
        raise ValueError("Expected object-valued mcpServers and hooks")
    agy_cmd = f'"{py_exe}" -B "{script_posix}" hook agy'
    agy_hooks["synapse-brain"] = {
        "SessionStart": [{"type": "command", "command": agy_cmd, "timeout": 10}],
        "PreInvocation": [{"type": "command", "command": agy_cmd, "timeout": 10}],
        "Stop": [{"type": "command", "command": agy_cmd, "timeout": 10}],
    }

    servers = agy_mcp.setdefault("mcpServers", {})
    servers["synapse-cortex"] = {
        "command": py_exe,
        "args": ["-B", script_posix, "mcp", "--caller", "agy", "--workdir", target_posix],
    }

    hooks_map = codex_hooks.setdefault("hooks", {})
    codex_cmd = f'"{py_exe}" -B "{script_posix}" hook codex'
    for ev_name, status_msg in (
        ("SessionStart", "Synapse: inject active delta"),
        ("UserPromptSubmit", "Synapse: inject unread delta"),
        ("Stop", "Synapse: capture turn checkpoint"),
    ):
        existing_entries = []
        groups = hooks_map.get(ev_name, [])
        if not isinstance(groups, list):
            raise ValueError(f"Expected a hook group list for {ev_name}")
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
                raise ValueError(f"Invalid hook group for {ev_name}")
            entries = group.get("hooks", [])
            kept = [entry for entry in entries if not (
                isinstance(entry, dict) and entry.get("type") == "command"
                and entry.get("command") == codex_cmd
            )]
            if len(kept) == len(entries):
                existing_entries.append(group)
            elif kept:
                existing_entries.append({**group, "hooks": kept})
        existing_entries.append(
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": codex_cmd,
                        "timeout": 10,
                        "statusMessage": status_msg,
                    }
                ]
            }
        )
        hooks_map[ev_name] = existing_entries
    codex_hooks.setdefault("description", "Synapse shared delta-push cortex hooks.")
    codex_toml_path = target / ".codex" / "config.toml"
    if codex_toml_path.is_file():
        tomllib.loads(codex_toml_path.read_text(encoding="utf-8"))
    ignore_path = _ensure_synapse_ignored(target, exclude_only=exclude_only)
    cortex = Cortex(target)
    cortex.render_live_state_md(force=True)
    _write_json(agy_hooks_path, agy_hooks)
    _write_json(agy_mcp_path, agy_mcp)
    _write_json(codex_hooks_path, codex_hooks)
    _merge_codex_config_toml(codex_toml_path, py_exe, script_posix, target_posix)

    return {
        "workdir": str(target),
        "db_path": str(cortex.db_path),
        "live_state_path": str(cortex.live_state_path),
        "ignore_file": ignore_path,
        "files_written": [
            str(agy_hooks_path),
            str(agy_mcp_path),
            str(codex_hooks_path),
            str(codex_toml_path),
        ],
    }
