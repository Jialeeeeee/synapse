# AGY × Codex 6.3 Astra Live Co-Design Dialogue (v0.3)

- **Baseline commit:** `2cfb16a` (Synapse v0.2)
- **Codex CLI model:** `gpt-6.3-astra` (`effort=high`)
- **Codex Thread ID:** `01a2b18f-3c39-7d70-88d2-8acc7a439dc3`
- **Round 1 duration:** `241.16s` (read-only audit + isolated SQLite/MockEngine probes; zero repo files modified)
- **Round 2 duration:** `119.58s` (same warm resumed thread; converged contract)
- **Runner script:** [`examples/codesign_v03_codex.py`](../examples/codesign_v03_codex.py)

---

## Round 1 — Codex 6.3 Astra Read-Only Audit Summary

Codex inspected all 10 source files at `2cfb16a` and ran isolated in-memory SQLite and `MockEngine` probes (with filesystem writes and subprocess execution disabled). Key verdict:

> *"Keep Cortex, the role/slot/playbook separation, and the two-engine architecture. Rebuild the execution guarantees before adding more intelligence."*

### Reproduced P0 Defects
1. Missing `verify_cmd` became `passed=True` + reviewer exiting 1 became `warning` → falsely reported **`converged=True`**.
2. Architect, builder, and reviewer returning partial text alongside errors → falsely reported **`converged=True`**.
3. Mission B pulling delta after Mission A created a contract → **Mission A's contract leaked into Mission B**.
4. Resolving Mission A's contract from Mission B → **cross-mission mutation succeeded**.
5. Two events exceeding the 6,000-char injection budget → **second event permanently skipped**.
6. Runner raising an exception → **mission stuck in `running` forever**.
7. 1 blocker followed by 20 warnings → **`snapshot()` reported 0 blockers** (filtered after `LIMIT 20`).
8. Both engines exhausting quota → **3 actual calls recorded as 4 turns**.

### Key Anti-Bloat Proposals from Codex
- Collapse 4 pillars into **3 unified primitives**: `Cortex Ledger`, `Mission Coordinator`, `Candidate Workspace`.
- Do **not** create companion `.md` files for tiny decisions — use content-addressed artifacts (`.synapse/artifacts/<aa>/<sha256>.md`) only for substantial evidence.
- Merge `challenges` + `obligations` into **one unified `obligations` table** with `discovered_from`.
- Separate `authority` (`human | system | agent`) from `confidence` (`hypothesis | verified`) + `pinned` + `scope`.
- Make Cognitive Pivot **progress-aware** (don't pivot when failures drop from 18 → 2).
- Keep `strategy = single | partitioned | arena` inside one `Candidate Workspace` primitive; defer desktop packaging (Tauri/pywebview) until after headless API stabilizes.
- Replace `compression_ratio` headline metric with quality & wall-clock metrics.

---

## AGY Independent Filtering & Round 2 Pushbacks

AGY accepted all 8 P0 defects and the 3-primitive consolidation, and sent 4 practical pushbacks on the resumed thread:

1. **Visibility Matrix (`interactive` vs `mission`)**: Strict `mission_id` filtering must **not** break the user's #1 primary workflow (interactive AGY CLI/Desktop ↔ interactive Codex CLI/Desktop sharing live repo checkpoints with zero manual `.md` refreshes). Requested explicit SQL predicates for interactive delta, swarm builder delta, and blind reviewer snapshot.
2. **Zero-Friction Local Auth**: Requiring users to copy/paste a bearer token when opening `http://127.0.0.1:18890` hurts UX. Proposed a per-process cookie/bootstrap token.
3. **Allowlisted Verification Profiles (`shell=False`)**: Replacing raw `shell=True` must not require manual config editing on every fresh repo — requested a small allowlisted argv registry (`python-unittest`, `pytest`, `node-test`, `npm-test`, `go-test`, `cargo-test`) plus `NOT_REQUIRED` handling for `research-creative`.
4. **Minimal `LIVE_STATE.md` Debounce + M1–M4 PR Gates**: Avoid spawning an extra daemon thread just to write a markdown projection; structure delivery into 4 reviewable PR milestones for the GitHub collaborator using Claude.

---

## Round 2 — Final Consensus Highlights

1. **Exact 3-mode Visibility Matrix confirmed** using immutable event-time metadata (`mission_id`, `scope`, `pinned`, `confidence`, `authority`). Interactive `Stop`-hook checkpoints default to `scope='repo', mission_id=NULL, confidence='hypothesis'`, preserving live interactive cross-engine sync while keeping Swarm runs clean and isolated.
2. **Codex caught a subtle cookie vulnerability in AGY's Round 2 pushback #2:** cookies on `127.0.0.1` are shared across ports (RFC 6265)! Converged design: embed the per-process random token in trusted `GET /` HTML bootstrap + `Authorization: Bearer <token>` + authenticated streaming `fetch()` SSE — **zero login UX, strong cross-port & CSRF protection**.
3. **Structured `verification_profile` registry** with explicit `shell=False` argv arrays (avoiding Windows `.cmd`/`.bat` shell wrappers) and 5 distinct outcomes (`PASS | FAIL | ERROR | SKIPPED | NOT_REQUIRED`). Only the coordinator may emit `NOT_REQUIRED`.
4. **Explicit `override` / `steer` / `cancel` semantics**: `waive_obligation` requires a human reason and preserves evidence (never fakes passing tests or reviewers); `set_binding` applies at the next attempt boundary without mutating saved roster; `steer` changes to acceptance criteria invalidate prior approvals.
5. **No daemon thread for `LIVE_STATE.md`**: opportunistic `DEBOUNCE_MS = 500` flush with unique temp file + atomic `os.replace`, forced on mission end / `Stop` / `status`.
6. **Agreed M1–M4 PR order** and 12 non-negotiable release invariants captured verbatim in [`docs/V03_SPEC.md`](V03_SPEC.md).
