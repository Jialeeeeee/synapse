# Synapse v0.3 — Converged Engineering Specification

> **Co-authored by AGY + Codex (`gpt-6.3-astra`, high effort)** against baseline commit `2cfb16a`.  
> See [`docs/CODEX_AGY_DIALOGUE.md`](CODEX_AGY_DIALOGUE.md) for the full 2-round CLI audit & convergence log.  
> **Runtime constraint:** **AGY CLI + Codex CLI only** (zero Claude runtime dependency; China-developer friendly). Claude may assist with implementing this repository via GitHub.

---

## 0. Architectural Thesis & Three Unified Primitives

> **Core insight:** Make the **immutable, verified candidate** the central unit of Synapse v0.3. Memory stores its evidence, reviewers independently evaluate it, routing improves it, and the control plane manages its lifecycle.

Instead of adding four sprawling subsystems, v0.3 consolidates into **three primitives**:

| Primitive | Responsibilities |
| :--- | :--- |
| **Cortex Ledger** | Evidence, unified obligations, scoped visibility, immutable history, monotonic event replay |
| **Mission Coordinator** | Scheduling, routing (failover + progress-aware Cognitive Pivot), convergence, overrides, cancellation |
| **Candidate Workspace** | Isolated builds, immutable review snapshots, allowlisted deterministic verification, Git-native integration |

**Optimization priority:** Owner runs dual **5x (\$100) subscriptions** (AGY + Codex). Primary metrics are **quality ceiling & wall-clock speed**, not token penny-pinching. Context compression exists strictly to prevent Context Rot / attention dilution.

Replace `compression_ratio` as the headline metric with:
```text
wall_clock_seconds
time_to_first_verified_candidate
first_pass_acceptance_rate
escaped_defect_rate
pivot_recovery_rate
reviewer_unique_valid_findings
```

---

## 1. Hard Bugs in v0.2 (Reproduced P0 Blockers — Fix First)

