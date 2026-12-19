"""Mattermost REST v4 client, SQLite thread store, and interactive HITL cards."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import threading
import urllib.error
import urllib.request
from typing import Any, Callable

HttpTransportFn = Callable[[str, str, dict[str, str], dict[str, Any] | None, int], tuple[int, dict[str, Any]]]


def _urllib_http(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None,
    timeout: int,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body) if body else {}
        except json.JSONDecodeError:
            parsed = {"error": body}
        return exc.code, parsed


class ThreadStore:
    """Persists context_id -> Mattermost root_post_id so each ticket stays in one thread."""

    def __init__(self, db_path: str = ":memory:") -> None:
        if db_path != ":memory:":
            pathlib.Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS threads (
                context_id TEXT PRIMARY KEY,
                channel_name TEXT NOT NULL,
                root_post_id TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS boards (board_key TEXT PRIMARY KEY, post_id TEXT NOT NULL)"
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS active_incidents (
                context_id TEXT PRIMARY KEY,
                active INTEGER NOT NULL
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_root_post(self, context_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT root_post_id FROM threads WHERE context_id = ?",
                (context_id,),
            ).fetchone()
        return str(row[0]) if row else None

    def set_root_post_if_absent(self, context_id: str, channel_name: str, post_id: str) -> str:
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT root_post_id FROM threads WHERE context_id = ?",
                (context_id,),
            ).fetchone()
            if row:
                return str(row[0])
            self._conn.execute(
                "INSERT INTO threads (context_id, channel_name, root_post_id) VALUES (?, ?, ?)",
                (context_id, channel_name, post_id),
            )
            return post_id

    def get_board(self, board_key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT post_id FROM boards WHERE board_key = ?", (board_key,)
            ).fetchone()
        return str(row[0]) if row else None

    def set_board(self, board_key: str, post_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO boards (board_key, post_id) VALUES (?, ?)", (board_key, post_id)
            )

    def is_incident_active(self, context_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT active FROM active_incidents WHERE context_id = ?",
                (context_id,),
            ).fetchone()
        return bool(row and row[0] == 1)

    def set_incident_active(self, context_id: str, active: bool) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO active_incidents (context_id, active) VALUES (?, ?)
                ON CONFLICT(context_id) DO UPDATE SET active = excluded.active
                """,
                (context_id, 1 if active else 0),
            )


def build_hitl_attachments(
    *,
    task_id: str,
    context_id: str,
    role: str,
    gate: str,
    summary: str,
    callback_url: str,
    callback_token: str = "",
) -> list[dict[str, Any]]:
    action_url = f"{callback_url.rstrip('/')}/callbacks/mattermost/action"
    base_ctx = {
        "task_id": task_id,
        "context_id": context_id,
        "role": role,
        "gate": gate,
        "token": callback_token,
    }
    return [
        {
            "fallback": f"HITL gate '{gate}' requires human decision for task {task_id}",
            "color": "#F59E0B",
            "title": f"Human Approval Required: {gate}",
            "text": summary,
            "actions": [
                {
                    "id": "approve",
                    "name": "Approve",
                    "style": "good",
                    "integration": {
                        "url": action_url,
                        "context": {**base_ctx, "decision": "approve"},
                    },
                },
                {
                    "id": "requestchanges",
                    "name": "Request Changes",
                    "style": "default",
                    "integration": {
                        "url": action_url,
                        "context": {**base_ctx, "decision": "request_changes"},
                    },
                },
                {
                    "id": "reject",
                    "name": "Reject",
                    "style": "danger",
                    "integration": {
                        "url": action_url,
                        "context": {**base_ctx, "decision": "reject"},
                    },
                },
            ],
        }
    ]


class MattermostClient:
    """Posts threaded messages & HITL cards to Mattermost REST API v4."""

    def __init__(
        self,
        base_url: str,
        bot_token: str = "",
        team_name: str = "ai-factory",
        channel_ids: dict[str, str] | None = None,
        transport: HttpTransportFn | None = None,
        timeout: int = 10,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.bot_token = bot_token
        self.team_name = team_name
        self._channel_ids = dict(channel_ids or {})
        self._transport = transport or _urllib_http
        self._timeout = timeout

    def _auth(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.bot_token:
            headers["Authorization"] = f"Bearer {self.bot_token}"
        return headers

    def ensure_channel(self, channel_name: str, purpose: str = "") -> str:
        """Channel id for a name, creating a public channel if it does not exist yet."""
        clean = channel_name.lstrip("#")
        resolved = self.resolve_channel_id(clean)
        if resolved != clean or not self.bot_token:
            return resolved
        status, team = self._transport(
            "GET", f"{self.base_url}/api/v4/teams/name/{self.team_name}", self._auth(), None, self._timeout
        )
        if status >= 400 or not team.get("id"):
            return clean
        status, body = self._transport(
            "POST",
            f"{self.base_url}/api/v4/channels",
            self._auth(),
            {"team_id": team["id"], "name": clean, "display_name": clean.replace("-", " ").title(),
             "type": "O", "purpose": purpose[:250]},
            self._timeout,
        )
        if 200 <= status < 300 and body.get("id"):
            self._channel_ids[clean] = str(body["id"])
            return self._channel_ids[clean]
        return clean

    def patch_post(self, post_id: str, message: str) -> int:
        status, _ = self._transport(
            "PUT", f"{self.base_url}/api/v4/posts/{post_id}/patch", self._auth(),
            {"message": message}, self._timeout,
        )
        return status

    def pin_post(self, post_id: str) -> None:
        self._transport("POST", f"{self.base_url}/api/v4/posts/{post_id}/pin", self._auth(), None, self._timeout)

    def resolve_channel_id(self, channel_name: str) -> str:
        clean = channel_name.lstrip("#")
        if clean in self._channel_ids:
            return self._channel_ids[clean]
        if not self.bot_token:
            return clean
        url = f"{self.base_url}/api/v4/teams/name/{self.team_name}/channels/name/{clean}"
        status, body = self._transport(
            "GET",
            url,
            {"Authorization": f"Bearer {self.bot_token}"},
            None,
            self._timeout,
        )
        if 200 <= status < 300 and body.get("id"):
            self._channel_ids[clean] = str(body["id"])
            return self._channel_ids[clean]
        return clean

    def post_message(
        self,
        *,
        channel_name: str,
        message: str,
        root_id: str | None = None,
        role_display_name: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        channel_id = self.resolve_channel_id(channel_name)
        payload: dict[str, Any] = {
            "channel_id": channel_id,
            "message": message,
        }
        if root_id:
            payload["root_id"] = root_id
        props: dict[str, Any] = {}
        if role_display_name:
            props["override_username"] = role_display_name
        if attachments:
            props["attachments"] = attachments
        if props:
            payload["props"] = props

        headers = {"Content-Type": "application/json"}
        if self.bot_token:
            headers["Authorization"] = f"Bearer {self.bot_token}"
        status, body = self._transport(
            "POST",
            f"{self.base_url}/api/v4/posts",
            headers,
            payload,
            self._timeout,
        )
        if status >= 400:
            raise RuntimeError(f"Mattermost post failed ({status}): {body}")
        return body
