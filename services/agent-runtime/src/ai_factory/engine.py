"""Bounded A2A execution loop with HITL gating, retries and Mattermost notifications."""

from __future__ import annotations

import json
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .a2a_client import A2ADelegationError, A2APeerClient
from .llm import LiteLLMClient, LLMError, LLMTransientError, TRUNCATED_ARGS
from .mcp_client import MCPError, MCPPermissionError, MCPToolRouter
from .models import HITLGateType, RoleConfig, TaskState
from .prompts import build_system_prompt
from .registry import GATED_ACTIONS, RoleRegistry
from .store import TaskRecord, TaskStore

BridgeNotifyFn = Callable[[dict[str, Any]], None]

# Artifacts that are raw tool output: kept as short previews, never forwarded on handoff.
_TOOL_ARTIFACT_TYPES = frozenset({"tool_result", "tool_error"})

RESUME_NOTE = (
    "This task was interrupted (runtime restart) or is being retried after a temporary "
    "LLM failure. 'artifacts' lists the steps already completed. Check the current state "
    "in Jira/GitHub/Confluence before acting and do not repeat side effects that already "
    "happened (issues, branches, PRs, pages, handoffs)."
)


# Tool calls worth a progress line in the work item's Mattermost thread.
PROGRESS_TOOLS: dict[str, str] = {
    "create_pull_request": "opened a pull request",
    "push_files": "pushed a commit",
    "create_or_update_file": "committed a file",
    "create_branch": "created a branch",
    "create_issue": "created a GitHub issue",
    "add_issue_comment": "commented on GitHub",
    "jira_create_issue": "created a Jira issue",
    "jira_transition_issue": "moved a Jira issue",
    "jira_add_comment": "commented on Jira",
    "jira_update_issue": "updated a Jira issue",
    "confluence_create_page": "created a Confluence page",
    "confluence_update_page": "updated a Confluence page",
}
_LINK_RE = re.compile(
    r"https://(?:github\.com/[\w.-]+/[\w.-]+/(?:pull|issues|commit)/\w+"
    r"|[\w.-]+\.atlassian\.net/(?:browse/[A-Z][A-Z0-9]+-\d+|wiki/[^\s\"'\\]+))"
)
_DETAIL_ARGS = ("issue_key", "branch", "title", "summary", "message", "transition", "status")


def progress_text(tool_name: str, arguments: dict[str, Any], result: Any) -> str:
    """One readable line for a notable tool call: what happened, key details, link."""
    parts = [PROGRESS_TOOLS.get(tool_name, tool_name)]
    for key in _DETAIL_ARGS:
        value = arguments.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            parts.append(f"{key}: {str(value).strip().splitlines()[0][:120]}")
    if tool_name == "push_files" and isinstance(arguments.get("files"), list):
        parts.append(f"{len(arguments['files'])} files")
    link = _LINK_RE.search(json.dumps(result, default=str))
    if link:
        parts.append(link.group(0))
    return " · ".join(parts)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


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
        except (urllib.error.URLError, TimeoutError, OSError):
            # Bridge notification is best-effort so core A2A tasks never crash if chat is offline.
            return

    return _notify


# Turns before the limit at which the agent is told to wrap up and deliver.
WRAP_UP_TURNS = 3
# Tools an agent uses to post its review. Reviewers often write the findings there and end with a bare
# 'VERDICT: ...' line; the pipeline passes the final answer on as feedback, so the posted body is kept.
REVIEW_POST_TOOLS = frozenset({
    "create_pull_request_review", "create_and_submit_pull_request_review", "add_issue_comment",
    "add_comment_to_pending_review", "jira_add_comment", "confluence_add_comment",
})
_VERDICT_LINE_RE = re.compile(r"^.*VERDICT:.*$", re.M | re.I)


def with_posted_findings(final: str, posted: str) -> str:
    """Final answer plus the posted review body when the answer itself carries no findings."""
    if not posted.strip() or len(_VERDICT_LINE_RE.sub("", final or "").strip()) >= 200:
        return final
    return f"{(final or '').strip()}\n\nFindings posted with the review:\n{posted.strip()[:6000]}"