| Location (v0.2) | Actual Defect | Required v0.3 Fix |
| :--- | :--- | :--- |
| `swarm.py:884–896,925–958` | Missing verification becomes `passed=True`; reviewer error becomes `warning`; together can falsely emit `converged=True`. | Explicit verification & review outcomes. Fail closed. |
| `swarm.py:704,813,925` | Nonzero exit / engine error is ignored whenever partial reply text exists. | Require exit code 0, completed protocol, and valid structured report. |
| `cortex.py:519–547` | `mission_id` filters contracts/blockers but **not unread events** — Mission B inherits Mission A's events. | Enforce immutable event-time visibility predicates across events, recall, MCP, and snapshots. |
| `cortex.py:600–618` | Truncated delta (6,000 chars) still advances cursor to global head — unseen events permanently lost. | `prepare_delta()` / `ack_delta()`; advance cursor only through completely delivered events. |
| `cortex.py:261–269,393–408` | Any existing node (even another mission's contract) can be superseded or resolved with no kind/scope check. | Typed, scoped, conditional transitions inside an explicit SQLite transaction. |
| `swarm.py:160–205,785–825` | `WorktreePool` copies files into primary **before** checking builder success; loses deletes, renames, non-ASCII paths, and pre-existing dirty files. | Immutable candidate snapshots + Git-native validation-before-integration. |
| `engines.py:150–175,321–357`; `swarm.py:281–290` | `RoleSpec.writable=False` is advisory only; reviewers launch with builder permissions. | Enforce capability restrictions at launch and isolate review inputs. |
| `radar.py:557–605`; `swarm.py:737–738,847–859`; `engines.py:517–533` | Unauthenticated HTTP requests and architect-generated text execute through `shell=True`. | Loopback per-instance bearer auth + allowlisted `verification_profile` with `shell=False`. |
| `cortex.py:822–829` | Blockers filtered *after* `LIMIT 20` on challenges (1 blocker + 20 warnings reports 0 blockers!). | Query active blocker count independently. |
| `engines.py:196–234,374–412` | Timeout kills only immediate PID; descendant subprocesses survive and hang pipes. | Unified `ProcessSupervisor` (Windows Job Object + POSIX process group `killpg`). |
| `engines.py:108–140` | Blindly sets proxy `127.0.0.1:10808` merely because port accepts TCP. | Preserve inherited env proxy; make auto-detection explicitly opt-in. |
| `installer.py:12–56,109–112` | Malformed existing JSON silently becomes `{}`; brittle TOML regex; substring `"synapse"` deletes unrelated grouped hooks. | Reject malformed input, preserve unrelated config, atomic writes, structural idempotency. |
| `roster.py:30–55,321–350` | Dict slots bypass engine validation; LLM roles can be bound to `shell`. | Validate dict slots identically to string slots; reject `shell` for non-verify roles. |
| `hooks.py:87–92,152–165,207–221` | Nested CWDs split DBs; checkpoint hash ignores file content so repeated edits disappear. | Canonical repo root resolution + include dirty content/diff hash in checkpoint dedup. |
| `swarm.py:899–954,1025` | Reviewers run sequentially (anchoring bias); parallel durations summed instead of wall-clock. | Parallel blind review at identical snapshot hash; record true wall-clock elapsed time. |

---

## 2. Database Schema (`PRAGMA user_version` migration)

Enable `PRAGMA foreign_keys=ON` on every SQLite connection.

```sql
-- Extend nodes
ALTER TABLE nodes ADD COLUMN scope TEXT
    NOT NULL DEFAULT 'mission'
    CHECK(scope IN ('mission','repo'));

ALTER TABLE nodes ADD COLUMN authority TEXT
    NOT NULL DEFAULT 'agent'
    CHECK(authority IN ('human','system','agent'));

ALTER TABLE nodes ADD COLUMN confidence TEXT
    NOT NULL DEFAULT 'hypothesis'
    CHECK(confidence IN ('hypothesis','verified'));

ALTER TABLE nodes ADD COLUMN pinned INTEGER
    NOT NULL DEFAULT 0 CHECK(pinned IN (0,1));

ALTER TABLE nodes ADD COLUMN artifact_sha256 TEXT;
ALTER TABLE nodes ADD COLUMN discovered_from TEXT;
ALTER TABLE nodes ADD COLUMN archived_at REAL;

-- Extend events with immutable event-time visibility metadata
ALTER TABLE events ADD COLUMN mission_id TEXT;
ALTER TABLE events ADD COLUMN scope TEXT NOT NULL DEFAULT 'repo';
ALTER TABLE events ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
ALTER TABLE events ADD COLUMN confidence TEXT NOT NULL DEFAULT 'hypothesis';
ALTER TABLE events ADD COLUMN authority TEXT NOT NULL DEFAULT 'agent';

CREATE INDEX IF NOT EXISTS idx_events_mission_seq
    ON events(mission_id, seq);

-- Content-addressed substantial evidence only (.synapse/artifacts/<aa>/<sha256>.md)
CREATE TABLE IF NOT EXISTS artifacts (
    sha256 TEXT PRIMARY KEY,
    relpath TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL,
    byte_length INTEGER NOT NULL,
    created_at REAL NOT NULL
);

-- Unified obligations (merges legacy challenges + Beads-inspired discovered_from obligations)
CREATE TABLE IF NOT EXISTS obligations (
    node_id TEXT PRIMARY KEY REFERENCES nodes(id),
    mission_id TEXT NOT NULL REFERENCES missions(id),
    source TEXT NOT NULL,   -- acceptance | review | discovery | verification
    severity TEXT NOT NULL CHECK(severity IN ('blocker','warning')),
    state TEXT NOT NULL CHECK(state IN ('open','resolved','waived')),
    fingerprint TEXT NOT NULL,
    evidence_sha256 TEXT REFERENCES artifacts(sha256),
    closed_by TEXT,
    closed_at REAL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_open_obligation
    ON obligations(mission_id, fingerprint)
    WHERE state = 'open';

CREATE TABLE IF NOT EXISTS candidates (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(id),
    round INTEGER NOT NULL,
    role TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    snapshot_hash TEXT NOT NULL,
    diff_sha256 TEXT REFERENCES artifacts(sha256),
    state TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(id),
    candidate_id TEXT REFERENCES candidates(id),
    role TEXT NOT NULL,
    engine TEXT NOT NULL,
    model TEXT,
    round INTEGER NOT NULL,
    input_seq INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    failure_fingerprint TEXT,
    started_at REAL NOT NULL,
    finished_at REAL
);

CREATE TABLE IF NOT EXISTS controls (
    id TEXT PRIMARY KEY,
    mission_id TEXT NOT NULL REFERENCES missions(id),
    kind TEXT NOT NULL CHECK(kind IN ('cancel','override','steer')),
    payload TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    applied_at REAL
);
```

### Schema Rules
- Do **not** create a companion Markdown file for every small node — only externalize substantial evidence into `.synapse/artifacts/<aa>/<sha256>.md`. Write and verify artifact bytes before committing DB references.
- Backfill historical `events.mission_id` from `delta_json.mission_id`; migrate legacy missionless nodes to `scope='repo'`, `confidence='hypothesis'`.
- Preserve legacy `challenge()` / `resolve()` as thin compatibility wrappers over `obligations`.
- Never grant `authority='human'` from an agent-generated report.
- Mission-end archiving sets `archived_at` logically (no file moves or duplicate DBs); promoting a mission node to `scope='repo'` requires explicit action.

---

## 3. Visibility Matrix & Exact SQL Predicates

Interactive AGY ↔ Codex sync remains the **#1 primary workflow**. All entry points resolve the same **canonical repository root** before opening `.synapse/cortex.sqlite3` (including hooks fired from nested subdirectories).

Interactive `Stop`-hook checkpoints default to:
```json
{
  "scope": "repo",
  "mission_id": null,
  "authority": "agent",
  "confidence": "hypothesis",
  "pinned": false
}
```

| Memory Category | Interactive Session | Swarm Builder | Blind Reviewer |
| :--- | :---: | :---: | :---: |
| Repo checkpoint from another session | Yes | No | No |
| Repo hypothesis | Yes | No | No |
| Repo pinned constraint | Yes | Yes | Yes |
| Repo verified evidence | Yes | Yes | Selected evidence |
| Own mission contract | No | Yes | Yes |
| Own mission builder explanation | No | Yes | No |
| Own mission verification evidence | No | Yes | Yes |
| Previous unresolved obligations | Repo-scoped only | Yes | Yes |
| Current peer review | No | After review barrier | No |
| Other mission data | No | No | No |
| Archived nodes | Explicit history only | No | No |

### A. Interactive Delta (`agy:<id>` / `codex:<id>`)
```sql
WHERE e.seq > :last_seq
  AND e.seq <= :upper_seq
  AND e.scope = 'repo'
  AND e.mission_id IS NULL
  AND NOT (e.author_engine = :engine AND e.session_id = :session_id)
ORDER BY e.seq ASC
```

### B. Swarm Builder Delta
```sql
WHERE e.seq > :last_seq
  AND e.seq <= :upper_seq
  AND (
      (e.scope = 'mission' AND e.mission_id = :mission_id)
      OR (
          e.scope = 'repo'
          AND e.mission_id IS NULL
          AND (e.pinned = 1 OR e.confidence = 'verified')
      )
  )
  AND NOT (e.author_engine = :engine AND e.session_id = :session_id)
ORDER BY e.seq ASC
```
Mandatory contracts and open obligations are supplied by the coordinator independently of self-session exclusion.

### C. Blind Reviewer Snapshot (Clean-Room, Frozen at `:upper_seq`)
```sql
WHERE n.seq <= :upper_seq
  AND n.status = 'active'
  AND n.archived_at IS NULL
  AND (
      (
          n.scope = 'repo'
          AND n.mission_id IS NULL
          AND (n.pinned = 1 OR n.confidence = 'verified')
          AND n.kind IN ('contract', 'finding', 'decision')
      )
      OR (
          n.scope = 'mission'
          AND n.mission_id = :mission_id
          AND (
              (n.kind IN ('contract', 'decision') AND n.author_role IN ('architect', 'pm', 'human'))
              OR (n.kind = 'verdict' AND n.authority = 'system')
              OR n.kind = 'obligation'
          )
      )
  )
```
Mandatory blind-review rules:
- Include only verdicts matching the evaluated `candidate.snapshot_hash`.
- Exclude builder prose/self-justification regardless of declared kind.
- Disable live Cortex MCP access, writable tools, and prior conversational history.
- Run `creative_reviewer` and `red_team` **concurrently** on the identical immutable evidence pack; ingest reports deterministically in canonical role order after the barrier.

### Delivery Invariants (`prepare_delta` / `ack_delta`)
- Capture snapshot in an explicit read transaction (`(last_seq, upper_seq]`); never hold a SQLite transaction open during an LLM call.
- Truncate strictly at event boundaries and return `has_more=True` if events remain.
- Cursor advancement is monotonic (`MAX(existing, delivered_through_seq)`); emit explicit visibility-revocation events when trust/scope changes.
- Interactive hooks ack after stdout emission; managed Swarm turns ack after successful engine consumption.

---

## 4. Execution Invariants, Cognitive Pivot & Arena

### 4.1 Explicit Mission Lifecycle
```text
queued → planning → building → verifying → reviewing → integrating → converged
```
Any active state may transition to `cancelling`, `failed`, or `escalated`. `cancelling → cancelled`. Terminal states are immutable. Every registered mission must reach a terminal state, including unhandled coordinator exceptions and crash recovery.

### 4.2 Exact Convergence Formula
```python
converged = (
    all_required_builders_succeeded
    and all_required_verifications_passed
    and all_required_reviewers_succeeded
    and open_blocker_count == 0
    and acceptance_criteria_satisfied
    and reviewed_hash == integrated_hash
    and not cancellation_requested
)
```
Verification outcomes: `PASS | FAIL | ERROR | SKIPPED | NOT_REQUIRED` (`SKIPPED` never satisfies a required check; only the coordinator may emit `NOT_REQUIRED` when playbook sets `verification_required=False`, e.g., `research-creative`).

### 4.3 Progress-Aware Cognitive Pivot
Track per attempt:
```text
progress = { candidate_hash, failing_test_ids, open_blocker_fingerprints, passed_acceptance_ids }
```
Trigger **Cognitive Pivot** (`AGY ↔ Codex`, fresh session, inject contract + current diff + actual failures + open obligations, **exclude predecessor speculative reasoning**) when **2 consecutive unsuccessful attempts** show:
- Identical candidate content hash and failure fingerprint, **or**
- Repeated equivalent failure with zero reduction in unresolved criteria.

Do **not** pivot when failures are decreasing (e.g., 18 → 2 is real progress). Exclude infra errors, cancellation, and quota exhaustion (handled separately by quota failover). Allow max **1 automatic Cognitive Pivot per role per mission**; default `max_rounds = 4`.

### 4.4 Workspace Strategies (`single | partitioned | arena`)
All three reuse one `Candidate Workspace` primitive:
- `single`: One candidate.
- `partitioned`: Complementary frontend/backend candidates integrated together.
- `arena`: Independent AGY and Codex candidates solving the same contract in parallel worktrees. Selection priority: (1) mandatory verification, (2) acceptance coverage, (3) open blockers, (4) blind reviewer preference, (5) simplicity. **Never auto-splice** competing implementations — pick a winner or run an explicit synthesis round.

### 4.5 Process Supervision (`supervisor.py`)
Single `ProcessSupervisor` for AGY, Codex, and verification:
- **Windows:** Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, assigning suspended child before resume.
- **macOS / Linux:** `start_new_session=True`, terminate process group (`os.killpg`), grace period, then `SIGKILL`.
- Bounded stream draining, guaranteed cleanup in `finally`, idempotent cancellation token.

### 4.6 Allowlisted Verification Profiles (`shell=False`)
| Profile | Fixed argv template | Allowed targets |
| :--- | :--- | :--- |
| `python-unittest` | `[sys.executable, "-m", "unittest", "discover", "-s", DIR]` | 1 dir (default `.`) |
| `pytest` | `[sys.executable, "-m", "pytest", "-q", *PATHS]` | test files/dirs |
| `node-test` | `[NODE, "--test", *PATHS]` | test files |
| `npm-test` | `[NODE, NPM_CLI_JS, "test"]` | none |
| `go-test` | `[GO, "test", "-count=1", *PACKAGES]` | relative packages (default `./...`) |
| `cargo-test` | `[CARGO, "test", "--locked"]` | none |

Avoid executing Windows `.cmd`/`.bat` wrappers directly even with `shell=False`. Architect emits `{"verification": {"profile": "...", "targets": [...]}}` (max 32 targets, no absolute paths, traversal, option-like flags, or control chars). Reject arbitrary shell strings over HTTP.

---

## 5. Headless Control Plane API & Local Auth

Target module layout (no mandatory GUI dependency; Radar becomes an optional client):
```text
synapse_core/
  cortex.py          # storage, visibility, artifacts, obligations
  swarm.py           # single coordinator & scheduling
  engines.py         # AGY / Codex adapters (no Claude runtime)
  supervisor.py      # cross-platform process-tree lifecycle
  workspace.py       # candidate snapshots & Git-native integration
  control.py         # shared application service (CLI + MCP + REST)
  api.py             # loopback HTTP + replayable SSE transport
  radar.py           # optional web GUI client
  roster.py          # Role != ModelSlot != Playbook
  hooks.py
  installer.py
  mcp_server.py
```

### Zero-Friction Loopback Auth (No login / no copy-paste token)
- Bind strictly to `127.0.0.1` with exact `Host:port` validation.
- Generate `token = secrets.token_urlsafe(32)` per server process (do **not** use localhost cookies — RFC 6265 shares cookies across ports on the same host!).
- `GET /` injects token into trusted HTML bootstrap (`Cache-Control: no-store`, CSP `frame-ancestors 'none'`).
- All `/api/*` calls require `Authorization: Bearer <token>` (`secrets.compare_digest()`); SSE uses **authenticated streaming `fetch()`** with `Last-Event-ID` replay + 15s heartbeat + bounded subscriber queues.
- Mutating `POST` requests validate exact same-origin (`Origin` / Fetch Metadata), JSON content type, body-size limit (`413`), and idempotency keys. Render all agent-controlled text safely (no raw HTML interpolation).

### REST Endpoints
| Method | Endpoint | Contract |
| :--- | :--- | :--- |
| `POST` | `/api/run` | Validate request, persist mission immediately, return `202` `{mission_id, state, event_seq}`. |
| `GET` | `/api/missions/{id}` | Lifecycle, attempts, obligations, candidates, metrics. |
| `POST` | `/api/cancel` | Idempotent `cancelling -> cancelled` after owned processes terminate. |
| `POST` | `/api/override` | `action: "set_binding"` (next attempt boundary, leaves saved roster untouched) or `"waive_obligation"` (requires nonempty reason, preserves evidence; cannot fake passing tests or reviewers). |
| `POST` | `/api/steer` | Persist human guidance (`scope='mission'` default, `pinned: bool`); acceptance-criteria changes invalidate prior approvals. |
| `GET` | `/api/diff` | Immutable candidate diff & content hash. |
| `GET` | `/api/artifacts/{id}` | Retrieve registered content-addressed artifact only. |
| `GET` | `/api/events` | Replayable SSE (`id`, `event`, `data`, `Last-Event-ID`). |
| `GET` | `/api/roster` | Role catalog, playbooks, presets, saved roster. |
| `POST` | `/api/bindings` | Persist validated roster changes. |

Status codes: `200` (already applied/replay), `202` (queued async), `400` (invalid), `401/403` (auth/origin), `404` (unknown), `409` (invalid lifecycle transition), `413` (oversized body).

### Debounced `LIVE_STATE.md` Projection
No extra daemon thread: `DEBOUNCE_MS = 500`. Increment durable projection revision on mutations; render opportunistically when dirty and >= 500ms elapsed; force flush on mission end, interactive `Stop`, and explicit `status`. Use single-writer claim + unique temp file + atomic `os.replace`, never overwriting newer revisions.

---

## 6. Four Milestone PR Gates (for GitHub Implementation)

### M1 — Cortex Correctness & Interactive Compatibility
- **Scope:** `cortex.py`, `hooks.py`, `installer.py`, `mcp_server.py`.
- **Checklist:** `PRAGMA user_version` migration; canonical repo root; exact visibility predicates & scoped recall; `prepare_delta`/`ack_delta`; content-addressed artifacts; unified `obligations` & scoped transitions; independent blocker count; debounced `LIVE_STATE.md`; config-preserving atomic installer.
- **Merge Gate:** Interactive AGY ↔ Codex sync still works automatically. Zero mission leakage, zero dropped truncated deltas, zero invalid cross-mission transitions, zero unrelated config loss.

### M2 — Reliable Execution & Candidate Isolation
- **Scope:** `engines.py`, `supervisor.py`, `workspace.py`, verification registry, core `swarm.py`.
- **Checklist:** Cross-platform `ProcessSupervisor` (Job Object / POSIX `killpg`); allowlisted `verification_profile` (`shell=False`); fail-closed engine/reviewer outcomes; explicit mission lifecycle & exception recovery; immutable candidate snapshots & validate-before-integrate (preserving deletes/renames/staged/untracked/dirty primary); single-coordinator state ownership; opt-in proxy auto-detect; strict `roster.py` validation.
- **Merge Gate:** Zero false convergence, zero failed-candidate contamination, zero surviving owned subprocesses after cancellation.

### M3 — Adversarial Quality & Parallel Execution
- **Scope:** routing, scheduling, frozen review packs, candidate evaluation.
- **Checklist:** Parallel blind review (`creative_reviewer` + `red_team`) on identical snapshot hash & watermark; deterministic post-review ingestion barrier; progress-aware Cognitive Pivot (separate quota / infra / stagnation); `single`, `partitioned`, and opt-in `arena` strategies; default `max_rounds=4`; quality & wall-clock metrics.
- **Merge Gate:** Reviewers cannot see peer reports or builder explanations; improving attempts do not prematurely pivot; Arena never integrates an unverified winner.

### M4 — Headless Control Plane & Radar Upgrade
- **Scope:** `control.py`, `api.py`, `radar.py`, CLI & MCP dispatch adapters.
- **Checklist:** Shared `control.py` service; immediate persisted `mission_id` on dispatch; zero-friction per-process bearer auth + same-origin checks + authenticated `fetch()` SSE; `cancel`, `override`, `steer`; immutable diff & artifact endpoints; Radar detail/Diff drawer + blocker buttons + freeform role chips.
- **Merge Gate:** A fully headless client can launch, inspect, steer, override, cancel, and recover missions without importing Radar HTML.

---

## 7. Non-Negotiable Release Invariants & CI Matrix

CI matrix: `windows-latest`, `ubuntu-latest`, `macos-latest`.
Pure `MockEngine` unit tests MUST pass with **AGY, Codex, and Git absent from `PATH`** (inject workspace, clock, and process adapters). Keep real Git & process-tree tests in a separate integration suite.

1. Interactive AGY ↔ Codex synchronization survives every milestone.
2. Zero Claude runtime dependency.
3. No unverified execution reported as verified.
4. No silent loss of eligible Cortex events.
5. No cross-mission knowledge leakage.
6. No integration of failed, stale, or unreviewed candidate content.
7. No reviewer modifying the candidate under evaluation.
8. No control operation silently disappearing or rewriting history.
9. No permanently orphaned `running` mission after recovery.
10. All 15 mandatory tests from the audit pass (missing verification, partial reply + nonzero exit, reviewer timeout, concurrent cursor reads, oversized delta, cross-mission recall/resolution, 2 stagnant rounds = 1 pivot, improving failures = no pivot, parallel blind reviewers, failed candidate leaves primary untouched, cancel kills process tree, double cancel idempotent, SSE `Last-Event-ID` replay, invalid installer config preserves bytes, coordinator exception reaches terminal failure).
11. Context compression serves attention quality; headline evaluation tracks correctness and wall-clock time.
12. **Architecture freeze for v0.3:** 3 primitives, 4 PRs, 2 LLM engines. No extra orchestration framework, message broker, vector DB, or desktop packaging dependency yet.
