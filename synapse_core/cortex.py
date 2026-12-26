"""Event-sourced, superseding shared memory graph backed by SQLite WAL + FTS5."""
from __future__ import annotations

from contextlib import closing, contextmanager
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


class Cortex:
    """Shared delta-push state graph for AGY, Codex, and Swarm roles."""

    def __init__(self, workdir: Path | str, db_path: Path | str | None = None):
        self.workdir = Path(workdir).resolve()
        self.synapse_dir = self.workdir / ".synapse"
        self.db_path = Path(db_path).resolve() if db_path else self.synapse_dir / "cortex.sqlite3"
        self.live_state_path = self.db_path.parent / "LIVE_STATE.md"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.db() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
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
            )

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

        data = dict(payload or {})
        supersede_list = [s.strip() for s in (supersedes or []) if s and s.strip()]
        now_ts = time.time()
        now_iso = utc_now_iso()

        if kind == "checkpoint":
            files = sorted({str(f) for f in data.get("files", []) if f})
            data["files"] = files
            content_hash = sha256_text(f"{topic}\n{summary}\n{','.join(files)}")
            data["content_hash"] = content_hash

        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")

            if kind == "checkpoint":
                prev_cp = conn.execute(
                    """
                    SELECT * FROM nodes
                    WHERE kind = 'checkpoint' AND session_id = ? AND status = 'active'
                    ORDER BY seq DESC LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
                if prev_cp is not None:
                    prev_payload = json.loads(prev_cp["payload"] or "{}")
                    if prev_payload.get("content_hash") == data["content_hash"]:
                        node = self._row_to_node(prev_cp)
                        node["deduplicated"] = True
                        return node
                    if prev_cp["id"] not in supersede_list:
                        supersede_list.append(prev_cp["id"])

            event_type = "challenge" if kind == "challenge" else "commit"
            cur = conn.execute(
                """
                INSERT INTO events(event_type, node_id, author_engine, author_role, session_id, summary, delta_json, ts)
                VALUES(?, '', ?, ?, ?, ?, '{}', ?)
                """,
                (event_type, author_engine, author_role, session_id, summary, now_ts),
            )
            seq = int(cur.lastrowid)
            node_id = f"{KIND_PREFIXES[kind]}-{seq:04d}"

            actually_superseded: list[str] = []
            for old_id in dict.fromkeys(supersede_list):
                exists = conn.execute("SELECT id FROM nodes WHERE id = ?", (old_id,)).fetchone()
                if exists:
                    conn.execute(
                        "UPDATE nodes SET status = 'superseded', superseded_by = ? WHERE id = ?",
                        (node_id, old_id),
                    )
                    actually_superseded.append(old_id)

            conn.execute(
                """
                INSERT INTO nodes(
                    id, seq, kind, topic, summary, payload, status, superseded_by,
                    author_engine, author_role, session_id, mission_id, created_at
                ) VALUES(?, ?, ?, ?, ?, ?, 'active', NULL, ?, ?, ?, ?, ?)
                """,
                (
                    node_id,
                    seq,
                    kind,
                    topic,
                    summary,
                    compact_json(data),
                    author_engine,
                    author_role,
                    session_id,
                    mission_id,
                    now_iso,
                ),
            )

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
        self,
        challenge_id: str,
        resolution: str,
        *,
        evidence: str = "",
        author_engine: str,
        author_role: str = "critic",
        session_id: str = "interactive",
        mission_id: str | None = None,
    ) -> dict:
        challenge_id = (challenge_id or "").strip()
        resolution = (resolution or "").strip()
        if not challenge_id or not resolution:
            raise ValueError("challenge_id and resolution must be non-empty")
        now_ts = time.time()
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM nodes WHERE id = ?", (challenge_id,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown challenge id: {challenge_id}")
            payload = json.loads(row["payload"] or "{}")
            payload["resolution"] = resolution
            if evidence:
                payload["resolution_evidence"] = evidence.strip()
            payload["resolved_by"] = f"{author_engine}/{author_role}"
            payload["resolved_at"] = utc_now_iso()
            conn.execute(
                "UPDATE nodes SET status = 'resolved', payload = ? WHERE id = ?",
                (compact_json(payload), challenge_id),
            )
            mid = mission_id or row["mission_id"]
            delta_obj = {
                "id": challenge_id,
                "kind": "challenge",
                "topic": f"resolved:{challenge_id}",
                "summary": resolution,
                "evidence": (evidence or "").strip(),
                "mission_id": mid,
            }
            cur = conn.execute(
                """
                INSERT INTO events(event_type, node_id, author_engine, author_role, session_id, summary, delta_json, ts)
                VALUES('resolve', ?, ?, ?, ?, ?, ?, ?)
                """,
                (challenge_id, author_engine, author_role, session_id, resolution, compact_json(delta_obj), now_ts),
            )
            seq = int(cur.lastrowid)
            updated = conn.execute("SELECT * FROM nodes WHERE id = ?", (challenge_id,)).fetchone()
            result = self._row_to_node(updated)
            result["resolve_seq"] = seq

        self.render_live_state_md()
        return result

    def active_blockers(self, mission_id: str | None = None) -> list[dict]:
        query = "SELECT * FROM nodes WHERE kind = 'challenge' AND status = 'active'"
        params: list = []
        if mission_id:
            query += " AND mission_id = ?"
            params.append(mission_id)
        query += " ORDER BY seq ASC"
        with self.db() as conn:
            rows = conn.execute(query, params).fetchall()
        out = []
        for row in rows:
            node = self._row_to_node(row)
            if node["payload"].get("severity") == "blocker":
                out.append(node)
        return out

    def active_contracts(self, mission_id: str | None = None, limit: int = 8) -> list[dict]:
        query = "SELECT * FROM nodes WHERE kind = 'contract' AND status = 'active'"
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
        if ev_type == "resolve":
            line = f"- [RESOLVED {ev['node_id']} by {ev['author_engine']}/{ev['author_role']}] {ev['summary']}"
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
        if delta.get("verify_cmd"):
            extras.append("verify_cmd=" + str(delta["verify_cmd"]))
        if extras:
            line += "\n  " + " | ".join(extras)
        return line

    def pull_delta(
        self,
        consumer_id: str,
        *,
        engine: str,
        role: str = "interactive",
        exclude_own_session: str | None = None,
        include_contracts: bool = False,
        mission_id: str | None = None,
        budget_chars: int = 6000,
        advance_cursor: bool = True,
    ) -> dict:
        now_ts = time.time()
        with self.db() as conn:
            cursor_row = conn.execute(
                "SELECT last_seq FROM cursors WHERE consumer_id = ?", (consumer_id,)
            ).fetchone()
            last_seq = int(cursor_row["last_seq"]) if cursor_row else 0
            head_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS head FROM events").fetchone()
            current_head = int(head_row["head"])

            sql = "SELECT * FROM events WHERE seq > ?"
            params: list = [last_seq]
            if exclude_own_session:
                sql += " AND session_id != ?"
                params.append(exclude_own_session)
            sql += " ORDER BY seq ASC"
            external_events = conn.execute(sql, params).fetchall()

            contracts_rows = []
            if include_contracts or last_seq == 0:
                c_sql = "SELECT * FROM nodes WHERE kind = 'contract' AND status = 'active'"
                c_params: list = []
                if mission_id:
                    c_sql += " AND mission_id = ?"
                    c_params.append(mission_id)
                c_sql += " ORDER BY seq ASC"
                contracts_rows = conn.execute(c_sql, c_params).fetchall()

            b_sql = "SELECT * FROM nodes WHERE kind = 'challenge' AND status = 'active'"
            b_params: list = []
            if mission_id:
                b_sql += " AND mission_id = ?"
                b_params.append(mission_id)
            b_sql += " ORDER BY seq ASC"
            blocker_nodes = [
                self._row_to_node(r)
                for r in conn.execute(b_sql, b_params).fetchall()
                if json.loads(r["payload"] or "{}").get("severity") == "blocker"
            ]

            has_contracts = bool(include_contracts and contracts_rows)
            if not external_events and not has_contracts:
                if advance_cursor and current_head > last_seq:
                    conn.execute(
                        """
                        INSERT INTO cursors(consumer_id, engine, role, last_seq, updated_at)
                        VALUES(?, ?, ?, ?, ?)
                        ON CONFLICT(consumer_id) DO UPDATE SET
                            engine = excluded.engine,
                            role = excluded.role,
                            last_seq = excluded.last_seq,
                            updated_at = excluded.updated_at
                        """,
                        (consumer_id, engine, role, current_head, now_ts),
                    )
                return {
                    "has_delta": False,
                    "injected_text": "",
                    "events_count": 0,
                    "from_seq": last_seq,
                    "to_seq": current_head,
                    "est_tokens": 0,
                }

            open_tag = f'<synapse_cortex consumer="{consumer_id}" seq="{last_seq + 1}..{current_head}">'
            close_tag = "</synapse_cortex>"
            sections: list[str] = [open_tag]

            if contracts_rows:
                sections.append("[Active Contracts]")
                for row in contracts_rows:
                    payload = json.loads(row["payload"] or "{}")
                    line = f"- [{row['id']}] {row['topic']}: {row['summary']}"
                    if payload.get("verify_cmd"):
                        line += f" | verify_cmd={payload['verify_cmd']}"
                    sections.append(line)

            if blocker_nodes:
                sections.append("[Open Blockers]")
                for node in blocker_nodes:
                    p = node["payload"]
                    line = f"- [{node['id']} target={p.get('target_id', '')}] {node['summary']}"
                    if p.get("minimal_fix"):
                        line += f" | fix={str(p['minimal_fix'])[:220]}"
                    sections.append(line)

            if external_events:
                sections.append("[Unread State Delta]")
                for ev in external_events:
                    sections.append(self._format_event_line(ev))

            body = "\n".join(sections)
            trunc_note = "\n[...truncated; use cortex_recall(query) for details]"
            max_body = max(200, budget_chars - len(close_tag) - 1)
            if len(body) > max_body:
                body = body[: max(0, max_body - len(trunc_note))] + trunc_note
            injected = body + "\n" + close_tag

            if advance_cursor:
                conn.execute(
                    """
                    INSERT INTO cursors(consumer_id, engine, role, last_seq, updated_at)
                    VALUES(?, ?, ?, ?, ?)
                    ON CONFLICT(consumer_id) DO UPDATE SET
                        engine = excluded.engine,
                        role = excluded.role,
                        last_seq = excluded.last_seq,
                        updated_at = excluded.updated_at
                    """,
                    (consumer_id, engine, role, current_head, now_ts),
                )

        return {
            "has_delta": True,
            "injected_text": injected,
            "events_count": len(external_events),
            "contracts_count": len(contracts_rows),
            "blockers_count": len(blocker_nodes),
            "from_seq": last_seq,
            "to_seq": current_head,
            "est_tokens": estimate_tokens(injected),
        }

    def recall(
        self,
        query: str,
        *,
        limit: int = 8,
        include_history: bool = False,
        kinds: list[str] | None = None,
    ) -> dict:
        q = (query or "").strip()
        if not q:
            return {"query": q, "results": []}
        limit = max(1, min(int(limit), 50))
        scores: dict[str, float] = {}
        reasons: dict[str, list[str]] = {}

        with self.db() as conn:
            status_clause = "" if include_history else " AND status = 'active'"
            kind_clause = ""
            kind_params: list = []
            if kinds:
                placeholders = ",".join("?" for _ in kinds)
                kind_clause = f" AND kind IN ({placeholders})"
                kind_params = list(kinds)

            exact_rows = conn.execute(
                f"SELECT id FROM nodes WHERE (lower(id) = lower(?) OR lower(topic) = lower(?)){status_clause}{kind_clause}",
                [q, q, *kind_params],
            ).fetchall()
            for r in exact_rows:
                scores[r["id"]] = 1.0
                reasons[r["id"]] = ["exact"]

            toks = list(dict.fromkeys(lexical_tokens(q).split()))[:48]
            if toks:
                expr = " OR ".join('"' + t.replace('"', "") + '"' for t in toks)
                fts_sql = (
                    "SELECT n.id, bm25(nodes_fts) AS rank "
                    "FROM nodes_fts JOIN nodes n ON nodes_fts.id = n.id "
                    f"WHERE nodes_fts MATCH ?{status_clause.replace('status', 'n.status')}"
                    f"{kind_clause.replace('kind', 'n.kind')} "
                    "ORDER BY rank LIMIT 40"
                )
                for idx, r in enumerate(conn.execute(fts_sql, [expr, *kind_params]).fetchall()):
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
        with self.db() as conn:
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
        with self.db() as conn:
            conn.execute(f"UPDATE missions SET {', '.join(updates)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM missions WHERE id = ?", (mission_id,)).fetchone()
        self.render_live_state_md()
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
        with self.db() as conn:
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
                "SELECT status, COUNT(*) AS cnt FROM nodes GROUP BY status"
            ).fetchall()
            status_counts = {r["status"]: int(r["cnt"]) for r in counts_rows}

            kind_rows = conn.execute(
                "SELECT kind, COUNT(*) AS cnt FROM nodes WHERE status = 'active' GROUP BY kind"
            ).fetchall()
            active_by_kind = {r["kind"]: int(r["cnt"]) for r in kind_rows}

            contracts = [
                self._row_to_node(r)
                for r in conn.execute(
                    "SELECT * FROM nodes WHERE kind = 'contract' AND status = 'active' ORDER BY seq DESC LIMIT 12"
                ).fetchall()
            ]
            challenges = [
                self._row_to_node(r)
                for r in conn.execute(
                    "SELECT * FROM nodes WHERE kind = 'challenge' AND status = 'active' ORDER BY seq DESC LIMIT 20"
                ).fetchall()
            ]
            blockers = [c for c in challenges if c["payload"].get("severity") == "blocker"]
            warnings = [c for c in challenges if c["payload"].get("severity") != "blocker"]

            n_sql = "SELECT * FROM nodes"
            if not include_superseded:
                n_sql += " WHERE status = 'active'"
            n_sql += " ORDER BY seq DESC LIMIT ?"
            recent_nodes = [self._row_to_node(r) for r in conn.execute(n_sql, (recent_limit,)).fetchall()]

            superseded_nodes = [
                self._row_to_node(r)
                for r in conn.execute(
                    "SELECT * FROM nodes WHERE status = 'superseded' ORDER BY seq DESC LIMIT 20"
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
            "warnings": warnings,
            "recent_nodes": recent_nodes,
            "superseded_nodes": superseded_nodes,
            "stream": stream,
            "cursors": cursors,
            "missions": missions,
        }

    def render_live_state_md(self) -> Path:
        """Auto-project compact human-readable LIVE_STATE.md (<80 lines). AIs never poll this."""
        try:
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
            tmp = self.live_state_path.with_suffix(".md.tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self.live_state_path)
        except OSError:
            pass
        return self.live_state_path