class _WorkerPool:
    """Bounded pool that runs queued task ids; a task id is never queued twice at once."""

    def __init__(self, run_fn: Callable[[str], None], workers: int) -> None:
        self._run_fn = run_fn
        self._queue: queue.Queue[str] = queue.Queue()
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        for idx in range(max(1, workers)):
            threading.Thread(target=self._work, name=f"agent-worker-{idx}", daemon=True).start()

    def submit(self, task_id: str) -> bool:
        with self._lock:
            if task_id in self._pending:
                return False
            self._pending.add(task_id)
        self._queue.put(task_id)
        return True

    def _work(self) -> None:
        while True:
            task_id = self._queue.get()
            try:
                self._run_fn(task_id)
            except Exception as exc:  # noqa: BLE001 - a worker must never die
                print(f"Worker crashed on task {task_id}: {exc}", file=sys.stderr)
            finally:
                with self._lock:
                    self._pending.discard(task_id)
                self._queue.task_done()


class AgentExecutor:
    """Runs bounded tool-calling turns, pauses at HITL gates, and retries transient failures."""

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
        workers: int = 2,
        max_task_attempts: int = 5,
        retry_base_seconds: float = 30.0,
        retry_max_seconds: float = 900.0,
        max_tool_result_chars: int = 8000,
        artifact_preview_chars: int = 400,
        handoff_artifact_limit: int = 10,
    ) -> None:
        self.registry = registry
        self.store = store
        self.llm_client = llm_client
        self.mcp_router = mcp_router
        self.a2a_client = a2a_client
        self.bridge_notifier = bridge_notifier
        self.max_context_tasks = max(1, int(max_context_tasks))
        self.workers = max(1, int(workers))
        self.max_task_attempts = max(1, int(max_task_attempts))
        self.retry_base_seconds = max(0.0, float(retry_base_seconds))
        self.retry_max_seconds = max(self.retry_base_seconds, float(retry_max_seconds))
        self.max_tool_result_chars = max(500, int(max_tool_result_chars))
        self.artifact_preview_chars = max(50, int(artifact_preview_chars))
        self.handoff_artifact_limit = max(1, int(handoff_artifact_limit))
        self._pool: _WorkerPool | None = None
        self._pool_lock = threading.Lock()
        self._scheduler_started = False

    # ------------------------------------------------------------------ public API

    def submit_task(self, role_id: str, params: dict[str, Any]) -> TaskRecord:
        role = self._require_role(role_id)
        action = str(params.get("action") or "execute").strip().lower()
        prompt = str(params.get("prompt") or params.get("summary") or "").strip()
        context_id = str(params.get("contextId") or "") or None
        task_id = str(params.get("id") or "") or None
        artifacts = list(params.get("artifacts") or [])
        if params.get("fromRole") == "pipeline":
            # The pipeline owns handoffs: this task must not delegate to other agents.
            artifacts.append({"type": "pipeline_task"})

        if context_id and params.get("fromRole") != "pipeline":
            # The breaker stops runaway agent-to-agent delegation. Pipeline tasks are bounded by the
            # pipeline's own round and retry limits, so a long-lived ticket must not trip it.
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
            self._enqueue(record.task_id)
            return record
        return self._run_loop(role, record)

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
        if record.state != TaskState.INPUT_REQUIRED:
            # A stale card (task canceled, finished or already resumed) must not restart work.
            raise ValueError(
                f"Task '{task_id}' is {record.state.value}, not waiting for a decision; ignored."
            )

        paused_on_turn_limit = record.turns_used >= role.max_turns
        record = self.store.record_hitl_decision(
            task_id,
            decision=normalized,
            reviewer=reviewer,
            feedback=feedback,
        )
        if paused_on_turn_limit and normalized != "reject":
            # Continuing after "turn limit reached" means: grant a fresh turn budget.
            record = self.store.update_task(task_id, turns_used=0)

        if normalized == "reject":
            record = self.store.update_task(
                task_id,
                state=TaskState.CANCELED,
                message=f"Rejected by {reviewer}: {feedback or 'no reason provided'}",
                clear_hitl_gate=True,
                clear_next_attempt=True,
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
        if feedback.strip():
            # Guidance given with an approval (e.g. "stop searching, publish now") must reach the agent.
            record.prompt = f"{record.prompt}\n\n[Guidance from {reviewer}]: {feedback}".strip()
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
            clear_next_attempt=True,
        )
        self._notify(role, updated)
        return updated

    def retry_failed_task(self, task_id: str, reason: str = "Retrying after a model-provider outage") -> TaskRecord:
        """Put a task that failed (e.g. the model provider was down) back to work, keeping its progress."""
        record = self.store.get_task(task_id)
        if record is None:
            raise KeyError(f"Task '{task_id}' not found")
        if record.state != TaskState.FAILED:
            raise ValueError(f"Task '{task_id}' is {record.state.value}, not failed")
        role = self._require_role(record.role)
        updated = self.store.update_task(
            task_id, state=TaskState.WORKING, message=reason, attempts=1,  # >0: the agent gets the resume note
            next_attempt_at=_utc_now().isoformat(),
        )
        self._notify(role, updated)
        return updated

    # ------------------------------------------------------- background execution

    def start_background(self, *, poll_seconds: float = 5.0, recover: bool = True) -> None:
        """Resume tasks interrupted by a restart and start the retry scheduler."""
        if self._scheduler_started:
            return
        self._scheduler_started = True
        if recover:
            self.recover_interrupted_tasks()
        threading.Thread(
            target=self._scheduler_loop,
            args=(max(0.05, float(poll_seconds)),),
            name="agent-retry-scheduler",
            daemon=True,
        ).start()

    def recover_interrupted_tasks(self) -> list[str]:
        """Re-queue WORKING tasks of this runtime's roles that were not scheduled for a retry.

        At startup nothing is running yet, so any such task was cut off mid-run.
        """
        resumed: list[str] = []
        for record in self.store.list_tasks(
            state=TaskState.WORKING, roles=self.registry.role_ids, limit=500
        ):
            if record.next_attempt_at:
                continue  # the scheduler picks it up when due
            role = self.registry.get(record.role)
            if role is None:
                continue
            attempts = record.attempts + 1
            if attempts >= self.max_task_attempts:
                failed = self.store.update_task(
                    record.task_id,
                    state=TaskState.FAILED,
                    message=f"Interrupted {attempts} times; giving up. Last status: {record.message}",
                    attempts=attempts,
                )
                self._notify(role, failed)
                continue
            updated = self.store.update_task(
                record.task_id,
                message=f"Resuming after runtime restart (attempt {attempts + 1}).",
                attempts=attempts,
            )
            self._notify(role, updated)
            self._enqueue(record.task_id)
            resumed.append(record.task_id)
        return resumed

    def run_due_retries(self) -> list[str]:
        """Queue every task whose retry time has passed. Returns the queued task ids."""
        queued: list[str] = []
        now = _utc_now().isoformat()
        for record in self.store.list_due_retries(self.registry.role_ids, now=now):
            self.store.update_task(record.task_id, clear_next_attempt=True)
            if self._enqueue(record.task_id):
                queued.append(record.task_id)
        return queued

    def _scheduler_loop(self, poll_seconds: float) -> None:
        while True:
            try:
                self.run_due_retries()
            except Exception as exc:  # noqa: BLE001 - keep scheduling
                print(f"Retry scheduler error: {exc}", file=sys.stderr)
            time.sleep(poll_seconds)

    def _enqueue(self, task_id: str) -> bool:
        with self._pool_lock:
            if self._pool is None:
                self._pool = _WorkerPool(self._run_task_by_id, self.workers)
        return self._pool.submit(task_id)

    def _run_task_by_id(self, task_id: str) -> None:
        record = self.store.get_task(task_id)
        if record is None or record.state != TaskState.WORKING:
            return  # canceled, paused or finished meanwhile
        role = self.registry.get(record.role)
        if role is None:
            return
        self._run_loop_safe(role, record)

    def _run_loop_safe(self, role: RoleConfig, record: TaskRecord) -> None:
        """Execute _run_loop in a background worker and persist unexpected errors."""
        try:
            self._run_loop(role, record)
        except Exception as exc:  # noqa: BLE001
            print(
                f"Background agent task {record.task_id} ({role.role}) failed: {exc}",
                file=sys.stderr,
            )
            current = self.store.get_task(record.task_id) or record
            failed = self.store.update_task(
                record.task_id,
                state=TaskState.FAILED,
                message=f"Background execution failed: {exc}",
                artifacts=current.artifacts,
                turns_used=current.turns_used,
            )
            self._notify(role, failed)

    # ------------------------------------------------------------------ the loop

    def _run_loop(self, role: RoleConfig, record: TaskRecord) -> TaskRecord:
        mcp_tools, tool_owners = self.mcp_router.list_tools_for_role(role)
        tools = list(mcp_tools)
        pipeline_task = any(isinstance(a, dict) and a.get("type") == "pipeline_task" for a in record.artifacts)
        if role.a2a_peers and not pipeline_task:
            tools.append(self._delegate_tool_schema(role))

        user_payload: dict[str, Any] = {
            "task_id": record.task_id,
            "context_id": record.context_id,
            "action": record.action,
            "prompt": record.prompt,
            "approved_gates": record.approved_gates,
            "artifacts": record.artifacts,
        }
        if record.attempts > 0:
            user_payload["note"] = RESUME_NOTE
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt(role)},
            {"role": "user", "content": json.dumps(user_payload, default=str)},
        ]
        artifacts = list(record.artifacts)
        turns = record.turns_used
        posted_review = ""

        while turns < role.max_turns:
            current = self.store.get_task(record.task_id)
            if current is not None and current.state == TaskState.CANCELED:
                return current  # canceled while running: stop without overwriting the state
            turns += 1
            left = role.max_turns - turns
            if left in (WRAP_UP_TURNS, 0) and role.max_turns > WRAP_UP_TURNS + 2:
                messages.append({"role": "user", "content": (
                    "This is your LAST turn: do not call more lookup tools. Write your final deliverable now."
                    if left == 0 else
                    f"Only {left + 1} turns left. Stop gathering information: produce your deliverable now "
                    f"(publish the page, open the PR, post the review) and give your final answer."
                )})
            try:
                response = self.llm_client.chat_completion(
                    model_tier=role.model_tier,
                    messages=messages,
                    tools=tools or None,
                    trace_id=record.context_id,
                    role=role.role,
                )
            except LLMTransientError as exc:
                # The failed call did not use a turn.
                return self._schedule_retry(role, record, artifacts, turns - 1, exc)
            except LLMError as exc:
                failed = self.store.update_task(
                    record.task_id,
                    state=TaskState.FAILED,
                    message=str(exc),
                    artifacts=artifacts,
                    turns_used=turns,
                    clear_next_attempt=True,
                )
                self._notify(role, failed)
                return failed
            try:
                self.store.record_usage(task_id=record.task_id, role=role.role, tier=role.model_tier,
                                        model=response.model, usage=response.usage, tools=len(tools))
                print(json.dumps({"llm_usage": {"role": role.role, "tier": role.model_tier,
                                                "model": response.model, **{k: response.usage.get(k) for k in
                                                ("prompt_tokens", "completion_tokens")}}}), flush=True)
            except Exception as exc:  # noqa: BLE001 - accounting must never break a task
                print(f"usage logging failed: {exc}", file=sys.stderr)
            if record.attempts:
                # attempts counts consecutive model failures: a successful call resets it.
                record = self.store.update_task(record.task_id, attempts=0) or record

            if not response.tool_calls:
                final = with_posted_findings(response.content or "", posted_review)
                artifacts.append(
                    {
                        "type": "summary",
                        "role": role.role,
                        "text": final,
                    }
                )
                completed = self.store.update_task(
                    record.task_id,
                    state=TaskState.COMPLETED,
                    message=final or f"{role.display_name} completed task.",
                    artifacts=artifacts,
                    turns_used=turns,
                    clear_next_attempt=True,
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

                if TRUNCATED_ARGS in tc.arguments:
                    # Do not run a tool with garbage: tell the agent what happened.
                    tool_output = json.dumps({"error": (
                        f"Your arguments for {tc.name} were cut off before they were complete (output length "
                        f"limit), so the tool was not called. Send it again with shorter values: keep a page body "
                        f"under about 1200 words (summarise, use tables and bullet points); you can add more "
                        f"detail afterwards with a second update call."
                    )})
                    artifacts.append({"type": "tool_result", "tool": tc.name, "preview": "arguments truncated"})
                else:
                    if tc.name in REVIEW_POST_TOOLS:
                        posted_review = str(tc.arguments.get("body") or tc.arguments.get("comment") or posted_review)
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
                        "content": self._clip(tool_output, self.max_tool_result_chars),
                    }
                )

            # Save progress after every step: visible while running, and a restart
            # resumes knowing what was already done.
            self.store.update_task(record.task_id, artifacts=artifacts, turns_used=turns)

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

    def _schedule_retry(
        self,
        role: RoleConfig,
        record: TaskRecord,
        artifacts: list[dict[str, Any]],
        turns: int,
        exc: LLMTransientError,
    ) -> TaskRecord:
        current = self.store.get_task(record.task_id) or record
        attempts = current.attempts + 1
        reason = str(exc)
        if attempts >= self.max_task_attempts:
            failed = self.store.update_task(
                record.task_id,
                state=TaskState.FAILED,
                message=f"Giving up after {attempts} attempts: {reason}",
                artifacts=artifacts,
                turns_used=turns,
                attempts=attempts,
                clear_next_attempt=True,
            )
            self._notify(role, failed)
            return failed

        delay = min(self.retry_max_seconds, self.retry_base_seconds * (2 ** (attempts - 1)))
        if exc.retry_after is not None:
            delay = min(self.retry_max_seconds, max(delay, exc.retry_after))
        next_at = (_utc_now() + timedelta(seconds=delay)).isoformat()
        retrying = self.store.update_task(
            record.task_id,
            state=TaskState.WORKING,
            message=(
                f"LLM temporarily unavailable; retry {attempts}/{self.max_task_attempts - 1} "
                f"in {int(delay)}s. {reason[:300]}"
            ),
            artifacts=artifacts,
            turns_used=turns,
            attempts=attempts,
            next_attempt_at=next_at,
        )
        self._notify(role, retrying)
        return retrying

    # ------------------------------------------------------------------ tools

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
            handoff_artifacts = list(arguments.get("artifacts") or self._handoff_context(artifacts))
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
                        "action": action,
                        "task_id": res.get("id"),
                        "state": (res.get("status") or {}).get("state"),
                    }
                )
                self._notify_progress(
                    role, record, f"handed off `{action}` to **{target_role}**: {summary[:240]}"
                )
                return {"ok": True, "delegation": self._delegation_brief(res)}
            except A2ADelegationError as exc:
                return {"ok": False, "error": str(exc)}

        try:
            res = self.mcp_router.call_tool(
                role,
                tool_name,
                arguments,
                tool_owners=tool_owners,
            )
            artifacts.append(
                {
                    "type": "tool_result",
                    "tool": tool_name,
                    "preview": self._clip(res, self.artifact_preview_chars),
                }
            )
            if tool_name in PROGRESS_TOOLS and not (isinstance(res, dict) and res.get("isError")):
                self._notify_progress(role, record, progress_text(tool_name, arguments, res))
            return {"ok": True, "result": res}
        except (MCPPermissionError, MCPError) as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - surface to the model instead of failing the task
            error = f"Unexpected error calling '{tool_name}': {exc}"
        artifacts.append(
            {
                "type": "tool_error",
                "tool": tool_name,
                "error": self._clip(error, self.artifact_preview_chars),
            }
        )
        return {"ok": False, "error": error}

    def _handoff_context(self, artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """References worth passing to a peer: inputs, summaries and handoffs, not raw tool output."""
        meaningful = [
            a for a in artifacts if isinstance(a, dict) and a.get("type") not in _TOOL_ARTIFACT_TYPES
        ]
        return meaningful[-self.handoff_artifact_limit:]

    @staticmethod
    def _delegation_brief(res: dict[str, Any]) -> dict[str, Any]:
        status = res.get("status") or {}
        return {
            "id": res.get("id"),
            "contextId": res.get("contextId"),
            "status": {"state": status.get("state"), "message": status.get("message")},
        }

    @staticmethod
    def _clip(value: Any, limit: int) -> str:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        if len(text) <= limit:
            return text
        return (
            f"{text[:limit]}... [truncated {len(text) - limit} of {len(text)} chars; "
            f"ask for a narrower query, a filter or a specific page]"
        )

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
        payload["event"] = "status"
        payload["action"] = record.action
        payload["summary"] = record.prompt[:300]
        self.bridge_notifier(payload)

    def _notify_progress(self, role: RoleConfig, record: TaskRecord, text: str) -> None:
        if self.bridge_notifier is None:
            return
        self.bridge_notifier(
            {
                "event": "progress",
                "id": record.task_id,
                "contextId": record.context_id,
                "channel": role.mattermost_channel,
                "display_name": role.display_name,
                "progress": text,
                "metadata": {"role": role.role},
            }
        )
