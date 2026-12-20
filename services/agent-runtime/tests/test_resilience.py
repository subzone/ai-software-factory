"""Resilience tests: transport errors, tool-output caps, retries, restart recovery, migration."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import tempfile
import time
import unittest
from typing import Any

from ai_factory.a2a_client import A2APeerClient
from ai_factory.app import FactoryRouter
from ai_factory.engine import RESUME_NOTE, AgentExecutor
from ai_factory.llm import LiteLLMClient, LLMError, LLMTransientError
from ai_factory.mcp_client import MCPError, MCPToolRouter, StreamableHttpMCPTransport
from ai_factory.models import TaskState
from ai_factory.registry import RoleRegistry
from ai_factory.store import TaskStore

ROLES_YAML = pathlib.Path(__file__).resolve().parents[1] / "roles.yaml"


def _llm_reply(content: str = "", tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"choices": [{"message": {"content": content, "tool_calls": tool_calls or []}}]}


def _tool_call(name: str, args: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _wait_for_state(store: TaskStore, task_id: str, state: TaskState, timeout: float = 3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = store.get_task(task_id)
        if rec is not None and rec.state == state:
            return rec
        time.sleep(0.02)
    return store.get_task(task_id)


class ResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = RoleRegistry.from_yaml(ROLES_YAML)
        self.store = TaskStore(":memory:")

    def tearDown(self) -> None:
        self.store.close()

    def _executor(self, fake_llm, mcp_router: MCPToolRouter | None = None, **kwargs: Any) -> AgentExecutor:
        return AgentExecutor(
            registry=self.registry,
            store=self.store,
            llm_client=LiteLLMClient("http://litellm:4000", transport=fake_llm, sleep_fn=lambda s: None),
            mcp_router=mcp_router or MCPToolRouter(endpoints={}),
            a2a_client=A2APeerClient("http://agents:8080", transport=lambda u, p, t: (200, {"result": {}})),
            **kwargs,
        )

    # -------------------------------------------------------------- MCP transport

    def test_unreachable_mcp_server_is_a_tool_error_not_a_crash(self) -> None:
        # Nothing listens on port 1: real urllib transport must not raise.
        transport = StreamableHttpMCPTransport()
        status, body = transport("http://127.0.0.1:1/mcp", {"jsonrpc": "2.0", "method": "tools/list"}, 2)
        self.assertGreaterEqual(status, 500)
        self.assertIn("error", body)

        router = MCPToolRouter(endpoints={"atlassian": "http://127.0.0.1:1/mcp"}, transport=transport, timeout=2)
        pm = self.registry.get("pm-orchestrator")
        assert pm is not None
        self.assertEqual(router.list_tools_for_role(pm), ([], {}))
        with self.assertRaises(MCPError):
            router.call_tool(pm, "jira_search", {}, tool_owners={"jira_search": "atlassian"})

        def exploding(url: str, payload: dict[str, Any], timeout: int):
            raise ConnectionResetError("peer reset")

        router2 = MCPToolRouter(endpoints={"atlassian": "http://mcp:9000/mcp"}, transport=exploding)
        with self.assertRaises(MCPError):
            router2.call_tool(pm, "jira_search", {}, tool_owners={"jira_search": "atlassian"})

    def test_tool_failure_reaches_model_and_task_still_completes(self) -> None:
        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [{"name": "jira_search", "description": "search"}]}}
            raise TimeoutError("read timed out")

        seen_tool_messages: list[str] = []

        def fake_llm(url, headers, payload, timeout):
            tool_msgs = [m["content"] for m in payload["messages"] if m["role"] == "tool"]
            if not tool_msgs:
                return 200, _llm_reply(tool_calls=[_tool_call("jira_search", {"jql": "project=KAN"})])
            seen_tool_messages.extend(tool_msgs)
            return 200, _llm_reply("Jira is unreachable; will retry next heartbeat.")

        router = MCPToolRouter(endpoints={"atlassian": "http://mcp:9000/mcp"}, transport=fake_mcp)
        rec = self._executor(fake_llm, router).submit_task("pm-orchestrator", {"prompt": "check"})
        self.assertEqual(rec.state, TaskState.COMPLETED)
        self.assertIn("read timed out", seen_tool_messages[0])
        self.assertTrue(any(a.get("type") == "tool_error" for a in rec.artifacts))

    # -------------------------------------------------------------- output caps

    def test_large_tool_output_is_truncated_and_artifacts_keep_previews(self) -> None:
        huge = "x" * 50_000

        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [{"name": "jira_search", "description": "search"}]}}
            return 200, {"result": {"content": [{"type": "text", "text": huge}]}}

        tool_contents: list[str] = []

        def fake_llm(url, headers, payload, timeout):
            tool_msgs = [m["content"] for m in payload["messages"] if m["role"] == "tool"]
            if not tool_msgs:
                return 200, _llm_reply(tool_calls=[_tool_call("jira_search", {})])
            tool_contents.extend(tool_msgs)
            return 200, _llm_reply("done")

        router = MCPToolRouter(endpoints={"atlassian": "http://mcp:9000/mcp"}, transport=fake_mcp)
        ex = self._executor(fake_llm, router, max_tool_result_chars=2000, artifact_preview_chars=100)
        rec = ex.submit_task("pm-orchestrator", {"prompt": "check"})
        self.assertEqual(rec.state, TaskState.COMPLETED)
        self.assertLess(len(tool_contents[0]), 2200)
        self.assertIn("truncated", tool_contents[0])
        tool_artifact = next(a for a in rec.artifacts if a.get("type") == "tool_result")
        self.assertNotIn("result", tool_artifact)
        self.assertLess(len(tool_artifact["preview"]), 250)

    def test_handoff_forwards_references_not_raw_tool_output(self) -> None:
        sent: list[dict[str, Any]] = []
        ex = self._executor(lambda *a: (200, _llm_reply("x")))
        ex.a2a_client = A2APeerClient(
            "http://agents:8080",
            transport=lambda u, p, t: (sent.append(p) or 200, {"result": {"id": "child", "status": {"state": "working"}}}),
        )
        pm = self.registry.get("pm-orchestrator")
        assert pm is not None
        record = self.store.create_task(role="pm-orchestrator", action="plan", prompt="p", state=TaskState.WORKING)
        artifacts = [
            {"type": "alertmanager_alert", "alertname": "X"},
            {"type": "tool_result", "tool": "jira_search", "preview": "..."},
            {"type": "summary", "text": "planned"},
        ]
        out = ex._execute_tool(
            role=pm,
            record=record,
            tool_name="delegate_a2a",
            arguments={"target_role": "developer", "action": "implement_task", "summary": "KAN-10"},
            tool_owners={},
            artifacts=artifacts,
        )
        self.assertTrue(out["ok"])
        forwarded = sent[0]["params"]["artifacts"]
        self.assertEqual([a["type"] for a in forwarded], ["alertmanager_alert", "summary"])

    # -------------------------------------------------------------- LLM retries

    def test_llm_honours_retry_after_capped_and_flags_transient(self) -> None:
        sleeps: list[float] = []
        calls = 0

        def flaky(url, headers, payload, timeout):
            nonlocal calls
            calls += 1
            return 429, {"error": "rate limited", "_retry_after": "120"}

        client = LiteLLMClient(
            "http://litellm:4000", transport=flaky, max_retries=2, max_backoff_seconds=30, sleep_fn=sleeps.append
        )
        with self.assertRaises(LLMTransientError) as ctx:
            client.chat_completion(model_tier="tier-fast-ops", messages=[])
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [30, 30])
        self.assertEqual(ctx.exception.retry_after, 120.0)
        self.assertNotIn("_retry_after", str(ctx.exception))

    def test_transient_llm_failure_is_retried_later_then_completes(self) -> None:
        calls = 0

        def fake_llm(url, headers, payload, timeout):
            nonlocal calls
            calls += 1
            if calls <= 3:  # whole first chat_completion (1 + 2 in-call retries) fails
                return 503, {"error": "upstream overloaded"}
            user = json.loads(payload["messages"][1]["content"])
            self.assertEqual(user.get("note"), RESUME_NOTE)
            return 200, _llm_reply("finished after retry")

        ex = self._executor(fake_llm, retry_base_seconds=0, workers=1)
        rec = ex.submit_task("pm-orchestrator", {"prompt": "plan", "contextId": "ctx-retry"})
        self.assertEqual(rec.state, TaskState.WORKING)
        self.assertEqual(rec.attempts, 1)
        self.assertIsNotNone(rec.next_attempt_at)
        self.assertEqual(rec.turns_used, 0)

        self.assertEqual(ex.run_due_retries(), [rec.task_id])
        done = _wait_for_state(self.store, rec.task_id, TaskState.COMPLETED)
        assert done is not None
        self.assertEqual(done.state, TaskState.COMPLETED)
        self.assertIsNone(done.next_attempt_at)

    def test_gives_up_after_max_attempts(self) -> None:
        ex = self._executor(lambda *a: (429, {"error": "quota"}), max_task_attempts=2, retry_base_seconds=0)
        rec = ex.submit_task("pm-orchestrator", {"prompt": "plan"})
        self.assertEqual((rec.state, rec.attempts), (TaskState.WORKING, 1))
        ex.run_due_retries()
        failed = _wait_for_state(self.store, rec.task_id, TaskState.FAILED)
        assert failed is not None
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertIn("Giving up after 2 attempts", failed.message)

    def test_hard_llm_error_fails_without_retry(self) -> None:
        ex = self._executor(lambda *a: (400, {"error": "context too long"}))
        rec = ex.submit_task("pm-orchestrator", {"prompt": "plan"})
        self.assertEqual(rec.state, TaskState.FAILED)
        self.assertIsNone(rec.next_attempt_at)

    # -------------------------------------------------------------- restart recovery

    def test_interrupted_working_task_resumes_on_startup(self) -> None:
        interrupted = self.store.create_task(
            role="developer",
            action="implement_task",
            prompt="KAN-10",
            state=TaskState.WORKING,
            artifacts=[{"type": "tool_result", "tool": "create_branch", "preview": "feat/kan-10"}],
        )
        foreign = self.store.create_task(role="not-a-role", action="x", prompt="y", state=TaskState.WORKING)
        notes: list[str] = []

        def fake_llm(url, headers, payload, timeout):
            notes.append(json.loads(payload["messages"][1]["content"]).get("note", ""))
            return 200, _llm_reply("PR opened")

        ex = self._executor(fake_llm)
        self.assertEqual(ex.recover_interrupted_tasks(), [interrupted.task_id])
        done = _wait_for_state(self.store, interrupted.task_id, TaskState.COMPLETED)
        assert done is not None
        self.assertEqual(done.state, TaskState.COMPLETED)
        self.assertEqual(done.attempts, 0)  # resumed (note sent), then the successful call reset the count
        self.assertEqual(notes, [RESUME_NOTE])
        self.assertEqual(self.store.get_task(foreign.task_id).state, TaskState.WORKING)  # type: ignore[union-attr]

    def test_progress_is_saved_after_each_step(self) -> None:
        snapshots: list[tuple[int, int]] = []
        task_holder: dict[str, str] = {}

        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [{"name": "jira_search", "description": "search"}]}}
            return 200, {"result": {"ok": True}}

        def fake_llm(url, headers, payload, timeout):
            tool_msgs = [m for m in payload["messages"] if m["role"] == "tool"]
            if tool_msgs:
                rec = self.store.list_tasks(limit=1)[0]
                snapshots.append((rec.turns_used, len(rec.artifacts)))
            if len(tool_msgs) < 2:
                return 200, _llm_reply(tool_calls=[_tool_call("jira_search", {}, f"c{len(tool_msgs)}")])
            return 200, _llm_reply("done")

        router = MCPToolRouter(endpoints={"atlassian": "http://mcp:9000/mcp"}, transport=fake_mcp)
        rec = self._executor(fake_llm, router).submit_task("pm-orchestrator", {"prompt": "p"})
        task_holder["id"] = rec.task_id
        self.assertEqual(rec.state, TaskState.COMPLETED)
        self.assertEqual(snapshots, [(1, 1), (2, 2)])

    def test_approving_turn_limit_pause_grants_fresh_budget(self) -> None:
        calls = 0

        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [{"name": "jira_search", "description": "search"}]}}
            return 200, {"result": {"ok": True}}

        def fake_llm(url, headers, payload, timeout):
            nonlocal calls
            calls += 1
            if calls <= 16:  # pm-orchestrator max_turns is 20: keep calling tools past it
                return 200, _llm_reply(tool_calls=[_tool_call("jira_search", {}, f"c{calls}")])
            return 200, _llm_reply("finished with the extra budget")

        router = MCPToolRouter(endpoints={"atlassian": "http://mcp:9000/mcp"}, transport=fake_mcp)
        ex = self._executor(fake_llm, router)
        pm = self.registry.get("pm-orchestrator")
        assert pm is not None
        rec = self.store.create_task(role="pm-orchestrator", action="plan", prompt="p", state=TaskState.WORKING)
        self.store.update_task(rec.task_id, turns_used=pm.max_turns - 4)
        paused = ex._run_loop(pm, self.store.get_task(rec.task_id))  # type: ignore[arg-type]
        self.assertEqual((paused.state, paused.hitl_gate), (TaskState.INPUT_REQUIRED, "strategic_pivot"))
        self.assertEqual(paused.turns_used, pm.max_turns)

        resumed = ex.resume_task(rec.task_id, decision="approve", reviewer="milenko")
        self.assertEqual(resumed.state, TaskState.COMPLETED)
        self.assertLess(resumed.turns_used, pm.max_turns)

    def test_developer_has_no_filesystem_mcp_and_must_push_to_github(self) -> None:
        from ai_factory.prompts import build_system_prompt

        dev = self.registry.get("developer")
        assert dev is not None
        self.assertNotIn("filesystem", dev.allowed_mcps)
        self.assertIn("push_files", build_system_prompt(dev))

    def test_stale_approval_on_canceled_task_is_refused(self) -> None:
        ex = self._executor(lambda *a: (200, _llm_reply("should not run")))
        rec = self.store.create_task(role="developer", action="implement_task", prompt="p",
                                     state=TaskState.INPUT_REQUIRED, hitl_gate="strategic_pivot")
        ex.cancel_task(rec.task_id)
        with self.assertRaises(ValueError):
            ex.resume_task(rec.task_id, decision="approve", reviewer="someone")
        self.assertEqual(self.store.get_task(rec.task_id).state, TaskState.CANCELED)  # type: ignore[union-attr]

    def test_cancel_stops_a_running_loop(self) -> None:
        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [{"name": "jira_search", "description": "s"}]}}
            ex.cancel_task(task_id)  # canceled while the tool runs
            return 200, {"result": {"ok": True}}

        router = MCPToolRouter(endpoints={"atlassian": "http://mcp:9000/mcp"}, transport=fake_mcp)
        ex = self._executor(lambda *a: (200, _llm_reply(tool_calls=[_tool_call("jira_search", {})])), router)
        pm = self.registry.get("pm-orchestrator")
        assert pm is not None
        rec = self.store.create_task(role="pm-orchestrator", action="plan", prompt="p", state=TaskState.WORKING)
        task_id = rec.task_id
        out = ex._run_loop(pm, rec)
        self.assertEqual(out.state, TaskState.CANCELED)
        self.assertEqual(out.turns_used, 1)

    def test_notable_tools_emit_progress_with_links(self) -> None:
        events: list[dict[str, Any]] = []

        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [{"name": "create_pull_request", "description": "pr"}]}}
            return 200, {"result": {"content": [{"type": "text", "text": json.dumps(
                {"html_url": "https://github.com/subzone/decision-intelligence/pull/3"})}]}}

        def fake_llm(url, headers, payload, timeout):
            if not any(m["role"] == "tool" for m in payload["messages"]):
                return 200, _llm_reply(tool_calls=[_tool_call("create_pull_request", {"title": "KAN-8 dashboard API"})])
            return 200, _llm_reply("PR opened")

        router = MCPToolRouter(endpoints={"github": "http://mcp-github:80"}, transport=fake_mcp)
        ex = self._executor(fake_llm, router)
        ex.bridge_notifier = events.append
        ex.submit_task("developer", {"prompt": "KAN-8", "contextId": "jira-KAN-8"})
        progress = [e for e in events if e.get("event") == "progress"]
        self.assertEqual(len(progress), 1)
        self.assertIn("opened a pull request", progress[0]["progress"])
        self.assertIn("title: KAN-8 dashboard API", progress[0]["progress"])
        self.assertIn("https://github.com/subzone/decision-intelligence/pull/3", progress[0]["progress"])
        status = [e for e in events if e.get("event") == "status"]
        self.assertEqual(status[0]["summary"], "KAN-8")

    def test_pipeline_tasks_get_no_delegate_tool(self) -> None:
        offered: list[list[str]] = []

        def fake_llm(url, headers, payload, timeout):
            offered.append([t["function"]["name"] for t in payload.get("tools") or []])
            return 200, _llm_reply("done")

        ex = self._executor(fake_llm)
        ex.submit_task("product-manager", {"prompt": "write PRD", "fromRole": "pipeline"})
        ex.submit_task("product-manager", {"prompt": "write PRD"})
        self.assertNotIn("delegate_a2a", offered[0])
        self.assertIn("delegate_a2a", offered[1])

    def test_file_params_hidden_and_approval_guidance_and_wrap_up(self) -> None:
        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [
                    {"name": "confluence_create_page", "description": "Create a page.", "inputSchema": {
                        "type": "object", "required": ["space_key", "title"],
                        "properties": {"space_key": {}, "title": {}, "content": {}, "content_file": {}}}},
                    {"name": "confluence_upload_attachments", "inputSchema": {"type": "object", "properties": {}}},
                    {"name": "jira_search", "description": "search"},
                ]}}
            return 200, {"result": {"ok": True}}

        seen: list[dict[str, Any]] = []

        def fake_llm(url, headers, payload, timeout):
            seen.append(payload)
            return 200, _llm_reply(tool_calls=[_tool_call("jira_search", {}, f"c{len(seen)}")])

        router = MCPToolRouter(endpoints={"atlassian": "http://mcp:9000/mcp"}, transport=fake_mcp)
        tools, _ = router.list_tools_for_role(self.registry.get("product-manager"))  # type: ignore[arg-type]
        by_name = {t["function"]["name"]: t["function"] for t in tools}
        self.assertNotIn("confluence_upload_attachments", by_name)
        self.assertNotIn("content_file", by_name["confluence_create_page"]["parameters"]["properties"])
        self.assertIn("inline", by_name["confluence_create_page"]["description"])

        ex = self._executor(fake_llm, router)
        pm = self.registry.get("product-manager")
        assert pm is not None
        rec = self.store.create_task(role="product-manager", action="prd", prompt="write", state=TaskState.WORKING)
        paused = ex._run_loop(pm, self.store.get_task(rec.task_id))  # type: ignore[arg-type]
        self.assertEqual(paused.hitl_gate, "strategic_pivot")
        texts = [m["content"] for m in seen[-1]["messages"] if m["role"] == "user"]
        self.assertTrue(any("LAST turn" in t for t in texts))
        self.assertTrue(any("turns left" in t for t in texts))

        seen.clear()
        ex.resume_task(rec.task_id, decision="approve", reviewer="milenko", feedback="publish now")
        self.assertIn("[Guidance from milenko]: publish now", seen[0]["messages"][1]["content"])

    def test_max_tokens_sent_and_truncated_arguments_not_executed(self) -> None:
        tool_calls: list[dict[str, Any]] = []

        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [{"name": "confluence_create_page", "description": "create"}]}}
            tool_calls.append(payload)
            return 200, {"result": {"ok": True}}

        seen: list[dict[str, Any]] = []

        def fake_llm(url, headers, payload, timeout):
            seen.append(payload)
            if len(seen) == 1:  # arguments cut off mid-string
                bad = {"id": "c1", "type": "function",
                       "function": {"name": "confluence_create_page", "arguments": '{"title": "R", "content": "# Res'}}
                return 200, _llm_reply(tool_calls=[bad])
            return 200, _llm_reply("published")

        router = MCPToolRouter(endpoints={"atlassian": "http://mcp:9000/mcp"}, transport=fake_mcp)
        ex = self._executor(fake_llm, router)
        ex.llm_client.max_tokens = 8192
        rec = ex.submit_task("product-manager", {"prompt": "write"})
        self.assertEqual(seen[0]["max_tokens"], 8192)
        self.assertEqual(tool_calls, [])  # the tool never saw the broken call
        tool_msgs = [m for m in seen[1]["messages"] if m["role"] == "tool"]
        self.assertIn("cut off", tool_msgs[0]["content"])
        self.assertEqual(self.store.get_task(rec.task_id).state, TaskState.COMPLETED)  # type: ignore[union-attr]

    def test_provider_outage_400_is_transient(self) -> None:
        def degraded(url, headers, payload, timeout):
            return 400, {"error": {"message": "Error code: 400 - DEGRADED function cannot be invoked"}}

        client = LiteLLMClient("http://litellm:4000", transport=degraded, max_retries=1, sleep_fn=lambda s: None)
        with self.assertRaises(LLMTransientError):
            client.chat_completion(model_tier="tier-architect", messages=[])

        def bad(url, headers, payload, timeout):
            return 400, {"error": {"message": "messages: field required"}}

        client = LiteLLMClient("http://litellm:4000", transport=bad, max_retries=1, sleep_fn=lambda s: None)
        with self.assertRaises(LLMError) as ctx:
            client.chat_completion(model_tier="tier-architect", messages=[])
        self.assertNotIsInstance(ctx.exception, LLMTransientError)

    def test_bare_verdict_carries_the_findings_posted_on_the_pr(self) -> None:
        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [{"name": "create_pull_request_review", "description": "review"}]}}
            return 200, {"result": {"ok": True}}

        replies = iter([
            _llm_reply(tool_calls=[_tool_call("create_pull_request_review", {
                "owner": "o", "repo": "r", "pullNumber": 6, "event": "COMMENT",
                "body": "Blocking: services/test_metrics.py imports `dashboard_api` top-level; use package imports."})]),
            _llm_reply("VERDICT: REQUEST_CHANGES"),
        ])
        router = MCPToolRouter(endpoints={"github": "http://mcp:9000/mcp"}, transport=fake_mcp)
        ex = self._executor(lambda u, h, p, t: (200, next(replies)), router)
        rec = ex.submit_task("qa", {"prompt": "review PR 6", "fromRole": "pipeline"})
        msg = self.store.get_task(rec.task_id).message  # type: ignore[union-attr]
        self.assertTrue(msg.startswith("VERDICT: REQUEST_CHANGES"))
        self.assertIn("package imports", msg)

    def test_pipeline_tasks_are_exempt_from_the_context_circuit_breaker(self) -> None:
        ex = self._executor(lambda u, h, p, t: (200, _llm_reply("VERDICT: APPROVE")), max_context_tasks=2)
        for _ in range(3):
            rec = ex.submit_task("qa", {"prompt": "review", "contextId": "jira-KAN-1", "fromRole": "pipeline"})
            self.assertEqual(rec.state, TaskState.COMPLETED)
        halted = ex.submit_task("qa", {"prompt": "review", "contextId": "jira-KAN-1"})
        self.assertEqual(halted.state, TaskState.INPUT_REQUIRED)
        self.assertIn("Circuit breaker", halted.message)

    def test_failed_task_can_be_retried_and_failure_count_resets_on_success(self) -> None:
        calls = {"n": 0}

        def flaky(url, headers, payload, timeout):  # the client retries 429s itself: fail 2 whole runs
            calls["n"] += 1
            return (429, {"error": "busy"}) if calls["n"] <= 6 else (200, _llm_reply("done"))

        ex = self._executor(flaky, max_task_attempts=2, retry_base_seconds=0, retry_max_seconds=0)
        rec = ex.submit_task("qa", {"prompt": "review"})
        ex.run_due_retries()
        failed = _wait_for_state(self.store, rec.task_id, TaskState.FAILED)
        assert failed is not None
        self.assertEqual(failed.state, TaskState.FAILED)
        retried = ex.retry_failed_task(rec.task_id)
        self.assertEqual((retried.state, retried.attempts), (TaskState.WORKING, 1))
        ex.run_due_retries()
        done = _wait_for_state(self.store, rec.task_id, TaskState.COMPLETED)
        assert done is not None
        self.assertEqual((done.state, done.attempts), (TaskState.COMPLETED, 0))
        with self.assertRaises(ValueError):
            ex.retry_failed_task(rec.task_id)  # completed, not failed

    def test_atlassian_catalogue_is_trimmed_and_usage_is_recorded(self) -> None:
        names = ["jira_get_issue", "jira_create_sprint", "confluence_get_page", "jira_delete_issue"]

        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            if payload["method"] == "tools/list":
                return 200, {"result": {"tools": [{"name": n, "description": n} for n in names]}}
            return 200, {"result": {"ok": True}}

        offered: list[list[str]] = []

        def fake_llm(url, headers, payload, timeout):
            offered.append([t["function"]["name"] for t in payload.get("tools") or []])
            reply = _llm_reply("done")
            reply.update(model="nvidia_nim/qwen/qwen4-35b-a3b", usage={"prompt_tokens": 1200, "completion_tokens": 40})
            return 200, reply

        router = MCPToolRouter(endpoints={"atlassian": "http://mcp:9000/mcp"}, transport=fake_mcp)
        ex = self._executor(fake_llm, router)
        ex.submit_task("product-manager", {"prompt": "write", "fromRole": "pipeline"})
        self.assertEqual(sorted(offered[0]), ["confluence_get_page", "jira_get_issue"])
        usage = self.store.usage_summary()
        self.assertEqual((usage[0]["role"], usage[0]["calls"], usage[0]["prompt_tokens"]), ("product-manager", 1, 1200))
        status, body = FactoryRouter(registry=self.registry, base_url="http://x", executor=ex).handle("GET", "/usage")
        self.assertEqual((status, body["usage"][0]["model"]), (200, "nvidia_nim/qwen/qwen4-35b-a3b"))

    def test_role_tool_allowlist_limits_each_server(self) -> None:
        from ai_factory.models import RoleConfig

        names = ["get_file_contents", "create_pull_request_review", "create_repository", "fork_repository"]

        def fake_mcp(url: str, payload: dict[str, Any], timeout: int):
            return 200, {"result": {"tools": [{"name": n, "description": n} for n in names]}}

        router = MCPToolRouter(endpoints={"github": "http://gh:9000/mcp"}, transport=fake_mcp)
        qa = self.registry.get("qa")
        offered, _ = router.list_tools_for_role(qa)
        self.assertEqual(sorted(t["function"]["name"] for t in offered),
                         ["create_pull_request_review", "get_file_contents"])
        # a role without a list for a server still gets that server's defaults
        open_role = RoleConfig(role="x", display_name="X", department="d", model_tier="t",
                               mattermost_channel="c", max_turns=1, allowed_mcps=("github",))
        self.assertEqual(len(router.list_tools_for_role(open_role)[0]), 4)
        # tools for a server the role may not use are a config error
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("roles:\n  x:\n    display_name: X\n    department: d\n    model_tier: t\n"
                    "    mattermost_channel: c\n    allowed_mcps: [atlassian]\n"
                    "    tools:\n      github: [get_file_contents]\n")
        with self.assertRaises(ValueError):
            RoleRegistry.from_yaml(f.name)
        self.assertNotIn("kubernetes", self.registry.get("cto").allowed_mcps)

    def test_rate_gate_paces_model_calls(self) -> None:
        from ai_factory.llm import RateGate

        now = [100.0]
        slept: list[float] = []

        def sleep(sec: float) -> None:
            slept.append(round(sec, 3))
            now[0] += sec

        gate = RateGate(rpm=30, concurrency=1, clock=lambda: now[0], sleep_fn=sleep)
        calls: list[float] = []

        def transport(url, headers, payload, timeout):
            calls.append(now[0])
            return 200, _llm_reply("ok")

        client = LiteLLMClient("http://litellm:4000", transport=transport, sleep_fn=lambda s: None, rate_gate=gate)
        for _ in range(3):
            client.chat_completion(model_tier="tier-fast-ops", messages=[{"role": "user", "content": "x"}])
        self.assertEqual(calls, [100.0, 102.0, 104.0])  # 30 a minute = one every 2 seconds
        self.assertEqual(slept, [2.0, 2.0])
        self.assertTrue(gate._slots.acquire(blocking=False))  # slot released after each call
        gate._slots.release()

    # -------------------------------------------------------------- store + API

    def test_store_migrates_pre_retry_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/tasks.db"
            conn = sqlite3.connect(path)
            conn.execute(
                """CREATE TABLE tasks (
                    task_id TEXT PRIMARY KEY, context_id TEXT NOT NULL, role TEXT NOT NULL,
                    action TEXT NOT NULL, prompt TEXT NOT NULL, state TEXT NOT NULL,
                    message TEXT NOT NULL, artifacts_json TEXT NOT NULL, hitl_gate TEXT,
                    hitl_decision TEXT, hitl_reviewer TEXT, hitl_feedback TEXT,
                    approved_gates_json TEXT NOT NULL, turns_used INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"""
            )
            conn.execute(
                "INSERT INTO tasks VALUES ('old','ctx','cto','a','p','working','m','[]',NULL,NULL,NULL,NULL,'[]',3,'t','t')"
            )
            conn.commit()
            conn.close()

            store = TaskStore(path)
            old = store.get_task("old")
            assert old is not None
            self.assertEqual((old.attempts, old.next_attempt_at, old.turns_used), (0, None, 3))
            updated = store.update_task("old", attempts=2, next_attempt_at="2030-01-01T00:00:00+00:00")
            self.assertEqual(updated.attempts, 2)
            store.close()

    def test_tasks_list_endpoint_filters_by_state(self) -> None:
        ex = self._executor(lambda *a: (200, _llm_reply("ok")))
        ex.submit_task("pm-orchestrator", {"prompt": "a"})
        self.store.create_task(role="cto", action="publish_adr", prompt="b", state=TaskState.INPUT_REQUIRED)
        router = FactoryRouter(registry=self.registry, base_url="http://agents:8080", executor=ex)
        status, body = router.handle("GET", "/tasks?state=input-required")
        self.assertEqual(status, 200)
        self.assertEqual([t["role"] for t in body["tasks"]], ["cto"])
        status, body = router.handle("GET", "/tasks?limit=10")
        self.assertEqual(len(body["tasks"]), 2)


if __name__ == "__main__":
    unittest.main()
