"""Zero-intrusion workspace initializer wiring AGY & Codex hooks + MCP servers."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys

from .cortex import Cortex


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _ensure_synapse_ignored(target_dir: Path, exclude_only: bool = False) -> str:
    if exclude_only and (target_dir / ".git" / "info").is_dir():
        ignore_file = target_dir / ".git" / "info" / "exclude"
    else:
        ignore_file = target_dir / ".gitignore"
    existing = ignore_file.read_text(encoding="utf-8") if ignore_file.is_file() else ""
    lines = [ln.strip() for ln in existing.splitlines()]
    if ".synapse/" not in lines and ".synapse" not in lines:
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        ignore_file.write_text(existing + sep + ".synapse/\n", encoding="utf-8")
    return str(ignore_file)


def _merge_codex_config_toml(path: Path, py_exe: str, synapse_script: str, target_dir: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    section_header = "[mcp_servers.synapse-cortex]"
    block = (
        f"{section_header}\n"
        f'command = "{py_exe}"\n'
        f'args = ["-B", "{synapse_script}", "mcp", "--caller", "codex", "--workdir", "{target_dir}"]\n'
        "tool_timeout_sec = 180\n"
    )
    if section_header in existing:
        pattern = r"\[mcp_servers\.synapse-cortex\].*?(?=\n\[|\Z)"
        updated = re.sub(pattern, block.rstrip(), existing, flags=re.DOTALL)
    else:
        sep = "" if not existing else ("\n" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n"))
        updated = existing + sep + block
    path.write_text(updated, encoding="utf-8")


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
    cortex = Cortex(target)
    cortex.render_live_state_md()

    ignore_path = _ensure_synapse_ignored(target, exclude_only=exclude_only)

    # 1. AGY hooks (.agents/hooks.json) — camelCase schema
    agy_hooks_path = target / ".agents" / "hooks.json"
    agy_hooks = _read_json(agy_hooks_path)
    agy_cmd = f'"{py_exe}" -B "{script_posix}" hook agy'
    agy_hooks["synapse-brain"] = {
        "SessionStart": [{"type": "command", "command": agy_cmd, "timeout": 10}],
        "PreInvocation": [{"type": "command", "command": agy_cmd, "timeout": 10}],
        "Stop": [{"type": "command", "command": agy_cmd, "timeout": 10}],
    }
    _write_json(agy_hooks_path, agy_hooks)

    # 2. AGY MCP (.agents/mcp_config.json)
    agy_mcp_path = target / ".agents" / "mcp_config.json"
    agy_mcp = _read_json(agy_mcp_path)
    servers = agy_mcp.setdefault("mcpServers", {})
    servers["synapse-cortex"] = {
        "command": py_exe,
        "args": ["-B", script_posix, "mcp", "--caller", "agy", "--workdir", target_posix],
    }
    _write_json(agy_mcp_path, agy_mcp)

    # 3. Codex hooks (.codex/hooks.json) — Codex native hook schema
    codex_hooks_path = target / ".codex" / "hooks.json"
    codex_hooks = _read_json(codex_hooks_path)
    hooks_map = codex_hooks.setdefault("hooks", {})
    codex_cmd = f'"{py_exe}" -B "{script_posix}" hook codex'
    for ev_name, status_msg in (
        ("SessionStart", "Synapse: inject active delta"),
        ("UserPromptSubmit", "Synapse: inject unread delta"),
        ("Stop", "Synapse: capture turn checkpoint"),
    ):
        existing_entries = [
            e for e in (hooks_map.get(ev_name) or [])
            if isinstance(e, dict) and "synapse" not in json.dumps(e).lower()
        ]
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
    _write_json(codex_hooks_path, codex_hooks)

    # 4. Codex MCP (.codex/config.toml)
    codex_toml_path = target / ".codex" / "config.toml"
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
