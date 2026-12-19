from __future__ import annotations

import json
import pathlib
import tempfile
import threading
import time
import unittest
from typing import Any

from ai_factory.a2a_client import A2ADelegationError, A2APeerClient
from ai_factory.app import FactoryRouter
from ai_factory.engine import AgentExecutor
from ai_factory.llm import LiteLLMClient, LLMError
from ai_factory.mcp_client import MCPPermissionError, MCPToolRouter, StreamableHttpMCPTransport
from ai_factory.models import TaskState
from ai_factory.prompts import build_system_prompt
from ai_factory.registry import RoleRegistry
from ai_factory.store import TaskStore

ROLES_YAML = pathlib.Path(__file__).resolve().parents[1] / "roles.yaml"


class EngineUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = RoleRegistry.from_yaml(ROLES_YAML)
        self.store = TaskStore(":memory:")

    def tearDown(self) -> None:
        self.store.close()

    def test_litellm_retries_429_and_succeeds(self) -> None:
        attempts = 0
        sleeps: list[float] = []

        def fake_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return 429, {"error": "rate limited"}
            return 200, {
                "model": "nvidia_nim/qwen/qwen3-coder",
                "choices": [{"message": {"content": "done", "tool_calls": []}}],
            }

        client = LiteLLMClient(
            base_url="http://litellm:4000",
            api_key="k",
            max_retries=2,
            backoff_seconds=0.1,
            transport=fake_transport,
            sleep_fn=sleeps.append,
        )
        resp = client.chat_completion(
            model_tier="tier-coder",
            messages=[{"role": "user", "content": "hi"}],
            trace_id="ctx-1",
            role="developer",
        )
        self.assertEqual(attempts, 2)
        self.assertEqual(sleeps, [0.1])
        self.assertEqual(resp.content, "done")

        # Hard 400 fails immediately without retry
        bad_client = LiteLLMClient(
            base_url="http://litellm:4000",
            transport=lambda u, h, p, t: (400, {"error": "bad request"}),
            sleep_fn=lambda s: None,
        )
        with self.assertRaises(LLMError):
            bad_client.chat_completion(model_tier="tier-coder", messages=[])

    def test_mcp_router_enforces_allowlist_and_blocks_forbidden_tools(self) -> None:
        def fake_mcp(url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            if payload["method"] == "tools/list":
                if "github" in url:
                    return 200, {
                        "result": {
                            "tools": [
                                {"name": "create_pull_request", "description": "open PR"},
                                {"name": "merge_pr", "description": "forbidden"},
                            ]
                        }
                    }
                if "sandbox" in url:
                    return 200, {"result": {"tools": [{"name": "sandbox_run_workflow", "description": "run"}]}}
            if payload["method"] == "tools/call":
                return 200, {"result": {"ok": True, "tool": payload["params"]["name"]}}
            return 404, {"error": "not found"}

        router = MCPToolRouter(
            endpoints={"github": "http://mcp-github:80", "sandbox": "http://mcp-sandbox:9100"},
            transport=fake_mcp,
        )
        dev = self.registry.get("developer")
        qa = self.registry.get("qa")
        sre = self.registry.get("sre")
        assert dev and qa and sre

        tools, owners = router.list_tools_for_role(dev)
        names = [t["function"]["name"] for t in tools]
        self.assertIn("create_pull_request", names)
        self.assertIn("sandbox_run_workflow", names)
        self.assertNotIn("merge_pr", names)

        with self.assertRaises(MCPPermissionError):
            router.call_tool(dev, "merge_pr", {}, tool_owners=owners)

        # SRE does not have sandbox in allowed_mcps
        with self.assertRaises(MCPPermissionError):
            router.call_tool(sre, "sandbox_run_workflow", {})

    def test_a2a_peer_client_blocks_disallowed_peer(self) -> None:
        client = A2APeerClient(default_base_url="http://runtime:8080")
        qa = self.registry.get("qa")
        assert qa
        with self.assertRaises(A2ADelegationError):
            client.delegate(
                sender=qa,
                target_role="ceo",
                context_id="ctx-1",
                action="execute",
                summary="not allowed",
            )

    def test_executor_hitl_pause_approve_request_changes_and_reject(self) -> None:
        notifications: list[dict[str, Any]] = []
        prompts_seen: list[str] = []

        def fake_llm(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            prompts_seen.append(payload["messages"][1]["content"])
            return 200, {"choices": [{"message": {"content": "ADR-0002 published.", "tool_calls": []}}]}

        executor = AgentExecutor(
            registry=self.registry,
            store=self.store,
            llm_client=LiteLLMClient("http://litellm:4000", transport=fake_llm),
            mcp_router=MCPToolRouter({}),
            a2a_client=A2APeerClient("http://runtime:8080"),
            bridge_notifier=notifications.append,
        )
        router = FactoryRouter(self.registry, "http://runtime:8080", executor=executor)

        # 1. Gated submit pauses immediately in input-required without calling LLM
        status, resp = router.handle(
            "POST",
            "/agents/cto/a2a",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "1",
                    "method": "message/send",
                    "params": {"action": "publish_adr", "prompt": "Use Istio mTLS"},
                }
            ).encode(),
        )
        self.assertEqual(status, 200)
        task_id = resp["result"]["id"]
        self.assertEqual(resp["result"]["status"]["state"], TaskState.INPUT_REQUIRED.value)
        self.assertEqual(len(prompts_seen), 0)

        # 2. Request changes re-runs with feedback
        status, rev_resp = router.handle(
            "POST",
            "/agents/cto/a2a",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "2",
                    "method": "tasks/resume",
                    "params": {"id": task_id, "decision": "request_changes", "reviewer": "milenko", "feedback": "Add rollback section"},
                }
            ).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(rev_resp["result"]["status"]["state"], TaskState.COMPLETED.value)
        self.assertIn("Add rollback section", prompts_seen[-1])

        # 3. GET /tasks/{task_id} and tasks/get return persisted record
        status, fetched = router.handle("GET", f"/tasks/{task_id}")
        self.assertEqual(status, 200)
        self.assertEqual(fetched["id"], task_id)

        # 4. Reject transitions to canceled
        status, gated2 = router.handle(
            "POST",
            "/agents/product-manager/a2a",
            json.dumps({"jsonrpc": "2.0", "id": "3", "method": "message/send", "params": {"action": "publish_prd", "prompt": "PRD X"}}).encode(),
        )
        tid2 = gated2["result"]["id"]
        status, rej = router.handle(
            "POST",
            "/agents/product-manager/a2a",
            json.dumps({"jsonrpc": "2.0", "id": "4", "method": "tasks/resume", "params": {"id": tid2, "decision": "reject", "reviewer": "milenko", "feedback": "Out of scope"}}).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(rej["result"]["status"]["state"], TaskState.CANCELED.value)
        self.assertTrue(len(notifications) >= 4)

    def test_sqlite_file_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/tasks.db"
            store1 = TaskStore(db_path)
            created = store1.create_task("developer", "code", "Implement healthz")
            store2 = TaskStore(db_path)
            loaded = store2.get_task(created.task_id)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.prompt, "Implement healthz")
            store1.close()
            store2.close()


    def test_circuit_breaker_halts_excessive_context_tasks(self) -> None:
        llm_calls = 0

        def fake_llm(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            nonlocal llm_calls
            llm_calls += 1
            return 200, {"choices": [{"message": {"content": "ok", "tool_calls": []}}]}

        executor = AgentExecutor(
            registry=self.registry,
            store=self.store,
            llm_client=LiteLLMClient("http://litellm:4000", transport=fake_llm),
            mcp_router=MCPToolRouter({}),
            a2a_client=A2APeerClient("http://runtime:8080"),
            max_context_tasks=2,
        )
        t1 = executor.submit_task("developer", {"contextId": "ctx-loop", "prompt": "step 1"})
        t2 = executor.submit_task("qa", {"contextId": "ctx-loop", "prompt": "step 2"})
        t3 = executor.submit_task("developer", {"contextId": "ctx-loop", "prompt": "step 3"})
        self.assertEqual(t1.state, TaskState.COMPLETED)
        self.assertEqual(t2.state, TaskState.COMPLETED)
        self.assertEqual(t3.state, TaskState.INPUT_REQUIRED)
        self.assertEqual(t3.hitl_gate, "strategic_pivot")
        self.assertEqual(llm_calls, 2)

    def test_streamable_http_mcp_session_and_sse_handshake(self) -> None:
        seen_calls: list[tuple[str, str | None]] = []

        def fake_raw_post(
            url: str,
            payload: dict[str, Any],
            headers: dict[str, str],
            timeout: int,
        ) -> tuple[int, dict[str, str], str]:
            method = payload["method"]
            seen_calls.append((method, headers.get("Mcp-Session-Id")))
            self.assertIn("text/event-stream", headers["Accept"])
            if method == "initialize":
                return 200, {"mcp-session-id": "sess-xyz"}, "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":\"init-ai-factory\",\"result\":{}}\n\n"
            if method == "notifications/initialized":
                return 202, {}, ""
            if method == "tools/list":
                self.assertEqual(headers.get("Mcp-Session-Id"), "sess-xyz")
                return 200, {}, "event: message\ndata: " + json.dumps({
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"tools": [{"name": "jira_search", "description": "Search Jira"}]},
                }) + "\n\n"
            if method == "tools/call":
                self.assertEqual(headers.get("Mcp-Session-Id"), "sess-xyz")
                return 200, {}, json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"issues": ["KAN-3"]}})
            return 404, {}, ""

        router = MCPToolRouter(
            endpoints={"atlassian": "http://mcp-atlassian:9000/mcp"},
            transport=StreamableHttpMCPTransport(http_post=fake_raw_post),
        )
        cto = self.registry.get("cto")
        assert cto is not None
        tools, owners = router.list_tools_for_role(cto)
        self.assertEqual([t["function"]["name"] for t in tools], ["jira_search"])
        res = router.call_tool(cto, "jira_search", {"jql": "project = KAN"}, tool_owners=owners)
        self.assertEqual(res["issues"], ["KAN-3"])
        self.assertEqual(
            seen_calls,
            [
                ("initialize", None),
                ("notifications/initialized", "sess-xyz"),
                ("tools/list", "sess-xyz"),
                ("tools/call", "sess-xyz"),
            ],
        )

    def test_prompts_enforce_role_boundaries_and_a2a_pipeline_and_timeout_error(self) -> None:
        cto = self.registry.get("cto")
        pm = self.registry.get("product-manager")
        orch = self.registry.get("pm-orchestrator")
        dev = self.registry.get("developer")
        assert cto and pm and orch and dev

        self.assertIn("NEVER write application code", build_system_prompt(cto))
        self.assertIn("delegate_a2a", build_system_prompt(cto))
        self.assertIn("target_role='cto'", build_system_prompt(pm))
        self.assertIn("target_role='developer'", build_system_prompt(orch))
        self.assertIn("factory pipeline", build_system_prompt(dev))

        def timeout_transport(url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            self.assertEqual(timeout, 240)
            return 504, {"error": "timed out"}

        client = A2APeerClient("http://agents:8080", transport=timeout_transport)
        with self.assertRaises(A2ADelegationError):
            client.delegate(
                sender=pm,
                target_role="cto",
                context_id="ctx-timeout",
                action="publish_adr",
                summary="Draft ADR",
            )

    def test_async_submit_task_returns_working_and_completes_in_background(self) -> None:
        done = threading.Event()
        sent_async: list[dict[str, Any]] = []

        def fake_llm(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            self.assertEqual(timeout, 120)
            done.set()
            return 200, {"choices": [{"message": {"content": "Background work finished.", "tool_calls": []}}]}

        def fake_a2a(url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            sent_async.append(payload)
            return 200, {"result": {"id": "t-child", "status": {"state": "working"}}}

        with tempfile.TemporaryDirectory() as tmpdir:
            store = TaskStore(f"{tmpdir}/tasks.db")
            executor = AgentExecutor(
                registry=self.registry,
                store=store,
                llm_client=LiteLLMClient("http://litellm:4000", transport=fake_llm),
                mcp_router=MCPToolRouter(endpoints={}),
                a2a_client=A2APeerClient("http://agents:8080", transport=fake_a2a, async_handoff=True),
            )
            pm = self.registry.get("product-manager")
            assert pm is not None
            child = executor.a2a_client.delegate(
                sender=pm,
                target_role="cto",
                context_id="ctx-async",
                action="plan",
                summary="Review",
            )
            self.assertEqual(child["id"], "t-child")
            self.assertTrue(sent_async[0]["params"]["async"])

            rec = executor.submit_task(
                "pm-orchestrator",
                {"action": "sprint_heartbeat", "contextId": "ctx-bg", "prompt": "Check KAN", "async": True},
            )
            self.assertEqual(rec.state, TaskState.WORKING)
            self.assertTrue(done.wait(timeout=2.0))
            for _ in range(40):
                stored = store.get_task(rec.task_id)
                if stored and stored.state == TaskState.COMPLETED:
                    break
                time.sleep(0.02)
            stored = store.get_task(rec.task_id)
            assert stored is not None
            self.assertEqual(stored.state, TaskState.COMPLETED)
            store.close()


if __name__ == "__main__":
    unittest.main()
