"""Weaviate-backed institutional memory with automatic SQLite fallback."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

VALID_KINDS = frozenset({"prd", "adr", "postmortem", "runbook", "convention", "finops_report"})

HttpFn = Callable[[str, str, dict[str, str], dict[str, Any] | None, int], tuple[int, Any]]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _urllib_http(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None,
    timeout: int,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except (urllib.error.HTTPError, urllib.error.URLError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            body = exc.read().decode("utf-8", errors="replace")
            return exc.code, {"error": body}
        return 503, {"error": str(exc)}


class MemoryBackend:
    """Stores and searches factory knowledge in Weaviate (or local SQLite fallback)."""

    def __init__(
        self,
        *,
        weaviate_url: str = "",
        db_path: str = ":memory:",
        transport: HttpFn | None = None,
        timeout: int = 10,
    ) -> None:
        self.weaviate_url = weaviate_url.rstrip("/")
        self.db_path = db_path
        self._http = transport or _urllib_http
        self._timeout = timeout
        if db_path != ":memory:":
            pathlib.Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_sqlite()

    def _init_sqlite(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    author_role TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def store(
        self,
        *,
        kind: str,
        title: str,
        summary: str,
        source_url: str = "",
        author_role: str = "pm-orchestrator",
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_kind = kind.strip().lower()
        if clean_kind not in VALID_KINDS:
            raise ValueError(
                f"Invalid memory kind '{kind}'. Allowed: {sorted(VALID_KINDS)}"
            )

        mem_id = str(uuid.uuid4())
        created_at = _utc_now()
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        props = {
            "kind": clean_kind,
            "title": title,
            "summary": summary,
            "source_url": source_url,
            "author_role": author_role,
            "tags": clean_tags,
            "created_at": created_at,
        }

        backend_used = "sqlite"
        if self.weaviate_url:
            status, _ = self._http(
                "POST",
                f"{self.weaviate_url}/v1/objects",
                {"Content-Type": "application/json"},
                {"class": "FactoryMemory", "id": mem_id, "properties": props},
                self._timeout,
            )
            if 200 <= status < 300:
                backend_used = "weaviate"

        # Always keep local SQLite copy as fast fallback/cache
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO memories (id, kind, title, summary, source_url, author_role, tags_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mem_id,
                    clean_kind,
                    title,
                    summary,
                    source_url,
                    author_role,
                    json.dumps(clean_tags),
                    created_at,
                ),
            )

        return {"id": mem_id, "backend": backend_used, **props}

    def search(
        self,
        *,
        query: str,
        kind: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        clean_kind = kind.strip().lower() if kind else None
        if clean_kind and clean_kind not in VALID_KINDS:
            raise ValueError(f"Invalid memory kind '{kind}'. Allowed: {sorted(VALID_KINDS)}")

        capped_limit = max(1, min(int(limit), 50))
        if self.weaviate_url:
            gql = self._build_graphql_search(query=query, kind=clean_kind, limit=capped_limit)
            status, body = self._http(
                "POST",
                f"{self.weaviate_url}/v1/graphql",
                {"Content-Type": "application/json"},
                {"query": gql},
                self._timeout,
            )
            if 200 <= status < 300 and isinstance(body, dict):
                items = (((body.get("data") or {}).get("Get")) or {}).get("FactoryMemory")
                if isinstance(items, list):
                    return {"backend": "weaviate", "count": len(items), "items": items}

        like_q = f"%{query.strip()}%"
        clauses = ["(title LIKE ? OR summary LIKE ? OR tags_json LIKE ?)"]
        args: list[Any] = [like_q, like_q, like_q]
        if clean_kind:
            clauses.append("kind = ?")
            args.append(clean_kind)
        args.append(capped_limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                tuple(args),
            ).fetchall()
        items = [self._row_to_dict(r) for r in rows]
        return {"backend": "sqlite", "count": len(items), "items": items}

    def list_recent(self, *, kind: str | None = None, limit: int = 10) -> dict[str, Any]:
        clean_kind = kind.strip().lower() if kind else None
        if clean_kind and clean_kind not in VALID_KINDS:
            raise ValueError(f"Invalid memory kind '{kind}'. Allowed: {sorted(VALID_KINDS)}")
        capped_limit = max(1, min(int(limit), 50))
        args: list[Any] = []
        where = ""
        if clean_kind:
            where = "WHERE kind = ?"
            args.append(clean_kind)
        args.append(capped_limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM memories {where} ORDER BY created_at DESC LIMIT ?",
                tuple(args),
            ).fetchall()
        items = [self._row_to_dict(r) for r in rows]
        return {"backend": "sqlite", "count": len(items), "items": items}

    @staticmethod
    def _build_graphql_search(*, query: str, kind: str | None, limit: int) -> str:
        safe_q = query.replace('"', '\\"')
        where_clause = ""
        if kind:
            where_clause = f'where: {{ path: ["kind"], operator: Equal, valueText: "{kind}" }}, '
        return (
            "{ Get { FactoryMemory("
            f'{where_clause}bm25: {{ query: "{safe_q}" }}, limit: {limit}'
            ") { kind title summary source_url author_role tags created_at } } }"
        )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "kind": row["kind"],
            "title": row["title"],
            "summary": row["summary"],
            "source_url": row["source_url"],
            "author_role": row["author_role"],
            "tags": json.loads(row["tags_json"]),
            "created_at": row["created_at"],
        }
