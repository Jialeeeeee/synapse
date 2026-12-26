"""Event-sourced, superseding shared memory graph backed by SQLite WAL + FTS5."""
from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

KIND_PREFIXES = {
    "contract": "C",
    "finding": "F",
    "decision": "D",
    "artifact": "A",
    "challenge": "X",
    "verdict": "V",
    "checkpoint": "K",
    "obligation": "O",
}

VALID_KINDS = tuple(KIND_PREFIXES.keys())
VALID_SEVERITIES = ("blocker", "warning")


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def compact_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def lexical_tokens(text: str) -> str:
    """Lowercase ASCII identifiers + CJK bigrams for dependency-free FTS5."""
    if not text:
        return ""
    tokens: list[str] = re.findall(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*", text.lower())
    for seg in re.findall(r"[\u3400-\u9fff]+", text):
        if len(seg) == 1:
            tokens.append(seg)
        else:
            tokens.extend(seg[i : i + 2] for i in range(len(seg) - 1))
    return " ".join(tokens)


def estimate_tokens(text: str) -> int:
    """Rough conservative token estimate for EN/CJK mixed context."""
    if not text:
        return 0
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    other = len(text) - cjk
    return cjk + max(1, (other + 3) // 4) if other > 0 else cjk


DEBOUNCE_MS = 500


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with tmp.open("xb") as stream:
            stream.write(content)
        if path.is_file():
            tmp.chmod(path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def resolve_repo_root(path: Path | str) -> Path:
    override = os.environ.get("SYNAPSE_REPO_ROOT")
    if override and Path(override).is_dir():
        return Path(override).resolve()
    root = Path(path).resolve()
    for parent in (root, *root.parents):
        if (parent / ".synapse").exists() or (parent / ".git").exists():
            return parent
    return root


class Cortex:
    """Shared delta-push state graph for AGY, Codex, and Swarm roles."""

    def __init__(self, workdir: Path | str, db_path: Path | str | None = None):
        self.workdir = resolve_repo_root(workdir) if db_path is None else Path(workdir).resolve()
        self.synapse_dir = self.workdir / ".synapse"
        self.db_path = Path(db_path).resolve() if db_path else self.synapse_dir / "cortex.sqlite3"
        self.live_state_path = self.db_path.parent / "LIVE_STATE.md"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def db(self, *, write=False, initializing=False, projection=False):
        conn = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            if initializing:
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            if conn.total_changes and not projection:
                conn.execute("UPDATE projection SET revision=revision+1")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.db(write=True, initializing=True) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > 3:
                raise ValueError(f"Unsupported Cortex schema version {version}")
            if version == 3:
                return
            # executescript would implicitly commit the migration in Python 3.11.
            base = """
                CREATE TABLE IF NOT EXISTS nodes (
                    id TEXT PRIMARY KEY,
                    seq INTEGER NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    superseded_by TEXT,
                    author_engine TEXT NOT NULL,
                    author_role TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    mission_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_nodes_status_kind ON nodes(status, kind);
                CREATE INDEX IF NOT EXISTS idx_nodes_mission ON nodes(mission_id);
                CREATE INDEX IF NOT EXISTS idx_nodes_session_kind ON nodes(session_id, kind, status);

                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    author_engine TEXT NOT NULL,
                    author_role TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    delta_json TEXT NOT NULL,
                    ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_session_ts ON events(session_id, ts);

                CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
                    id UNINDEXED, tokens, tokenize='unicode61'
                );

                CREATE TABLE IF NOT EXISTS cursors (
                    consumer_id TEXT PRIMARY KEY,
                    engine TEXT NOT NULL,
                    role TEXT NOT NULL,
                    last_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS missions (
                    id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    state TEXT NOT NULL,
                    round INTEGER NOT NULL,
                    max_rounds INTEGER NOT NULL,
                    roles_json TEXT NOT NULL,
                    sessions_json TEXT NOT NULL,
                    metrics_json TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    summary TEXT
                );

                CREATE TABLE IF NOT EXISTS role_stream (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    model TEXT,
                    status TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_role_stream_mission ON role_stream(mission_id, id);
            """
            for sql in base.split(";"):
                if sql.strip():
                    conn.execute(sql)
            for sql in (
                "ALTER TABLE nodes ADD COLUMN scope TEXT NOT NULL DEFAULT 'mission' CHECK(scope IN ('mission','repo'))",
                "ALTER TABLE nodes ADD COLUMN authority TEXT NOT NULL DEFAULT 'agent' CHECK(authority IN ('human','system','agent'))",
                "ALTER TABLE nodes ADD COLUMN confidence TEXT NOT NULL DEFAULT 'hypothesis' CHECK(confidence IN ('hypothesis','verified'))",
                'ALTER TABLE nodes ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0,1))',
                'ALTER TABLE nodes ADD COLUMN artifact_sha256 TEXT',
                'ALTER TABLE nodes ADD COLUMN discovered_from TEXT',
                'ALTER TABLE nodes ADD COLUMN archived_at REAL',
                'ALTER TABLE events ADD COLUMN mission_id TEXT',
                "ALTER TABLE events ADD COLUMN scope TEXT NOT NULL DEFAULT 'repo'",
                'ALTER TABLE events ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0',
                "ALTER TABLE events ADD COLUMN confidence TEXT NOT NULL DEFAULT 'hypothesis'",
                "ALTER TABLE events ADD COLUMN authority TEXT NOT NULL DEFAULT 'agent'",
            ):
                _, _, table, _, _, column, *_ = sql.split()
                if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
                    conn.execute(sql)
            additions = """
                CREATE INDEX IF NOT EXISTS idx_events_mission_seq
                    ON events(mission_id, seq);

                CREATE TABLE IF NOT EXISTS artifacts (
                    sha256 TEXT PRIMARY KEY,
                    relpath TEXT NOT NULL UNIQUE,
                    media_type TEXT NOT NULL,
                    byte_length INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS obligations (
                    node_id TEXT PRIMARY KEY REFERENCES nodes(id),
                    mission_id TEXT REFERENCES missions(id),
                    source TEXT NOT NULL,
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

                CREATE TABLE IF NOT EXISTS projection (
                    revision INTEGER NOT NULL, rendered INTEGER NOT NULL, rendered_at REAL NOT NULL
                );
                INSERT INTO projection SELECT 0,-1,0 WHERE NOT EXISTS (SELECT 1 FROM projection);
            """
            for sql in additions.split(";"):
                if sql.strip():
                    conn.execute(sql)
            conn.execute("UPDATE nodes SET scope='repo' WHERE mission_id IS NULL")
            conn.execute("""
                UPDATE events SET mission_id=COALESCE(
                    CASE WHEN json_valid(delta_json) THEN json_extract(delta_json,'$.mission_id') END,
                    (SELECT mission_id FROM nodes WHERE id=events.node_id))
            """)
            conn.execute("UPDATE events SET scope='mission' WHERE mission_id IS NOT NULL")
            # Some legacy clients supplied mission IDs without registering missions.
            conn.execute("""
                INSERT OR IGNORE INTO missions
                SELECT DISTINCT mission_id,'Legacy mission','failed',0,0,'[]','{}','{}',0,0,NULL
                FROM nodes WHERE kind='challenge' AND mission_id IS NOT NULL
            """)
            for row in conn.execute("SELECT * FROM nodes WHERE kind='challenge' ORDER BY seq"):
                data = self._row_to_node(row)["payload"]
                state = "open" if row["status"] == "active" else "resolved"
                fingerprint = self._fingerprint(data, row["summary"])
                # Preserve even historical duplicates without losing a blocker.
                if self._duplicate(conn, row["mission_id"], fingerprint):
                    fingerprint += ":" + row["id"]
                conn.execute("""
                    INSERT INTO obligations(node_id,mission_id,source,severity,state,fingerprint,closed_by,closed_at)
                    VALUES(?,?,'review',?,?,?,?,?)
                """, (row["id"], row["mission_id"], data.get("severity", "blocker"), state,
                      fingerprint, data.get("resolved_by"), time.time() if state == "resolved" else None))
            conn.execute("PRAGMA user_version=3")

    @staticmethod
    def _fingerprint(data, summary):
        return data.get("fingerprint") or sha256_text(compact_json([
            data.get("target_id"), data.get("severity", "blocker"), summary.strip().casefold()
        ]))

    @staticmethod
    def _duplicate(conn, mission_id, fingerprint):
        return conn.execute("""
            SELECT n.* FROM obligations o JOIN nodes n ON n.id=o.node_id
            WHERE o.mission_id IS ? AND o.fingerprint=? AND o.state='open'
        """, (mission_id, fingerprint)).fetchone()

    def _artifact_path(self, relpath):
        root = self.synapse_dir / "artifacts"
        path = self.synapse_dir / relpath
        if not re.fullmatch(r"artifacts/[0-9a-f]{2}/[0-9a-f]{64}[.][a-z]+", relpath):
            raise ValueError("Invalid artifact path")
        if root.resolve() != root or path.resolve() != path:
            raise ValueError("Artifact symlinks are not allowed")
        return path

    def store_artifact(self, content: str | bytes, media_type: str = "text/markdown") -> dict:
        raw = content.encode("utf-8") if isinstance(content, str) else content
        sha = hashlib.sha256(raw).hexdigest()
        ext = {"text/markdown": "md", "text/plain": "txt", "application/json": "json",
               "text/x-diff": "diff"}.get(media_type, "bin")
        rel = f"artifacts/{sha[:2]}/{sha}.{ext}"
        with self.db(write=True) as conn:
            prior = conn.execute("SELECT * FROM artifacts WHERE sha256=?", (sha,)).fetchone()
            path = self._artifact_path(prior["relpath"] if prior else rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                _atomic_write(path, raw)
            if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                raise OSError("Artifact digest mismatch")
            conn.execute("INSERT OR IGNORE INTO artifacts VALUES(?,?,?,?,?)",
                         (sha, rel, media_type, len(raw), time.time()))
            return dict(conn.execute("SELECT * FROM artifacts WHERE sha256=?", (sha,)).fetchone())

    def read_artifact(self, artifact_id_or_sha: str) -> dict | None:
        with self.db() as conn:
            row = conn.execute("""
                SELECT * FROM artifacts WHERE sha256=? OR sha256=(
                    SELECT artifact_sha256 FROM nodes WHERE id=?)
            """, (artifact_id_or_sha, artifact_id_or_sha)).fetchone()
        if row is None:
            return None
        raw = self._artifact_path(row["relpath"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["sha256"]:
            raise OSError("Artifact digest mismatch")
        try:
            content = raw.decode("utf-8") if row["media_type"].startswith(("text/", "application/json")) else raw
        except UnicodeDecodeError:
            content = raw
        return {**row, "content": content}

    def head_seq(self) -> int:
        with self.db() as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS head FROM events").fetchone()
            return int(row["head"])

    def has_recent_commit(self, session_id: str, within_sec: float = 8.0) -> bool:
        if not session_id:
            return False
        cutoff = time.time() - within_sec
        with self.db() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM events
                WHERE session_id = ?
                  AND ts >= ?
                  AND event_type IN ('commit', 'challenge', 'resolve')
                  AND json_extract(delta_json, '$.kind') != 'checkpoint'
                LIMIT 1
                """,
                (session_id, cutoff),
            ).fetchone()
            return row is not None

    def _row_to_node(self, row: sqlite3.Row) -> dict:
        item = dict(row)
        try:
            item["payload"] = json.loads(item["payload"]) if item.get("payload") else {}
        except ValueError:
            item["payload"] = {}
        return item

    def commit(
        self,
        kind: str,
        topic: str,
        summary: str,
        *,
        author_engine: str,
        author_role: str = "interactive",
        session_id: str = "interactive",
        payload: dict | None = None,
        supersedes: list[str] | None = None,
        mission_id: str | None = None,
        render_md: bool = True,
        scope: str | None = None,
        authority: str = "agent",
        confidence: str = "hypothesis",
        pinned: bool = False,
        discovered_from: str | None = None,
        artifact_body: str | bytes | None = None,
        allow_human: bool = False,
    ) -> dict:
        if kind not in KIND_PREFIXES:
            raise ValueError(f"Invalid kind {kind!r}; expected one of {VALID_KINDS}")
        topic = (topic or "").strip()
        summary = (summary or "").strip()
        if not topic or not summary:
            raise ValueError("topic and summary must be non-empty strings")
        author_engine = (author_engine or "unknown").strip()
        author_role = (author_role or "interactive").strip()
        session_id = (session_id or "interactive").strip()

        scope = ("mission" if mission_id is not None else "repo") if scope is None else scope
        if scope not in ("repo", "mission") or (scope == "mission") != (mission_id is not None):
            raise ValueError("Mission scope requires a mission_id and repo scope requires none")
        if authority not in ("agent", "system", "human") or (authority == "human" and not allow_human):
            raise ValueError("Invalid or unauthorized authority")
        if confidence not in ("hypothesis", "verified") or pinned not in (0, 1):
            raise ValueError("Invalid confidence or pinned flag")
        data = dict(payload or {})
        obligation = kind in ("obligation", "challenge")
        if obligation:
            if data.setdefault("severity", "blocker") not in VALID_SEVERITIES:
                raise ValueError("Invalid obligation severity")
            data.setdefault("source", "review" if kind == "challenge" else "discovery")
            data["fingerprint"] = self._fingerprint(data, summary)
        bodies = {}
        if len(summary) > 600:
            bodies["summary"], summary = summary, summary[:599] + "…"
        for field in ("output", "proof"):
            if len(str(data.get(field, ""))) > 600:
                bodies[field] = data.pop(field)
        if artifact_body is not None:
            bodies["body"] = artifact_body
        sha = None
        if bodies:
            if len(bodies) == 1:
                body = next(iter(bodies.values()))
                artifact = self.store_artifact(body if isinstance(body, (str, bytes)) else compact_json(body))
            else:
                if isinstance(artifact_body, bytes):
                    bodies["body_sha256"] = self.store_artifact(bodies.pop("body"))["sha256"]
                artifact = self.store_artifact(compact_json(bodies), "application/json")
            sha = artifact["sha256"]
        supersede_list = [s.strip() for s in (supersedes or []) if s and s.strip()]
        now_ts = time.time()
        now_iso = utc_now_iso()

        if kind == "checkpoint":
            files = sorted({str(f) for f in data.get("files", []) if f})
            data["files"] = files
            data["content_hash"] = sha256_text(compact_json([
                topic, summary, files, data.get("dirty_hash"), sha, authority, confidence, pinned
            ]))

        with self.db(write=True) as conn:
            if obligation:
                prior = self._duplicate(conn, mission_id, data["fingerprint"])
                if prior and prior["id"] not in supersede_list:
                    if supersede_list:
                        raise ValueError("Duplicate obligation cannot supersede another node")
                    return {**self._row_to_node(prior), "deduplicated": True}

            if kind == "checkpoint":
                prev_cp = conn.execute(
                    """
                    SELECT * FROM nodes
                    WHERE kind='checkpoint' AND session_id=? AND status='active'
                      AND mission_id IS ? AND author_engine=? AND archived_at IS NULL
                    ORDER BY seq DESC LIMIT 1
                    """,
                    (session_id, mission_id, author_engine),
                ).fetchone()
                if prev_cp is not None:
                    prev_payload = json.loads(prev_cp["payload"] or "{}")
                    if prev_payload.get("content_hash") == data["content_hash"]:
                        node = self._row_to_node(prev_cp)
                        node["deduplicated"] = True
                        return node
                    if prev_cp["id"] not in supersede_list:
                        supersede_list.append(prev_cp["id"])

            actually_superseded = list(dict.fromkeys(supersede_list))
            for old_id in actually_superseded:
                old = conn.execute("SELECT * FROM nodes WHERE id=?", (old_id,)).fetchone()
                if not old or old["kind"] != kind or old["status"] != "active" or old["archived_at"]:
                    raise ValueError(f"Invalid supersede target {old_id}")
                if authority != "human" and (
                    old["mission_id"] != mission_id or old["scope"] != scope or old["authority"] == "human"
                ):
                    raise ValueError("Incompatible supersede scope or authority")
                if (old["mission_id"], old["scope"], old["confidence"], old["pinned"], old["authority"]) != (
                    mission_id, scope, confidence, pinned, authority
                ):
                    conn.execute("""
                        INSERT INTO events(event_type,node_id,author_engine,author_role,session_id,
                            summary,delta_json,ts,mission_id,scope,pinned,confidence,authority)
                        VALUES('revoke',?,?,?,?,'Visibility revoked','{}',?,?,?,?,?,?)
                    """, (old_id, author_engine, author_role, session_id, now_ts, old["mission_id"],
                          old["scope"], old["pinned"], old["confidence"], old["authority"]))

            event_type = "challenge" if kind == "challenge" else "commit"
            cur = conn.execute("""
                INSERT INTO events(event_type,node_id,author_engine,author_role,session_id,
                    summary,delta_json,ts,mission_id,scope,pinned,confidence,authority)
                VALUES(?,'',?,?,?,?,'{}',?,?,?,?,?,?)
            """, (event_type, author_engine, author_role, session_id, summary, now_ts,
                  mission_id, scope, pinned, confidence, authority))
            seq = int(cur.lastrowid)
            node_id = f"{KIND_PREFIXES[kind]}-{seq:04d}"
            for old_id in actually_superseded:
                conn.execute("UPDATE nodes SET status='superseded',superseded_by=? WHERE id=?",
                             (node_id, old_id))
                if obligation:
                    conn.execute("""UPDATE obligations SET state='resolved',closed_by=?,closed_at=?
                                    WHERE node_id=? AND state='open'""", (node_id, now_ts, old_id))
            conn.execute("""
                INSERT INTO nodes(id,seq,kind,topic,summary,payload,status,author_engine,author_role,
                    session_id,mission_id,created_at,scope,authority,confidence,pinned,artifact_sha256,discovered_from)
                VALUES(?,?,?,?,?,?,'active',?,?,?,?,?,?,?,?,?,?,?)
            """, (node_id, seq, kind, topic, summary, compact_json(data), author_engine, author_role,
                  session_id, mission_id, now_iso, scope, authority, confidence, pinned, sha, discovered_from))
            if obligation:
                conn.execute("""
                    INSERT INTO obligations(node_id,mission_id,source,severity,state,fingerprint,evidence_sha256)
                    VALUES(?,?,?,?,'open',?,?)
                """, (node_id, mission_id, data["source"], data["severity"], data["fingerprint"],
                      data.get("evidence_sha256") or sha))

            fts_source = " ".join(
                [
                    node_id,
                    kind,
                    topic,
                    summary,
                    author_engine,
                    author_role,
                    " ".join(str(f) for f in data.get("files", [])),
                    str(data.get("proof", "")),
                    str(data.get("minimal_fix", "")),
                    str(data.get("evidence", "")),
                    str(data.get("verify_cmd", "")),
                    str(data.get("target_id", "")),
                ]
            )
            conn.execute(
                "INSERT INTO nodes_fts(id, tokens) VALUES(?, ?)",
                (node_id, lexical_tokens(fts_source)),
            )

            delta_obj = {
                "id": node_id,
                "seq": seq,
                "kind": kind,
                "topic": topic,
                "summary": summary,
                "files": data.get("files", []),
                "supersedes": actually_superseded,
                "mission_id": mission_id,
                "artifact_sha256": sha,
                "severity": data.get("severity"),
                "target_id": data.get("target_id"),
                "minimal_fix": data.get("minimal_fix"),
                "passed": data.get("passed"),
                "exit_code": data.get("exit_code"),
                "verify_cmd": data.get("verify_cmd"),
            }
            conn.execute(
                "UPDATE events SET node_id = ?, delta_json = ? WHERE seq = ?",
                (node_id, compact_json(delta_obj), seq),
            )

            row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
            node = self._row_to_node(row)
            node["superseded"] = actually_superseded
            node["deduplicated"] = False

        if render_md:
            self.render_live_state_md()
        return node

    def challenge(
        self,
        target_id: str,
        severity: str,
        claim: str,
        *,
        proof: str = "",
        minimal_fix: str = "",
        author_engine: str,
        author_role: str = "critic",
        session_id: str = "interactive",
        mission_id: str | None = None,
    ) -> dict:
        sev = (severity or "").strip().lower()
        if sev not in VALID_SEVERITIES:
            raise ValueError(f"severity must be one of {VALID_SEVERITIES}, got {severity!r}")
        target_id = (target_id or "general").strip()
        return self.commit(
            "challenge",
            topic=f"challenge:{target_id}",
            summary=claim,
            author_engine=author_engine,
            author_role=author_role,
            session_id=session_id,
            payload={
                "target_id": target_id,
                "severity": sev,
                "proof": (proof or "").strip(),
                "minimal_fix": (minimal_fix or "").strip(),
            },
            mission_id=mission_id,
        )

    def resolve(
        self, challenge_id: str, resolution: str, *, evidence: str = "", author_engine: str,
        author_role: str = "critic", session_id: str = "interactive", mission_id: str | None = None,
        authority: str = "agent", allow_human: bool = False,
    ) -> dict:
        if authority not in ("agent", "system", "human") or (authority == "human" and not allow_human):
            raise ValueError("Invalid or unauthorized authority")
        return self._close_obligation(challenge_id, resolution, "resolved", evidence, author_engine,
                                      author_role, session_id, mission_id, authority)

    def waive_obligation(self, obligation_id, reason, waived_by="human") -> dict:
        if not waived_by or not waived_by.strip():
            raise ValueError("A waiver requires an actor")
        return self._close_obligation(obligation_id, reason, "waived", "", waived_by, "human",
                                      "interactive", None, "human")

    def _close_obligation(self, node_id, reason, state, evidence, engine, role, session, mid, authority):
        reason = (reason or "").strip()
        if not reason:
            raise ValueError("A nonempty resolution or waiver reason is required")
        now = time.time()
        with self.db(write=True) as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
            if not row or row["kind"] not in ("challenge", "obligation") or row["status"] != "active":
                raise ValueError("Expected an active challenge or obligation")
            if authority != "human" and (row["mission_id"] != mid or row["archived_at"] is not None):
                raise ValueError("Incompatible resolution scope")
            actor = engine if state == "waived" else f"{engine}/{role}"
            changed = conn.execute("""
                UPDATE obligations SET state=?,closed_by=?,closed_at=? WHERE node_id=? AND state='open'
            """, (state, actor, now, node_id)).rowcount
            if not changed:
                raise ValueError("Obligation is not open")
            payload = self._row_to_node(row)["payload"]
            payload["waiver_reason" if state == "waived" else "resolution"] = reason
            payload[state + "_by"] = actor
            payload[state + "_at"] = utc_now_iso()
            if evidence:
                payload["resolution_evidence"] = evidence.strip()
            conn.execute("UPDATE nodes SET status=?,payload=? WHERE id=?", (state, compact_json(payload), node_id))
            delta = {"id": node_id, "kind": row["kind"], "topic": f"{state}:{node_id}",
                     "summary": reason, "evidence": evidence, "mission_id": row["mission_id"]}
            cur = conn.execute("""
                INSERT INTO events(event_type,node_id,author_engine,author_role,session_id,summary,
                    delta_json,ts,mission_id,scope,pinned,confidence,authority)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, ("waive" if state == "waived" else "resolve", node_id, engine, role, session,
                  reason, compact_json(delta), now, row["mission_id"], row["scope"], row["pinned"],
                  row["confidence"], authority))
            result = {**row, "payload": payload, "status": state, "state": state, "resolve_seq": cur.lastrowid}
        self.render_live_state_md()
        return result

    @staticmethod
    def _open_rows(conn, mission_id=None, severity=None):
        sql = """SELECT n.*,o.node_id,o.state,o.source,o.severity,o.fingerprint,o.evidence_sha256
                 FROM obligations o JOIN nodes n ON n.id=o.node_id
                 WHERE o.state='open' AND n.status='active' AND n.archived_at IS NULL"""
        params = []
        if mission_id is not None:
            sql += " AND o.mission_id=?"
            params.append(mission_id)
        if severity:
            sql += " AND o.severity=?"
            params.append(severity)
        return conn.execute(sql + " ORDER BY n.seq", params)

    def active_blockers(self, mission_id: str | None = None) -> list[dict]:
        with self.db() as conn:
            return [self._row_to_node(r) for r in self._open_rows(conn, mission_id, "blocker")]

    def active_contracts(self, mission_id: str | None = None, limit: int = 8) -> list[dict]:
        query = "SELECT * FROM nodes WHERE kind = 'contract' AND status = 'active' AND archived_at IS NULL"
        params: list = []
        if mission_id:
            query += " AND mission_id = ?"
            params.append(mission_id)
        query += " ORDER BY seq DESC LIMIT ?"
        params.append(limit)
        with self.db() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_node(r) for r in reversed(rows)]

    def _format_event_line(self, ev: sqlite3.Row) -> str:
        try:
            delta = json.loads(ev["delta_json"] or "{}")
        except ValueError:
            delta = {}
        ev_type = ev["event_type"]
        if ev_type in ("resolve", "waive"):
            line = f"- [{ev_type.upper()}D {ev['node_id']} by {ev['author_engine']}/{ev['author_role']}] {ev['summary']}"
            if delta.get("evidence"):
                line += f" (evidence: {str(delta['evidence'])[:160]})"
            return line

        kind = delta.get("kind", ev_type)
        tag = f"{ev['node_id']}|{kind}"
        if delta.get("severity"):
            tag += f":{delta['severity']}"
        if kind == "verdict" and delta.get("passed") is not None:
            tag += f":{'PASS' if delta['passed'] else 'FAIL'}"
        topic = delta.get("topic") or ""
        header = f"- [{tag} by {ev['author_engine']}/{ev['author_role']}]"
        if topic:
            header += f" {topic}:"
        line = f"{header} {ev['summary']}"
        extras: list[str] = []
        if delta.get("files"):
            files = delta["files"][:12]
            suffix = f" (+{len(delta['files']) - 12})" if len(delta["files"]) > 12 else ""
            extras.append("files=" + ",".join(files) + suffix)
        if delta.get("supersedes"):
            extras.append("supersedes=" + ",".join(delta["supersedes"]))
        if delta.get("minimal_fix"):
            extras.append("fix=" + str(delta["minimal_fix"])[:220])
        if delta.get("artifact_sha256"):
            extras.append("artifact=" + delta["artifact_sha256"])
        if delta.get("verify_cmd"):
            extras.append("verify_cmd=" + str(delta["verify_cmd"]))
        if extras:
            line += "\n  " + " | ".join(extras)
        return line

    @staticmethod
    def _visibility(mode, mission_id, alias="n"):
        """SQL shared by event replay, mandatory context and both recall paths."""
        if mode in (None, "auto"):
            mode = "swarm_builder" if mission_id is not None else "interactive"
        repo = f"({alias}.scope='repo' AND {alias}.mission_id IS NULL)"
        if mode == "interactive":
            return repo, []
        mission = f"({alias}.scope='mission' AND {alias}.mission_id=?)"
        trusted = f"({repo} AND ({alias}.pinned=1 OR {alias}.confidence='verified'))"
        if mode == "swarm_builder":
            return f"({mission} OR {trusted})", [mission_id]
        if mode != "blind_reviewer" or alias != "n":
            raise ValueError(f"Unknown visibility {mode!r}")
        # A verdict without a registered, matching candidate is not review evidence.
        return f"""(n.status='active' AND n.archived_at IS NULL
            AND n.author_role NOT IN ('builder','backend','frontend','creator')
            AND (({trusted} AND n.kind IN ('contract','finding','decision'))
              OR ({mission} AND (
                  (n.kind IN ('contract','decision') AND n.author_role IN ('architect','pm','human'))
                  OR (n.kind='verdict' AND n.authority='system'
                      AND COALESCE(json_extract(n.payload,'$.snapshot_hash'),
                                   json_extract(n.payload,'$.candidate_hash'))=(
                          SELECT snapshot_hash FROM candidates WHERE mission_id=n.mission_id
                          ORDER BY created_at DESC, rowid DESC LIMIT 1))
                  OR n.kind='obligation'))))""", [mission_id]

    def prepare_delta(self, consumer_id, *, engine, role="interactive", exclude_own_session=None,
                      mission_id=None, visibility="auto", upper_seq=None, include_contracts=False,
                      budget_chars=6000) -> dict:
        blind = visibility == "blind_reviewer"
        with self.db() as conn:
            cursor = conn.execute("SELECT last_seq FROM cursors WHERE consumer_id=?", (consumer_id,)).fetchone()
            last = cursor[0] if cursor else 0
            head = conn.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
            upper = head if upper_seq is None else min(head, max(0, int(upper_seq)))
            visible, params = self._visibility(visibility, mission_id, "n" if blind else "e")
            sql = f"""SELECT e.* FROM events e JOIN nodes n ON n.id=e.node_id
                      WHERE e.seq>? AND e.seq<=? AND n.archived_at IS NULL AND {visible}"""
            if blind:
                sql += " AND e.seq=n.seq"
            elif exclude_own_session is not None:
                sql += " AND NOT (e.author_engine=? AND e.session_id=?)"
                params.extend((engine, exclude_own_session))
            events = conn.execute(sql + " ORDER BY e.seq", [last, upper, *params])
            header = f'<synapse_cortex consumer="{consumer_id}" seq="{last + 1}..{upper}">'
            footer = "</synapse_cortex>"
            remaining = budget_chars - len(header) - len(footer) - 1
            unread = []
            through = last
            more = False
            for event in events:
                line = self._format_event_line(event)
                cost = len(line) + 1 + (0 if unread else len("[Unread State Delta]\n"))
                # One indivisible event may exceed a tiny budget; never starve it.
                if unread and cost > remaining:
                    more = True
                    break
                unread.append(line)
                remaining -= cost
                through = event["seq"]
            if not more:
                through = max(last, upper)

            sections = []
            contracts = blockers = 0
            if include_contracts or unread:
                predicate, args = self._visibility(visibility, mission_id)
                # Mandatory context is independent of self-exclusion. Reserve space
                # for replay first so a long contract cannot stall a cursor.
                context = conn.execute(f"""
                    SELECT n.* FROM nodes n LEFT JOIN obligations o ON n.id=o.node_id
                    WHERE n.seq<=? AND n.archived_at IS NULL AND n.status='active' AND {predicate}
                      AND ((n.kind='contract' AND ?) OR (o.state='open' AND o.severity='blocker'))
                    ORDER BY n.kind='contract' DESC, n.seq
                """, [upper, *args, include_contracts or last == 0])
                for row in context:
                    node = self._row_to_node(row)
                    contract = node["kind"] == "contract"
                    heading = "[Active Contracts]" if contract else "[Open Blockers]"
                    line = f"- [{node['id']}] {node['topic']}: {node['summary']}"
                    field = "verify_cmd" if contract else "minimal_fix"
                    if node["payload"].get(field):
                        line += f" | {field}={node['payload'][field]}"
                    first = not (contracts if contract else blockers)
                    cost = len(line) + 1 + (len(heading) + 1 if first else 0)
                    if cost > remaining:
                        continue
                    remaining -= cost
                    if first:
                        sections.append(heading)
                    sections.append(line)
                    if contract:
                        contracts += 1
                    else:
                        blockers += 1
            if unread:
                sections.extend(["[Unread State Delta]", *unread])
            header = f'<synapse_cortex consumer="{consumer_id}" seq="{last + 1}..{through}">'
            injected = "\n".join([header, *sections, footer]) if sections else ""
        return {"has_delta": bool(injected), "injected_text": injected, "events_count": len(unread),
                "contracts_count": contracts, "blockers_count": blockers, "from_seq": last,
                "to_seq": through, "upper_seq": upper, "delivered_through_seq": through,
                "has_more": more, "est_tokens": estimate_tokens(injected)}

    def ack_delta(self, consumer_id, through_seq, *, engine="", role="") -> int:
        with self.db(write=True) as conn:
            conn.execute("""
                INSERT INTO cursors(consumer_id,engine,role,last_seq,updated_at)
                VALUES(?,?,?,?,?)
                ON CONFLICT(consumer_id) DO UPDATE SET
                    engine=COALESCE(NULLIF(excluded.engine,''),engine),
                    role=COALESCE(NULLIF(excluded.role,''),role),
                    last_seq=MAX(last_seq,excluded.last_seq),updated_at=excluded.updated_at
                WHERE excluded.last_seq>last_seq
            """, (consumer_id, engine, role, max(0, int(through_seq)), time.time()))
            return conn.execute("SELECT last_seq FROM cursors WHERE consumer_id=?", (consumer_id,)).fetchone()[0]

    def pull_delta(self, consumer_id, *, engine, role="interactive", exclude_own_session=None,
                   include_contracts=False, mission_id=None, budget_chars=6000, advance_cursor=True,
                   visibility="auto", upper_seq=None) -> dict:
        pack = self.prepare_delta(consumer_id, engine=engine, role=role, exclude_own_session=exclude_own_session,
                                  include_contracts=include_contracts, mission_id=mission_id,
                                  budget_chars=budget_chars, visibility=visibility, upper_seq=upper_seq)
        if advance_cursor:
            self.ack_delta(consumer_id, pack["delivered_through_seq"], engine=engine, role=role)
        return pack

    def recall(
        self,
        query: str,
        *,
        limit: int = 8,
        include_history: bool = False,
        kinds: list[str] | None = None,
        scope: str | None = None,
        mission_id: str | None = None,
        visibility: str | None = None,
    ) -> dict:
        q = (query or "").strip()
        if not q:
            return {"query": q, "results": []}
        limit = max(1, min(int(limit), 50))
        scores: dict[str, float] = {}
        reasons: dict[str, list[str]] = {}

        with self.db() as conn:
            filters = []
            params = []
            if not include_history:
                filters.extend(["n.status='active'", "n.archived_at IS NULL"])
            if kinds:
                filters.append("n.kind IN (" + ",".join("?" for _ in kinds) + ")")
                params.extend(kinds)
            if scope is not None:
                if scope not in ("repo", "mission"):
                    raise ValueError("Invalid recall scope")
                filters.append("n.scope=?")
                params.append(scope)
            if mission_id is not None or visibility or scope:
                visible, args = self._visibility(visibility, mission_id)
                filters.append(visible)
                params.extend(args)
                if mission_id is not None or visibility in ("blind_reviewer", "swarm_builder"):
                    filters.append("n.archived_at IS NULL")
            where = "".join(" AND " + clause for clause in filters)
            exact_rows = conn.execute(
                f"SELECT n.id FROM nodes n WHERE (lower(n.id)=lower(?) OR lower(n.topic)=lower(?)){where}",
                [q, q, *params],
            )
            for r in exact_rows:
                scores[r["id"]] = 1.0
                reasons[r["id"]] = ["exact"]

            toks = list(dict.fromkeys(lexical_tokens(q).split()))[:48]
            if toks:
                expr = " OR ".join('"' + t.replace('"', "") + '"' for t in toks)
                fts_sql = (
                    "SELECT n.id, bm25(nodes_fts) AS rank "
                    "FROM nodes_fts JOIN nodes n ON nodes_fts.id = n.id "
                    f"WHERE nodes_fts MATCH ?{where} "
                    "ORDER BY rank LIMIT 40"
                )
                for idx, r in enumerate(conn.execute(fts_sql, [expr, *params]).fetchall()):
                    scores[r["id"]] = scores.get(r["id"], 0.0) + 1.0 / (20 + idx)
                    reasons.setdefault(r["id"], []).append("fts5")

            best_ids = sorted(scores, key=lambda nid: (-scores[nid], nid))[:limit]
            results = []
            for nid in best_ids:
                row = conn.execute("SELECT * FROM nodes WHERE id = ?", (nid,)).fetchone()
                if row:
                    item = self._row_to_node(row)
                    item["score"] = round(scores[nid], 6)
                    item["matched_by"] = reasons[nid]
                    results.append(item)

        return {"query": q, "include_history": include_history, "results": results}

    # --- Missions ---

    def create_mission(self, goal: str, roles: list[str], max_rounds: int, mission_id: str | None = None) -> dict:
        mid = mission_id or f"M-{uuid4().hex[:8]}"
        now_ts = time.time()
        with self.db(write=True) as conn:
            conn.execute(
                """
                INSERT INTO missions(id, goal, state, round, max_rounds, roles_json, sessions_json, metrics_json, started_at)
                VALUES(?, ?, 'running', 0, ?, ?, '{}', '{}', ?)
                """,
                (mid, goal, int(max_rounds), compact_json(roles), now_ts),
            )
            row = conn.execute("SELECT * FROM missions WHERE id = ?", (mid,)).fetchone()
        return self._row_to_mission(row)

    def update_mission(
        self,
        mission_id: str,
        *,
        state: str | None = None,
        round_num: int | None = None,
        sessions: dict | None = None,
        metrics: dict | None = None,
        summary: str | None = None,
        finished: bool = False,
    ) -> dict:
        updates: list[str] = []
        params: list = []
        if state is not None:
            updates.append("state = ?")
            params.append(state)
        if round_num is not None:
            updates.append("round = ?")
            params.append(int(round_num))
        if sessions is not None:
            updates.append("sessions_json = ?")
            params.append(compact_json(sessions))
        if metrics is not None:
            updates.append("metrics_json = ?")
            params.append(compact_json(metrics))
        if summary is not None:
            updates.append("summary = ?")
            params.append(summary)
        if finished:
            updates.append("finished_at = ?")
            params.append(time.time())
        if not updates:
            return self.get_mission(mission_id)
        params.append(mission_id)
        with self.db(write=True) as conn:
            current = conn.execute("SELECT state,finished_at FROM missions WHERE id=?", (mission_id,)).fetchone()
            if current is None or current["finished_at"] is not None or current["state"] in (
                "cancelled", "converged", "escalated", "failed"
            ):
                raise ValueError("Mission is missing or already terminal")
            conn.execute(f"UPDATE missions SET {', '.join(updates)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone()
        self.render_live_state_md(force=finished)
        return self._row_to_mission(row)

    def get_mission(self, mission_id: str) -> dict | None:
        with self.db() as conn:
            row = conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone()
        return self._row_to_mission(row) if row else None

    def list_missions(self, limit: int = 15) -> list[dict]:
        with self.db() as conn:
            rows = conn.execute("SELECT * FROM missions ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_mission(r) for r in rows]

    def _row_to_mission(self, row: sqlite3.Row) -> dict:
        item = dict(row)
        item["roles"] = json.loads(item.pop("roles_json", "[]") or "[]")
        item["sessions"] = json.loads(item.pop("sessions_json", "{}") or "{}")
        item["metrics"] = json.loads(item.pop("metrics_json", "{}") or "{}")
        return item

    def archive_mission_nodes(self, mission_id: str) -> int:
        with self.db(write=True) as conn:
            count = conn.execute("""
                UPDATE nodes SET archived_at=? WHERE mission_id=? AND scope='mission'
                AND pinned=0 AND archived_at IS NULL
            """, (time.time(), mission_id)).rowcount
        self.render_live_state_md(force=True)
        return count

    def recover_orphaned_missions(self) -> list[str]:
        """Run once at coordinator startup before accepting new work."""
        with self.db(write=True) as conn:
            rows = conn.execute("""
                UPDATE missions SET state=CASE WHEN state='cancelling' THEN 'cancelled' ELSE 'failed' END,
                    finished_at=?, summary='Coordinator interrupted'
                WHERE finished_at IS NULL AND state IN ('running','queued','planning','building',
                    'verifying','reviewing','integrating','cancelling') RETURNING id
            """, (time.time(),)).fetchall()
        if rows:
            self.render_live_state_md(force=True)
        return [r[0] for r in rows]

    def record_candidate(self, mission_id, round_num, role, base_ref="", snapshot_hash="",
                         diff_sha256=None, state="created", candidate_id=None) -> dict:
        with self.db(write=True) as conn:
            return dict(conn.execute("""
                INSERT INTO candidates(id,mission_id,round,role,base_ref,snapshot_hash,diff_sha256,state,created_at)
                VALUES(?,?,?,?,?,?,?,?,?) RETURNING *
            """, (candidate_id or "C-" + uuid4().hex, mission_id, round_num, role, base_ref,
                  snapshot_hash, diff_sha256, state, time.time())).fetchone())

    def update_candidate(self, candidate_id, *, state=None, snapshot_hash=None, diff_sha256=None) -> dict:
        with self.db(write=True) as conn:
            row = conn.execute("""
                UPDATE candidates SET state=COALESCE(?,state), snapshot_hash=COALESCE(?,snapshot_hash),
                    diff_sha256=COALESCE(?,diff_sha256) WHERE id=? RETURNING *
            """, (state, snapshot_hash, diff_sha256, candidate_id)).fetchone()
            if not row:
                raise ValueError("Unknown candidate")
            return dict(row)

    def get_candidate(self, candidate_id) -> dict | None:
        with self.db() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
            return dict(row) if row else None

    def list_candidates(self, mission_id) -> list[dict]:
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM candidates WHERE mission_id=? ORDER BY created_at,rowid", (mission_id,))]

    def record_attempt(self, mission_id, role, engine, round_num, input_seq=0, outcome="running",
                       *, candidate_id=None, model=None, failure_fingerprint=None, started_at=None,
                       finished_at=None, attempt_id=None) -> dict:
        with self.db(write=True) as conn:
            if candidate_id is not None and not conn.execute(
                "SELECT 1 FROM candidates WHERE id=? AND mission_id=?", (candidate_id, mission_id)
            ).fetchone():
                raise ValueError("Candidate does not belong to mission")
            return dict(conn.execute("""
                INSERT INTO attempts(id,mission_id,candidate_id,role,engine,model,round,input_seq,
                    outcome,failure_fingerprint,started_at,finished_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *
            """, (attempt_id or "T-" + uuid4().hex, mission_id, candidate_id, role, engine, model,
                  round_num, input_seq, outcome, failure_fingerprint,
                  time.time() if started_at is None else started_at, finished_at)).fetchone())

    def list_attempts(self, mission_id) -> list[dict]:
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM attempts WHERE mission_id=? ORDER BY started_at,rowid", (mission_id,))]

    def enqueue_control(self, mission_id, kind, payload=None) -> dict:
        if kind not in ("cancel", "override", "steer"):
            raise ValueError("Invalid control kind")
        with self.db(write=True) as conn:
            row = conn.execute("""
                INSERT INTO controls(id,mission_id,kind,payload,state,created_at)
                VALUES(?,?,?,?,'pending',?) RETURNING *
            """, ("Q-" + uuid4().hex, mission_id, kind, compact_json(payload or {}), time.time())).fetchone()
            return self._row_to_node(row)

    def list_controls(self, mission_id, state=None, *, pending_only=False) -> list[dict]:
        state = "pending" if pending_only else state
        with self.db() as conn:
            return [self._row_to_node(r) for r in conn.execute("""
                SELECT * FROM controls WHERE mission_id=? AND (? IS NULL OR state=?)
                ORDER BY created_at,rowid
            """, (mission_id, state, state))]

    def mark_control_applied(self, control_id) -> dict:
        with self.db(write=True) as conn:
            row = conn.execute("""
                UPDATE controls SET state='applied',applied_at=COALESCE(applied_at,?)
                WHERE id=? RETURNING *
            """, (time.time(), control_id)).fetchone()
            if not row:
                raise ValueError("Unknown control")
            return self._row_to_node(row)

    # --- Live role stream ---

    def emit_stream(
        self,
        mission_id: str,
        role: str,
        engine: str,
        status: str,
        kind: str,
        text: str,
        *,
        model: str | None = None,
    ) -> int:
        clamped = (text or "").strip()[:600]
        with self.db(write=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO role_stream(mission_id, role, engine, model, status, kind, text, ts)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (mission_id, role, engine, model, status, kind, clamped, time.time()),
            )
            return int(cur.lastrowid)

    def recent_stream(self, mission_id: str | None = None, limit: int = 80) -> list[dict]:
        with self.db() as conn:
            if mission_id:
                rows = conn.execute(
                    "SELECT * FROM role_stream WHERE mission_id = ? ORDER BY id DESC LIMIT ?",
                    (mission_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM role_stream ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in reversed(rows)]

    # --- Snapshots & human projection ---

    def snapshot(self, *, recent_limit: int = 30, include_superseded: bool = False) -> dict:
        with self.db() as conn:
            head_seq = int(conn.execute("SELECT COALESCE(MAX(seq), 0) AS h FROM events").fetchone()["h"])
            counts_rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM nodes WHERE archived_at IS NULL GROUP BY status"
            ).fetchall()
            status_counts = {r["status"]: int(r["cnt"]) for r in counts_rows}

            kind_rows = conn.execute(
                "SELECT kind, COUNT(*) AS cnt FROM nodes WHERE status = 'active' AND archived_at IS NULL GROUP BY kind"
            ).fetchall()
            active_by_kind = {r["kind"]: int(r["cnt"]) for r in kind_rows}

            contracts = [
                self._row_to_node(r)
                for r in conn.execute(
                    "SELECT * FROM nodes WHERE kind = 'contract' AND status = 'active' AND archived_at IS NULL ORDER BY seq DESC LIMIT 12"
                ).fetchall()
            ]
            obligations = [self._row_to_node(r) for r in self._open_rows(conn)]
            blockers = [self._row_to_node(r) for r in self._open_rows(conn, severity="blocker")]
            warnings = [o for o in obligations if o["severity"] == "warning"][-20:][::-1]

            n_sql = "SELECT * FROM nodes"
            if not include_superseded:
                n_sql += " WHERE status = 'active' AND archived_at IS NULL"
            n_sql += " ORDER BY seq DESC LIMIT ?"
            recent_nodes = [self._row_to_node(r) for r in conn.execute(n_sql, (recent_limit,)).fetchall()]

            superseded_nodes = [
                self._row_to_node(r)
                for r in conn.execute(
                    "SELECT * FROM nodes WHERE status = 'superseded' AND archived_at IS NULL ORDER BY seq DESC LIMIT 20"
                ).fetchall()
            ]

            cursor_rows = conn.execute("SELECT * FROM cursors ORDER BY updated_at DESC").fetchall()
            cursors = [
                {
                    "consumer_id": r["consumer_id"],
                    "engine": r["engine"],
                    "role": r["role"],
                    "last_seq": int(r["last_seq"]),
                    "lag": max(0, head_seq - int(r["last_seq"])),
                    "updated_at": r["updated_at"],
                }
                for r in cursor_rows
            ]

            mission_rows = conn.execute("SELECT * FROM missions ORDER BY started_at DESC LIMIT 10").fetchall()
            missions = [self._row_to_mission(r) for r in mission_rows]

            latest_stream_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS sid FROM role_stream").fetchone()
            latest_stream_id = int(latest_stream_row["sid"])
            if missions:
                stream_rows = conn.execute(
                    "SELECT * FROM role_stream WHERE mission_id = ? ORDER BY id DESC LIMIT 80",
                    (missions[0]["id"],),
                ).fetchall()
            else:
                stream_rows = conn.execute(
                    "SELECT * FROM role_stream ORDER BY id DESC LIMIT 80"
                ).fetchall()
            stream = [dict(r) for r in reversed(stream_rows)]

        return {
            "workdir": str(self.workdir),
            "db_path": str(self.db_path),
            "live_state_path": str(self.live_state_path),
            "head_seq": head_seq,
            "latest_stream_id": latest_stream_id,
            "status_counts": status_counts,
            "active_by_kind": active_by_kind,
            "contracts": contracts,
            "blockers": blockers,
            "obligations": obligations,
            "open_obligation_count": len(obligations),
            "open_blocker_count": len(blockers),
            "warnings": warnings,
            "recent_nodes": recent_nodes,
            "superseded_nodes": superseded_nodes,
            "stream": stream,
            "cursors": cursors,
            "missions": missions,
        }

    def render_live_state_md(self, force: bool = False) -> Path:
        """Auto-project compact human-readable LIVE_STATE.md (<80 lines). AIs never poll this."""
        try:
            with self.db() as conn:
                revision, rendered, previous = conn.execute("SELECT * FROM projection").fetchone()
                if not force and self.live_state_path.exists() and (
                    revision == rendered or time.time() - previous < DEBOUNCE_MS / 1000
                ):
                    return self.live_state_path
            snap = self.snapshot(recent_limit=12, include_superseded=False)
            lines = [
                "# Synapse Live State (Read-Only Human Projection)",
                "",
                f"> Head `seq`: **{snap['head_seq']}** | "
                f"Active: **{snap['status_counts'].get('active', 0)}** | "
                f"Superseded: **{snap['status_counts'].get('superseded', 0)}** | "
                f"Open Blockers: **{len(snap['blockers'])}**",
                "",
                "## Active Contracts",
            ]
            if snap["contracts"]:
                for c in snap["contracts"][:6]:
                    lines.append(f"- `{c['id']}` **{c['topic']}**: {c['summary'][:140]}")
            else:
                lines.append("- *(none)*")

            lines.append("")
            lines.append("## Open Blockers")
            if snap["blockers"]:
                for b in snap["blockers"][:8]:
                    lines.append(f"- `{b['id']}` ({b['author_engine']}/{b['author_role']}): {b['summary'][:140]}")
            else:
                lines.append("- *(clear)*")

            lines.append("")
            lines.append("## Recent Active Nodes")
            for n in snap["recent_nodes"][:12]:
                lines.append(f"- `{n['id']}` [{n['kind']}] *{n['author_engine']}/{n['author_role']}* — {n['topic']}: {n['summary'][:100]}")

            lines.append("")
            lines.append("## Consumer Watermark Cursors")
            if snap["cursors"]:
                for cur in snap["cursors"][:10]:
                    lines.append(f"- `{cur['consumer_id']}`: seq `{cur['last_seq']}/{snap['head_seq']}` (lag {cur['lag']})")
            else:
                lines.append("- *(no cursors yet)*")

            if snap["missions"]:
                lines.append("")
                lines.append("## Recent Missions")
                for m in snap["missions"][:5]:
                    lines.append(f"- `{m['id']}` [{m['state']}] r{m['round']}/{m['max_rounds']}: {m['goal'][:90]}")

            text = "\n".join(lines[:78]) + "\n"
            # Compare and publish under one writer lock, never install a stale render.
            with self.db(write=True, projection=True) as conn:
                current, published, _ = conn.execute("SELECT * FROM projection").fetchone()
                if current == revision and (force or published < current or not self.live_state_path.exists()):
                    _atomic_write(self.live_state_path, text.encode("utf-8"))
                    conn.execute("UPDATE projection SET rendered=?,rendered_at=?", (current, time.time()))
        except OSError:
            pass
        return self.live_state_path
