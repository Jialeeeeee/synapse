# CLAUDE.md — Collaborator Onboarding Guide

You are helping implement **Synapse v0.3** from the converged spec in [`docs/V03_SPEC.md`](docs/V03_SPEC.md) (co-designed by AGY and Codex `gpt-6.3-astra`; dialogue recorded in [`docs/CODEX_AGY_DIALOGUE.md`](docs/CODEX_AGY_DIALOGUE.md)).

## Hard Constraints (Do Not Violate)

1. **Zero Claude runtime dependency.** Production LLM engines in `synapse_core/` are strictly `Literal["agy", "codex"]`. Do not add Anthropic/Claude imports, CLI discovery, env vars, or model presets to Synapse's runtime.
2. **Preserve zero-external-dependency Python 3.11+ stdlib core.** Keep `synapse_core/` dependency-free (no Redis, Neo4j, FastAPI, Pydantic, vector DB, or Tauri/Electron inside v0.3).
3. **Cross-platform parity (`windows-latest`, `ubuntu-latest`, `macos-latest`).**
   - The repo owner runs on **Windows**; collaborators may run on **macOS/Linux**.
   - Never assume Windows registry paths or `taskkill` exist unconditionally — guard platform branches cleanly (`sys.platform == "win32"` vs POSIX).
   - Pure `MockEngine` tests MUST pass with `agy`, `codex`, and `git` absent from `PATH`. Put real Git and process-tree tests in a separate integration test module.
4. **Preserve interactive AGY ↔ Codex synchronization across every milestone.** That is the primary workflow (`SessionStart`, `PreInvocation(invocationNum==0)`, `UserPromptSubmit`, `Stop` hooks + SQLite WAL cursor delta push).
5. **No arbitrary `shell=True` strings over HTTP or from model output.** Follow the allowlisted `verification_profile` registry (`shell=False`) in `docs/V03_SPEC.md §3`.

## Quick Commands

```bash
# Run existing baseline test suite (12/12 tests)
python -m unittest discover -s tests -v

# Initialize hooks & MCP in a local workspace (generates machine-local .agents/, .codex/, .synapse/)
python synapse.py init .

# Launch optional Mission Control web UI
python synapse.py radar --port 18890

# View or change role-to-model roster (.synapse/roster.json)
python synapse.py bind --playbook research-creative --all-engine codex
python synapse.py bind --playbook code-delivery --all-engine auto
```

## How to Implement v0.3

Work strictly **one milestone PR at a time** following [`docs/V03_SPEC.md §6`](docs/V03_SPEC.md):

1. **M1 — Cortex Correctness & Interactive Compatibility** (`cortex.py`, `hooks.py`, `installer.py`, `mcp_server.py`)
2. **M2 — Reliable Execution & Candidate Isolation** (`engines.py`, `supervisor.py`, `workspace.py`, verification registry, core `swarm.py`)
3. **M3 — Adversarial Quality & Parallel Execution** (parallel blind review, progress-aware Cognitive Pivot, `single | partitioned | arena`, 4-round default, wall-clock/quality metrics)
4. **M4 — Headless Control Plane & Radar Upgrade** (`control.py`, `api.py`, `radar.py`, CLI/MCP dispatch adapters)

Before opening each PR, verify **all** merge-gate items in `docs/V03_SPEC.md §6` and keep the 12 release invariants in `§7` intact.
