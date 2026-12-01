"""Owner-scoped immutable ledger with atomic configuration/decision commits."""

import json
import sqlite3
from datetime import datetime, timezone
from quant_engine.dashboard.store import SQLiteStore, Conflict, Unavailable


class TerminalStore:
    def __init__(self, dashboard):
        self.db = dashboard
        self.local = isinstance(dashboard, SQLiteStore)
        if self.local:
            with self.db.connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS qe_terminal_records (owner TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, parent TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(owner,kind,id))"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS qe_terminal_parent ON qe_terminal_records(owner,kind,parent,created_at)"
                )

    def get(self, owner, token, kind, id):
        rows = self.list(owner, token, kind, id=id, limit=1)
        return rows[0] if rows else None

    def list(self, owner, token, kind, parent=None, id=None, limit=500, offset=0):
        if self.local:
            query, args = (
                "SELECT id,parent,payload,created_at FROM qe_terminal_records WHERE owner=? AND kind=?",
                [owner, kind],
            )
            for key, value in [("parent", parent), ("id", id)]:
                if value is not None:
                    query += " AND " + key + "=?"
                    args.append(value)
            with self.db.connect() as conn:
                rows = conn.execute(
                    query + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?", args + [limit, offset]
                ).fetchall()
            return [
                dict(id=r[0], parent=r[1], payload=json.loads(r[2]), created_at=r[3])
                for r in rows
            ]
        params = {
            "owner": "eq." + owner,
            "kind": "eq." + kind,
            "order": "created_at.desc,id.desc",
            "limit": limit,
            "offset": offset,
        }
        for key, value in [("parent", parent), ("id", id)]:
            if value is not None:
                params[key] = "eq." + value
        return self.db.request(
            "GET", "/rest/v1/qe_terminal_records", token, params=params
        ).json()

    def commit(
        self,
        owner,
        token,
        rows,
        expected=None,
        state=None,
        reason="Recommendation review",
    ):
        if not self.local:
            return self.db.request(
                "POST",
                "/rest/v1/rpc/qe_terminal_commit",
                token,
                json={
                    "p_expected": expected,
                    "p_state": state.model_dump(mode="json") if state else None,
                    "p_reason": reason,
                    "p_records": rows,
                },
            ).json()
        try:
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                version = conn.execute(
                    "SELECT COALESCE(MAX(version),0) FROM qe_versions WHERE owner=?",
                    (owner,),
                ).fetchone()[0]
                if expected is not None and version != expected:
                    raise Conflict()
                now = datetime.now(timezone.utc).isoformat()
                if state is not None:
                    conn.execute(
                        "INSERT INTO qe_versions VALUES (?,?,?,?,?)",
                        (owner, version + 1, state.model_dump_json(), reason, now),
                    )
                for row in rows:
                    conn.execute(
                        "INSERT INTO qe_terminal_records VALUES (?,?,?,?,?,?)",
                        (
                            owner,
                            row["kind"],
                            row["id"],
                            row.get("parent", ""),
                            json.dumps(row["payload"], allow_nan=False),
                            now,
                        ),
                    )
        except sqlite3.IntegrityError:
            raise Conflict() from None
        except sqlite3.Error:
            raise Unavailable() from None
        return {"configuration_version": version + (state is not None)}
