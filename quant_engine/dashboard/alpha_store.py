"""Owner-scoped storage adapter for Alpha Center research state (SQLite local + Supabase REST)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Sequence
from uuid import uuid4

from quant_engine.dashboard.store import Conflict, SQLiteStore, Unavailable

ENTITY_TABLES: dict[str, str] = {
    "source": "qe_academic_sources",
    "hypothesis": "qe_research_hypotheses",
    "alpha": "qe_alpha_definitions",
    "experiment": "qe_experiment_results",
    "daily_return": "qe_daily_alpha_returns",
    "correlation": "qe_correlation_matrices",
    "allocation": "qe_allocation_history",
    "approval": "qe_validation_approvals",
}

ENTITY_ID_COLS: dict[str, str] = {
    "source": "source_id",
    "hypothesis": "hypothesis_id",
    "alpha": "alpha_id",
    "experiment": "experiment_id",
    "daily_return": "trade_date",
    "correlation": "matrix_id",
    "allocation": "allocation_id",
    "approval": "approval_id",
}

SNAPSHOT_KINDS: frozenset[str] = frozenset(
    {
        "budget",
        "budget_usage",
        "return_matrix",
        "benchmark_returns",
        "regime_by_date",
        "dataset_meta",
    }
)


def _strip_owner(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k != "owner"}


class AlphaStore:
    """Persists Alpha Center snapshots, experiment runs, daily returns, and allocation history."""

    def __init__(self, dashboard_store) -> None:
        self.db = dashboard_store
        self.local = isinstance(dashboard_store, SQLiteStore)
        if self.local:
            with self.db.connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS qe_alpha_records ("
                    "owner TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, "
                    "payload TEXT NOT NULL, created_at TEXT NOT NULL, "
                    "PRIMARY KEY(owner, kind, id))"
                )

    def get(self, owner: str, token: str, kind: str, record_id: str) -> dict[str, Any] | None:
        if kind in SNAPSHOT_KINDS:
            return self.get_latest_snapshot(owner, token, kind)
        if self.local:
            with self.db.connect() as conn:
                row = conn.execute(
                    "SELECT payload, created_at FROM qe_alpha_records WHERE owner=? AND kind=? AND id=?",
                    (owner, kind, record_id),
                ).fetchone()
            return {"id": record_id, "payload": json.loads(row[0]), "created_at": row[1]} if row else None
        table = self._supabase_table(kind)
        id_col = self._supabase_id_col(kind)
        rows = self.db.request(
            "GET",
            f"/rest/v1/{table}",
            token,
            params={"owner": "eq." + owner, id_col: "eq." + record_id, "limit": 1},
        ).json()
        return (
            {"id": record_id, "payload": _strip_owner(rows[0]), "created_at": rows[0].get("created_at")}
            if rows
            else None
        )

    def get_latest_snapshot(self, owner: str, token: str, kind: str) -> dict[str, Any] | None:
        if kind not in SNAPSHOT_KINDS:
            raise ValueError(f"Unsupported Alpha Center snapshot kind: {kind!r}")
        if self.local:
            with self.db.connect() as conn:
                row = conn.execute(
                    "SELECT id, payload, created_at FROM qe_alpha_records "
                    "WHERE owner=? AND kind=? ORDER BY created_at DESC LIMIT 1",
                    (owner, kind),
                ).fetchone()
            return {"id": row[0], "payload": json.loads(row[1]), "created_at": row[2]} if row else None
        rows = self.db.request(
            "GET",
            "/rest/v1/qe_alpha_state_snapshots",
            token,
            params={
                "owner": "eq." + owner,
                "kind": "eq." + kind,
                "order": "created_at.desc",
                "limit": 1,
            },
        ).json()
        if not rows:
            return None
        row = rows[0]
        return {
            "id": str(row.get("snapshot_id", "")),
            "payload": row.get("payload", {}),
            "created_at": row.get("created_at"),
        }

    def save_snapshot(
        self,
        owner: str,
        token: str,
        kind: str,
        payload: dict[str, Any],
        snapshot_id: str | None = None,
    ) -> str:
        if kind not in SNAPSHOT_KINDS:
            raise ValueError(f"Unsupported Alpha Center snapshot kind: {kind!r}")
        sid = snapshot_id or f"{kind}-{uuid4().hex[:12]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        if self.local:
            try:
                with self.db.connect() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO qe_alpha_records VALUES (?,?,?,?,?)",
                        (owner, kind, sid, json.dumps(payload, allow_nan=False), now_iso),
                    )
            except sqlite3.Error as exc:
                raise Unavailable() from exc
            return sid
        self.db.request(
            "POST",
            "/rest/v1/qe_alpha_state_snapshots",
            token,
            json={
                "owner": owner,
                "snapshot_id": sid,
                "kind": kind,
                "payload": payload,
            },
        )
        return sid

    def list(self, owner: str, token: str, kind: str, limit: int = 100) -> list[dict[str, Any]]:
        if self.local:
            with self.db.connect() as conn:
                rows = conn.execute(
                    "SELECT id, payload, created_at FROM qe_alpha_records "
                    "WHERE owner=? AND kind=? ORDER BY created_at DESC LIMIT ?",
                    (owner, kind, limit),
                ).fetchall()
            return [{"id": r[0], "payload": json.loads(r[1]), "created_at": r[2]} for r in rows]
        if kind in SNAPSHOT_KINDS:
            rows = self.db.request(
                "GET",
                "/rest/v1/qe_alpha_state_snapshots",
                token,
                params={
                    "owner": "eq." + owner,
                    "kind": "eq." + kind,
                    "order": "created_at.desc",
                    "limit": limit,
                },
            ).json()
            return [
                {
                    "id": str(r.get("snapshot_id", "")),
                    "payload": r.get("payload", {}),
                    "created_at": r.get("created_at"),
                }
                for r in rows
            ]
        table = self._supabase_table(kind)
        id_col = self._supabase_id_col(kind)
        rows = self.db.request(
            "GET",
            f"/rest/v1/{table}",
            token,
            params={"owner": "eq." + owner, "order": "created_at.desc", "limit": limit},
        ).json()
        return [
            {"id": str(r.get(id_col, "")), "payload": _strip_owner(r), "created_at": r.get("created_at")}
            for r in rows
        ]

    def upsert_local_or_append(
        self,
        owner: str,
        token: str,
        kind: str,
        record_id: str,
        payload: dict[str, Any],
    ) -> None:
        if kind in SNAPSHOT_KINDS:
            self.save_snapshot(owner, token, kind, payload)
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        if self.local:
            try:
                with self.db.connect() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO qe_alpha_records VALUES (?,?,?,?,?)",
                        (owner, kind, record_id, json.dumps(payload, allow_nan=False), now_iso),
                    )
            except sqlite3.Error as exc:
                raise Unavailable() from exc
            return
        table = self._supabase_table(kind)
        body = {"owner": owner, **payload}
        try:
            self.db.request("POST", f"/rest/v1/{table}", token, json=body)
        except Conflict:
            return

    def append_many(
        self,
        owner: str,
        token: str,
        kind: str,
        records: Sequence[tuple[str, dict[str, Any]]],
        chunk_size: int = 500,
    ) -> None:
        if not records:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        if self.local:
            try:
                with self.db.connect() as conn:
                    conn.executemany(
                        "INSERT OR REPLACE INTO qe_alpha_records VALUES (?,?,?,?,?)",
                        [
                            (owner, kind, rec_id, json.dumps(payload, allow_nan=False), now_iso)
                            for rec_id, payload in records
                        ],
                    )
            except sqlite3.Error as exc:
                raise Unavailable() from exc
            return
        if kind in SNAPSHOT_KINDS:
            for rec_id, payload in records:
                self.save_snapshot(owner, token, kind, payload, snapshot_id=rec_id)
            return
        table = self._supabase_table(kind)
        for start in range(0, len(records), chunk_size):
            batch = [{"owner": owner, **payload} for _, payload in records[start : start + chunk_size]]
            try:
                self.db.request("POST", f"/rest/v1/{table}", token, json=batch)
            except Conflict:
                for _, payload in records[start : start + chunk_size]:
                    try:
                        self.db.request("POST", f"/rest/v1/{table}", token, json={"owner": owner, **payload})
                    except Conflict:
                        continue

    def append_immutable(
        self,
        owner: str,
        token: str,
        kind: str,
        record_id: str,
        payload: dict[str, Any],
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        if self.local:
            try:
                with self.db.connect() as conn:
                    conn.execute(
                        "INSERT INTO qe_alpha_records VALUES (?,?,?,?,?)",
                        (owner, kind, record_id, json.dumps(payload, allow_nan=False), now_iso),
                    )
            except sqlite3.IntegrityError:
                raise Conflict() from None
            except sqlite3.Error as exc:
                raise Unavailable() from exc
            return
        table = self._supabase_table(kind)
        self.db.request("POST", f"/rest/v1/{table}", token, json={"owner": owner, **payload})

    @staticmethod
    def _supabase_table(kind: str) -> str:
        if kind in ENTITY_TABLES:
            return ENTITY_TABLES[kind]
        if kind in SNAPSHOT_KINDS:
            return "qe_alpha_state_snapshots"
        raise ValueError(f"Unsupported Alpha Center record kind: {kind!r}")

    @staticmethod
    def _supabase_id_col(kind: str) -> str:
        if kind in ENTITY_ID_COLS:
            return ENTITY_ID_COLS[kind]
        if kind in SNAPSHOT_KINDS:
            return "snapshot_id"
        raise ValueError(f"Unsupported Alpha Center record kind: {kind!r}")
