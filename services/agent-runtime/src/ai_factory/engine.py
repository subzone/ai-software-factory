"""Bounded A2A execution loop with HITL gating and Mattermost notifications."""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from typing import Any, Callable

from .a2a_client import A2ADelegationError, A2APeerClient
from .llm import LiteLLMClient, LLMError
from .mcp_client import MCPError, MCPPermissionError, MCPToolRouter
from .models import HITLGateType, RoleConfig, TaskState
from .prompts import build_system_prompt
from .registry import GATED_ACTIONS, RoleRegistry
from .store import TaskRecord, TaskStore

BridgeNotifyFn = Callable[[dict[str, Any]], None]


def make_http_bridge_notifier(bridge_url: str, timeout: int = 5) -> BridgeNotifyFn:
    target = f"{bridge_url.rstrip('/')}/events/task"

    def _notify(payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            target,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout):
                return
        except urllib.error.URLError:
            # Bridge notification is best-effort so core A2A tasks never crash if chat is offline.
            return

    return _notify


class AgentExecutor:
    """Runs bounded tool-calling turns and pauses cleanly at HITL gates."""

    def __init__(
        self,
        *,
        registry: RoleRegistry,
        store: TaskStore,
        llm_client: LiteLLMClient,
        mcp_router: MCPToolRouter,
        a2a_client: A2APeerClient,
        bridge_notifier: BridgeNotifyFn | None = None,
        max_context_tasks: int = 20,
    ) -> None:
        self.registry = registry
        self.store = store
        self.llm_client = llm_client
        self.mcp_router = mcp_router
        self.a2a_client = a2a_client
        self.bridge_notifier = bridge_notifier
        self.max_context_tasks = max(1, int(max_context_tasks))

    def submit_task(self, role_id: str, params: dict[str, Any]) -> TaskRecord:
        role = self._require_role(role_id)
        action = str(params.get("action") or "execute").strip().lower()
        prompt = str(params.get("prompt") or params.get("summary") or "").strip()
        context_id = str(params.get("contextId") or "") or None
        task_id = str(params.get("id") or "") or None
        artifacts = list(params.get("artifacts") or [])

        if context_id:
            existing = self.store.list_tasks(
                context_id=context_id, limit=self.max_context_tasks + 1
            )
            if len(existing) >= self.max_context_tasks:
                halted = self.store.create_task(
                    role=role.role,
                    action=action,
                    prompt=prompt,
                    context_id=context_id,
                    task_id=task_id,
                    state=TaskState.INPUT_REQUIRED,
                    message=(
                        f"Circuit breaker triggered: context '{context_id}' reached "
                        f"{self.max_context_tasks} tasks. Human review required."
                    ),
                    artifacts=artifacts,
                    hitl_gate=HITLGateType.STRATEGIC_PIVOT.value,
                )
                self._notify(role, halted)
                return halted

        gate = self._resolve_gate(action, role)
        if gate is not None:
            record = self.store.create_task(
                role=role.role,
                action=action,
                prompt=prompt,
                context_id=context_id,
                task_id=task_id,
                state=TaskState.INPUT_REQUIRED,
                message=(
                    f"Human-in-the-Loop approval required for gate '{gate}' "
                    f"in #{role.mattermost_channel}."
                ),
                artifacts=artifacts,
                hitl_gate=gate,
            )
            self._notify(role, record)
            return record

        record = self.store.create_task(
            role=role.role,
            action=action,
            prompt=prompt,
            context_id=context_id,
            task_id=task_id,
            state=TaskState.WORKING,
            message=f"Executing with {role.display_name}.",
            artifacts=artifacts,
        )
        self._notify(role, record)
        if bool(params.get("async")):
            threading.Thread(
                target=self._run_loop_safe,
                args=(role, record),
                daemon=True,
            ).start()
            return record
        return self._run_loop(role, record)

    def _run_loop_safe(self, role: RoleConfig, record: TaskRecord) -> None:
        """Execute _run_loop in a background thread and persist unexpected errors."""
        try:
            self._run_loop(role, record)
        except Exception as exc:  # noqa: BLE001
            print(
                f"Background agent task {record.task_id} ({role.role}) failed: {exc}",
                file=sys.stderr,
            )
            failed = self.store.update_task(
                record.task_id,
                state=TaskState.FAILED,
                message=f"Background execution failed: {exc}",
                artifacts=record.artifacts,
                turns_used=record.turns_used,
            )
            self._notify(role, failed)

    def resume_task(
        self,
        task_id: str,
        *,
        decision: str,
        reviewer: str,
        feedback: str = "",
    ) -> TaskRecord:
        record = self.store.get_task(task_id)
        if record is None:
            raise KeyError(f"Task '{task_id}' not found")
        role = self._require_role(record.role)

        normalized = decision.strip().lower()
        if normalized not in {"approve", "request_changes", "reject"}:
            raise ValueError(f"Unsupported HITL decision: {decision}")

        record = self.store.record_hitl_decision(
            task_id,
            decision=normalized,
            reviewer=reviewer,
            feedback=feedback,
        )

        if normalized == "reject":
            record = self.store.update_task(
                task_id,
                state=TaskState.CANCELED,
                message=f"Rejected by {reviewer}: {feedback or 'no reason provided'}",
                clear_hitl_gate=True,
            )
            self._notify(role, record)
            return record

        if normalized == "request_changes":
            updated_prompt = f"{record.prompt}\n\n[Human feedback from {reviewer}]: {feedback}".strip()
            record = self.store.update_task(
                task_id,
                state=TaskState.WORKING,
                message=f"Changes requested by {reviewer}; re-running {role.display_name}.",
                clear_hitl_gate=True,
            )
            # Re-run with feedback context appended
            record.prompt = updated_prompt
            self._notify(role, record)
            return self._run_loop(role, record)

        # Approved
        record = self.store.update_task(
            task_id,
            state=TaskState.WORKING,
            message=f"Gate '{record.hitl_gate}' approved by {reviewer}; continuing.",
            clear_hitl_gate=True,
        )
        self._notify(role, record)
        return self._run_loop(role, record)

    def cancel_task(self, task_id: str, reason: str = "Canceled by caller") -> TaskRecord:
        record = self.store.get_task(task_id)
        if record is None:
            raise KeyError(f"Task '{task_id}' not found")
        role = self._require_role(record.role)
        updated = self.store.update_task(
            task_id,
            state=TaskState.CANCELED,
            message=reason,
            clear_hitl_gate=True,
        )
        self._notify(role, updated)
        return updated

    def _run_loop(self, role: RoleConfig, record: TaskRecord) -> TaskRecord:
        mcp_tools, tool_owners = self.mcp_router.list_tools_for_role(role)
        tools = list(mcp_tools)
        if role.a2a_peers:
            tools.append(self._delegate_tool_schema(role))

        user_payload = {
            "task_id": record.task_id,
            "context_id": record.context_id,
            "action": record.action,
            "prompt": record.prompt,
            "approved_gates": record.approved_gates,
            "artifacts": record.artifacts,
        }
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt(role)},
            {"role": "user", "content": json.dumps(user_payload)},
        ]
        artifacts = list(record.artifacts)
        turns = record.turns_used

        while turns < role.max_turns:
            turns += 1
            try:
                response = self.llm_client.chat_completion(
                    model_tier=role.model_tier,
                    messages=messages,
                    tools=tools or None,
                    trace_id=record.context_id,
                    role=role.role,
                )
            except LLMError as exc:
                failed = self.store.update_task(
                    record.task_id,
                    state=TaskState.FAILED,
                    message=str(exc),
                    artifacts=artifacts,
                    turns_used=turns,
                )
                self._notify(role, failed)
                return failed

            if not response.tool_calls:
                artifacts.append(
                    {
                        "type": "summary",
                        "role": role.role,
                        "text": response.content,
                    }
                )
                completed = self.store.update_task(
                    record.task_id,
                    state=TaskState.COMPLETED,
                    message=response.content or f"{role.display_name} completed task.",
                    artifacts=artifacts,
                    turns_used=turns,
                )
                self._notify(role, completed)
                return completed

            messages.append(
                {
                    "role": "assistant",
                    "content": response.content,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments),
                            },
                        }
                        for tc in response.tool_calls
                    ],
                }
            )

            for tc in response.tool_calls:
                gate = self._resolve_gate(tc.name, role)
                if gate is not None and gate not in record.approved_gates:
                    paused = self.store.update_task(
                        record.task_id,
                        state=TaskState.INPUT_REQUIRED,
                        message=(
                            f"Paused before '{tc.name}' for HITL gate '{gate}' "
                            f"in #{role.mattermost_channel}."
                        ),
                        artifacts=artifacts,
                        hitl_gate=gate,
                        turns_used=turns,
                    )
                    self._notify(role, paused)
                    return paused

                tool_output = self._execute_tool(
                    role=role,
                    record=record,
                    tool_name=tc.name,
                    arguments=tc.arguments,
                    tool_owners=tool_owners,
                    artifacts=artifacts,
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": json.dumps(tool_output),
                    }
                )

        escalated = self.store.update_task(
            record.task_id,
            state=TaskState.INPUT_REQUIRED,
            message=f"Turn limit ({role.max_turns}) reached; human guidance requested.",
            artifacts=artifacts,
            hitl_gate=HITLGateType.STRATEGIC_PIVOT.value,
            turns_used=turns,
        )
        self._notify(role, escalated)
        return escalated

    def _execute_tool(
        self,
        *,
        role: RoleConfig,
        record: TaskRecord,
        tool_name: str,
        arguments: dict[str, Any],
        tool_owners: dict[str, str],
        artifacts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if tool_name == "delegate_a2a":
            target_role = str(arguments.get("target_role") or "")
            action = str(arguments.get("action") or "execute")
            summary = str(arguments.get("summary") or "")
            handoff_artifacts = list(arguments.get("artifacts") or artifacts)
            try:
                res = self.a2a_client.delegate(
                    sender=role,
                    target_role=target_role,
                    context_id=record.context_id,
                    action=action,
                    summary=summary,
                    artifacts=handoff_artifacts,
                )
                artifacts.append(
                    {
                        "type": "a2a_handoff",
                        "from": role.role,
                        "to": target_role,
                        "task_id": res.get("id"),
                        "state": (res.get("status") or {}).get("state"),
                    }
                )
                return {"ok": True, "delegation": res}
            except A2ADelegationError as exc:
                return {"ok": False, "error": str(exc)}

        try:
            res = self.mcp_router.call_tool(
                role,
                tool_name,
                arguments,
                tool_owners=tool_owners,
            )
            artifacts.append({"type": "tool_result", "tool": tool_name, "result": res})
            return {"ok": True, "result": res}
        except (MCPPermissionError, MCPError) as exc:
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _delegate_tool_schema(role: RoleConfig) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": "delegate_a2a",
                "description": "Delegate a sub-task to an allowed peer agent via A2A.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target_role": {
                            "type": "string",
                            "enum": list(role.a2a_peers),
                        },
                        "action": {"type": "string"},
                        "summary": {"type": "string"},
                        "artifacts": {"type": "array", "items": {"type": "object"}},
                    },
                    "required": ["target_role", "action", "summary"],
                },
            },
        }

    @staticmethod
    def _resolve_gate(action: str, role: RoleConfig) -> str | None:
        normalized = action.strip().lower()
        gate = GATED_ACTIONS.get(normalized)
        if gate is not None:
            return gate.value
        if normalized in role.hitl_gates:
            return normalized
        return None

    def _require_role(self, role_id: str) -> RoleConfig:
        cfg = self.registry.get(role_id)
        if cfg is None:
            raise KeyError(f"Unknown role: {role_id}")
        return cfg

    def _notify(self, role: RoleConfig, record: TaskRecord) -> None:
        if self.bridge_notifier is None:
            return
        payload = record.to_a2a_result(role.model_tier, role.mattermost_channel)
        payload["channel"] = role.mattermost_channel
        payload["display_name"] = role.display_name
        self.bridge_notifier(payload)
