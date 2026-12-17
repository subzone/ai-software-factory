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
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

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
        now = _utc_now()

        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE tasks
                SET state = ?, message = ?, artifacts_json = ?, hitl_gate = ?,
                    turns_used = ?, approved_gates_json = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (
                    new_state.value,
                    new_message,
                    json.dumps(new_artifacts),
                    new_gate,
                    new_turns,
                    json.dumps(new_approved),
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
        limit: int = 50,
    ) -> list[TaskRecord]:
        clauses: list[str] = []
        args: list[Any] = []
        if role:
            clauses.append("role = ?")
            args.append(role)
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
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
