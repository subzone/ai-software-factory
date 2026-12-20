"""SQLite-backed task state store for A2A tasks and HITL approvals."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .models import TaskState


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class TaskRecord:
    task_id: str
    context_id: str
    role: str
    action: str
    prompt: str
    state: TaskState
    message: str = ""
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    hitl_gate: str | None = None
    hitl_decision: str | None = None
    hitl_reviewer: str | None = None
    hitl_feedback: str | None = None
    approved_gates: list[str] = field(default_factory=list)
    turns_used: int = 0
    attempts: int = 0
    next_attempt_at: str | None = None
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)

    def to_a2a_result(self, model_tier: str, mattermost_channel: str) -> dict[str, Any]:
        hitl: dict[str, Any] = {"required": self.state == TaskState.INPUT_REQUIRED}
        if self.hitl_gate:
            hitl["gate"] = self.hitl_gate
            hitl["channel"] = mattermost_channel
        if self.hitl_decision:
            hitl["decision"] = self.hitl_decision
        if self.hitl_reviewer:
            hitl["reviewer"] = self.hitl_reviewer
        if self.hitl_feedback:
            hitl["feedback"] = self.hitl_feedback
        return {
            "id": self.task_id,
            "contextId": self.context_id,
            "status": {
                "state": self.state.value,
                "message": self.message,
                "timestamp": self.updated_at,
            },
            "artifacts": self.artifacts,
            "metadata": {
                "role": self.role,
                "action": self.action,
                "model_tier": model_tier,
                "turns_used": self.turns_used,
                "attempts": self.attempts,
                "next_attempt_at": self.next_attempt_at,
                "hitl": hitl,
            },
        }


class TaskStore:
    """Thread-safe SQLite store for A2A tasks."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            pathlib.Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    context_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    action TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    state TEXT NOT NULL,
                    message TEXT NOT NULL,
                    artifacts_json TEXT NOT NULL,
                    hitl_gate TEXT,
                    hitl_decision TEXT,
                    hitl_reviewer TEXT,
                    hitl_feedback TEXT,
                    approved_gates_json TEXT NOT NULL,
                    turns_used INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Migrate databases created before retries existed (PVC-backed stores).
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "attempts" not in cols:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "next_attempt_at" not in cols:
                self._conn.execute("ALTER TABLE tasks ADD COLUMN next_attempt_at TEXT")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_state_next ON tasks (state, next_attempt_at)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS llm_usage (
                    at TEXT NOT NULL, task_id TEXT, role TEXT, tier TEXT, model TEXT,
                    prompt_tokens INTEGER, completion_tokens INTEGER, cached_tokens INTEGER, tools INTEGER
                )
                """
            )

    def record_usage(self, *, task_id: str, role: str, tier: str, model: str, usage: dict[str, Any],
                     tools: int) -> None:
        details = usage.get("prompt_tokens_details") or {}
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO llm_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_utc_now(), task_id, role, tier, model, int(usage.get("prompt_tokens") or 0),
                 int(usage.get("completion_tokens") or 0),
                 int((details.get("cached_tokens") if isinstance(details, dict) else 0) or 0), tools),
            )

    def usage_summary(self, since: str = "") -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, tier, model, count(*) calls, sum(prompt_tokens) prompt_tokens, "
                "sum(completion_tokens) completion_tokens, sum(cached_tokens) cached_tokens, "
                "avg(prompt_tokens) avg_prompt FROM llm_usage WHERE at >= ? GROUP BY role, tier, model "
                "ORDER BY prompt_tokens DESC", (since,)).fetchall()
        return [dict(r) for r in rows]

    def create_task(
        self,
        role: str,
        action: str,
        prompt: str,
        context_id: str | None = None,
        task_id: str | None = None,
        state: TaskState = TaskState.SUBMITTED,
        message: str = "",
        artifacts: list[dict[str, Any]] | None = None,
        hitl_gate: str | None = None,
    ) -> TaskRecord:
        now = _utc_now()
        record = TaskRecord(
            task_id=task_id or str(uuid.uuid4()),
            context_id=context_id or str(uuid.uuid4()),
            role=role,
            action=action,
            prompt=prompt,
            state=state,
            message=message,
            artifacts=list(artifacts or []),
            hitl_gate=hitl_gate,
            created_at=now,
            updated_at=now,
        )
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO tasks (
                    task_id, context_id, role, action, prompt, state, message,
                    artifacts_json, hitl_gate, hitl_decision, hitl_reviewer,
                    hitl_feedback, approved_gates_json, turns_used, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.task_id,
                    record.context_id,
                    record.role,
                    record.action,
                    record.prompt,
                    record.state.value,
                    record.message,
                    json.dumps(record.artifacts),
                    record.hitl_gate,
                    record.hitl_decision,
                    record.hitl_reviewer,
                    record.hitl_feedback,
                    json.dumps(record.approved_gates),
                    record.turns_used,
                    record.created_at,
                    record.updated_at,
                ),
            )
        return record

    def get_task(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def update_task(
        self,
        task_id: str,
        *,
        state: TaskState | None = None,
        message: str | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        hitl_gate: str | None = None,
        clear_hitl_gate: bool = False,
        turns_used: int | None = None,
        approved_gates: list[str] | None = None,
        attempts: int | None = None,
        next_attempt_at: str | None = None,
        clear_next_attempt: bool = False,
    ) -> TaskRecord:
        existing = self.get_task(task_id)
        if existing is None:
            raise KeyError(f"Task '{task_id}' not found")
        new_state = state if state is not None else existing.state
        new_message = message if message is not None else existing.message
        new_artifacts = artifacts if artifacts is not None else existing.artifacts
        new_gate = None if clear_hitl_gate else (hitl_gate if hitl_gate is not None else existing.hitl_gate)
        new_turns = turns_used if turns_used is not None else existing.turns_used
        new_approved = approved_gates if approved_gates is not None else existing.approved_gates
        new_attempts = attempts if attempts is not None else existing.attempts
        new_next = (
            None
            if clear_next_attempt
            else (next_attempt_at if next_attempt_at is not None else existing.next_attempt_at)
        )
        now = _utc_now()

        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE tasks
                SET state = ?, message = ?, artifacts_json = ?, hitl_gate = ?,
                    turns_used = ?, approved_gates_json = ?, attempts = ?,
                    next_attempt_at = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (
                    new_state.value,
                    new_message,
                    json.dumps(new_artifacts),
                    new_gate,
                    new_turns,
                    json.dumps(new_approved),
                    new_attempts,
                    new_next,
                    now,
                    task_id,
                ),
            )
        updated = self.get_task(task_id)
        assert updated is not None
        return updated

    def record_hitl_decision(
        self,
        task_id: str,
        decision: str,
        reviewer: str,
        feedback: str = "",
    ) -> TaskRecord:
        existing = self.get_task(task_id)
        if existing is None:
            raise KeyError(f"Task '{task_id}' not found")
        approved = list(existing.approved_gates)
        if decision == "approve" and existing.hitl_gate and existing.hitl_gate not in approved:
            approved.append(existing.hitl_gate)
        now = _utc_now()
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE tasks
                SET hitl_decision = ?, hitl_reviewer = ?, hitl_feedback = ?,
                    approved_gates_json = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (
                    decision,
                    reviewer,
                    feedback,
                    json.dumps(approved),
                    now,
                    task_id,
                ),
            )
        updated = self.get_task(task_id)
        assert updated is not None
        return updated

    def list_tasks(
        self,
        *,
        role: str | None = None,
        context_id: str | None = None,
        state: TaskState | str | None = None,
        roles: list[str] | None = None,
        limit: int = 50,
    ) -> list[TaskRecord]:
        clauses: list[str] = []
        args: list[Any] = []
        if role:
            clauses.append("role = ?")
            args.append(role)
        if roles:
            clauses.append(f"role IN ({', '.join('?' for _ in roles)})")
            args.extend(roles)
        if state:
            clauses.append("state = ?")
            args.append(str(state))
        if context_id:
            clauses.append("context_id = ?")
            args.append(context_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY created_at DESC LIMIT ?",
                tuple(args),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def list_due_retries(self, roles: list[str], now: str | None = None) -> list[TaskRecord]:
        """Working tasks whose scheduled retry time has passed."""
        if not roles:
            return []
        placeholders = ", ".join("?" for _ in roles)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM tasks
                WHERE state = ? AND next_attempt_at IS NOT NULL AND next_attempt_at <= ?
                  AND role IN ({placeholders})
                ORDER BY next_attempt_at ASC
                """,
                (TaskState.WORKING.value, now or _utc_now(), *roles),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            task_id=row["task_id"],
            context_id=row["context_id"],
            role=row["role"],
            action=row["action"],
            prompt=row["prompt"],
            state=TaskState(row["state"]),
            message=row["message"],
            artifacts=json.loads(row["artifacts_json"]),
            hitl_gate=row["hitl_gate"],
            hitl_decision=row["hitl_decision"],
            hitl_reviewer=row["hitl_reviewer"],
            hitl_feedback=row["hitl_feedback"],
            approved_gates=json.loads(row["approved_gates_json"]),
            turns_used=row["turns_used"],
            attempts=row["attempts"],
            next_attempt_at=row["next_attempt_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
