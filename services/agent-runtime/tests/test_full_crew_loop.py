from __future__ import annotations

import json
import pathlib
import sys
import unittest
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "mattermost-bridge" / "src"))
sys.path.insert(0, str(ROOT / "services" / "mcp-security" / "src"))
sys.path.insert(0, str(ROOT / "services" / "mcp-memory" / "src"))

from ai_factory.a2a_client import A2APeerClient
from ai_factory.app import FactoryRouter
from ai_factory.engine import AgentExecutor
from ai_factory.llm import LiteLLMClient
from ai_factory.mcp_client import MCPToolRouter
from ai_factory.models import TaskState
from ai_factory.registry import RoleRegistry
from ai_factory.store import TaskStore
from mattermost_bridge.app import BridgeRouter
from mattermost_bridge.client import MattermostClient, ThreadStore
from mcp_memory.app import MCPMemoryRouter
from mcp_memory.store import MemoryBackend
from mcp_security.app import MCPSecurityRouter
from mcp_security.scanners import SecurityFinOpsClient

ROLES_YAML = ROOT / "services" / "agent-runtime" / "roles.yaml"


class FullCrewIntegrationTests(unittest.TestCase):
    def test_ceo_pm_cfo_security_memory_and_budget_gate_loop(self) -> None:
        registry = RoleRegistry.from_yaml(
            ROLES_YAML, active_roles=["ceo", "product-manager", "cfo", "security"]
        )
        store = TaskStore(":memory:")
        memory_backend = MemoryBackend(weaviate_url="", db_path=":memory:")
        memory_router = MCPMemoryRouter(memory_backend)

        def fake_cmd(cmd: list[str]) -> tuple[int, str, str]:
            if cmd[0] == "infracost":
                return 0, json.dumps({"totalMonthlyCost": "48.00", "diffTotalMonthlyCost": "48.00"}), ""
            if cmd[0] == "trivy":
                return 0, json.dumps(
                    {
                        "Results": [
                            {
                                "Vulnerabilities": [
                                    {
                                        "VulnerabilityID": "CVE-2026-9999",
                                        "PkgName": "libssl",
                                        "Severity": "CRITICAL",
                                        "FixedVersion": "3.3.0",
                                    }
                                ]
                            }
                        ]
                    }
                ), ""
            return 0, "{}", ""

        def fake_prom_get(url: str, headers: dict[str, str], timeout: int) -> tuple[int, Any]:
            if "litellm_requests_metric" in url:
                return 200, {
                    "data": {"result": [{"metric": {"custom_llm_provider": "nvidia_nim"}, "value": [1, "80"]}]}
                }
            return 200, {"data": {"result": []}}

        security_router = MCPSecurityRouter(
            SecurityFinOpsClient(
                prometheus_url="http://prometheus:80",
                litellm_url="http://litellm:4000",
                cmd_runner=fake_cmd,
                http_get=fake_prom_get,
                which_fn=lambda _: None,
            )
        )

        mm_posts: list[dict[str, Any]] = []
        mm_seq = 0

        def fake_mm_http(
            method: str,
            url: str,
            headers: dict[str, str],
            payload: dict[str, Any] | None,
            timeout: int,
        ) -> tuple[int, dict[str, Any]]:
            nonlocal mm_seq
            mm_seq += 1
            assert payload is not None
            mm_posts.append(payload)
            return 201, {"id": f"crew-post-{mm_seq}"}

        def mcp_transport(url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            if "security" in url:
                return security_router.handle("POST", "/mcp", json.dumps(payload).encode())
            if "memory" in url:
                return memory_router.handle("POST", "/mcp", json.dumps(payload).encode())
            if payload["method"] == "tools/list":
                if "atlassian" in url:
                    return 200, {"result": {"tools": [{"name": "confluence_create_page", "description": "Confluence"}]}}
                if "github" in url:
                    return 200, {"result": {"tools": [{"name": "create_pr_review", "description": "Review PR"}]}}
            if payload["method"] == "tools/call":
                return 200, {"result": {"ok": True}}
            return 404, {"error": "unknown"}

        role_turns: dict[str, int] = {}

        def fake_llm(
            url: str,
            headers: dict[str, str],
            payload: dict[str, Any],
            timeout: int,
        ) -> tuple[int, dict[str, Any]]:
            tags = (payload.get("metadata") or {}).get("tags") or []
            role = tags[1] if len(tags) > 1 else ""
            turn = role_turns.get(role, 0) + 1
            role_turns[role] = turn

            if role == "ceo":
                if turn == 1:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "ceo-1",
                                            "type": "function",
                                            "function": {
                                                "name": "delegate_a2a",
                                                "arguments": json.dumps(
                                                    {
                                                        "target_role": "product-manager",
                                                        "action": "draft_prd",
                                                        "summary": "Draft PRD-007 for Multi-Region Billing",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                return 200, {"choices": [{"message": {"content": "CEO initiated PRD-007.", "tool_calls": []}}]}

            if role == "product-manager":
                if turn == 1:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "pm-1",
                                            "type": "function",
                                            "function": {
                                                "name": "memory_store",
                                                "arguments": json.dumps(
                                                    {
                                                        "kind": "prd",
                                                        "title": "PRD-007 Multi-Region Billing",
                                                        "summary": "Stripe + FinOps metering across EU/US",
                                                        "source_url": "https://confluence/FACTORY/PRD-007",
                                                        "author_role": "product-manager",
                                                        "tags": ["billing", "prd"],
                                                    }
                                                ),
                                            },
                                        },
                                        {
                                            "id": "pm-2",
                                            "type": "function",
                                            "function": {
                                                "name": "publish_prd",
                                                "arguments": json.dumps({"title": "PRD-007 Multi-Region Billing"}),
                                            },
                                        },
                                    ],
                                }
                            }
                        ]
                    }
                return 200, {"choices": [{"message": {"content": "PRD-007 approved & published.", "tool_calls": []}}]}

            if role == "cfo":
                if turn == 1:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "cfo-1",
                                            "type": "function",
                                            "function": {
                                                "name": "finops_estimate_cost",
                                                "arguments": json.dumps({"target_path": "infra/", "threshold_usd": 25.0}),
                                            },
                                        },
                                        {
                                            "id": "cfo-2",
                                            "type": "function",
                                            "function": {
                                                "name": "finops_llm_quota_report",
                                                "arguments": json.dumps({}),
                                            },
                                        },
                                    ],
                                }
                            }
                        ]
                    }
                return 200, {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "cfo-3",
                                        "type": "function",
                                        "function": {
                                            "name": "budget_override",
                                            "arguments": json.dumps({"monthly_cost_usd": 48.0}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }

            if role == "security":
                if turn == 1:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "sec-1",
                                            "type": "function",
                                            "function": {
                                                "name": "security_scan_secrets",
                                                "arguments": json.dumps({"text": "API_KEY=sk-testsecretvalue12345678"}),
                                            },
                                        },
                                        {
                                            "id": "sec-2",
                                            "type": "function",
                                            "function": {
                                                "name": "security_scan_image",
                                                "arguments": json.dumps({"image": "billing:0.4.0"}),
                                            },
                                        },
                                    ],
                                }
                            }
                        ]
                    }
                return 200, {"choices": [{"message": {"content": "Security blocked PR: secret + Critical CVE found.", "tool_calls": []}}]}

            raise AssertionError(f"Unexpected role {role}")

        bridge_holder: dict[str, BridgeRouter] = {}
        factory_holder: dict[str, FactoryRouter] = {}

        def bridge_notify(event: dict[str, Any]) -> None:
            bridge_holder["bridge"].handle("POST", "/events/task", json.dumps(event).encode())

        def a2a_inproc(url: str, payload: dict[str, Any], timeout: int = 60) -> tuple[int, dict[str, Any]]:
            path = "/" + url.split("://", 1)[1].split("/", 1)[1]
            return factory_holder["factory"].handle("POST", path, json.dumps(payload).encode())

        executor = AgentExecutor(
            registry=registry,
            store=store,
            llm_client=LiteLLMClient("http://litellm:4000", transport=fake_llm),
            mcp_router=MCPToolRouter(
                endpoints={
                    "atlassian": "http://mcp-atlassian:9000/mcp",
                    "github": "http://mcp-github:80",
                    "security": "http://mcp-security:9300/mcp",
                    "memory": "http://mcp-memory:9400/mcp",
                },
                transport=mcp_transport,
            ),
            a2a_client=A2APeerClient("http://factory:8080", transport=a2a_inproc),
            bridge_notifier=bridge_notify,
        )
        factory = FactoryRouter(registry, "http://factory:8080", executor=executor)
        bridge = BridgeRouter(
            mattermost_client=MattermostClient(
                base_url="http://mattermost:8065",
                bot_token="bot-tok",
                channel_ids={
                    "exec-decisions": "ch-exec",
                    "product-and-adr": "ch-prd",
                    "pr-approvals": "ch-pr",
                },
                transport=fake_mm_http,
            ),
            thread_store=ThreadStore(":memory:"),
            role_base_urls={},
            default_agent_base_url="http://factory:8080",
            callback_url="http://mattermost-bridge:8090",
            callback_token="cb-secret",
            a2a_caller=lambda u, p: a2a_inproc(u, p),
        )
        factory_holder["factory"] = factory
        bridge_holder["bridge"] = bridge

        try:
            # 1. CEO initiates PRD -> Product Manager stores PRD in memory & pauses at prd_approval
            s, _ = bridge.handle(
                "POST",
                "/callbacks/mattermost/webhook",
                json.dumps({"token": "cb-secret", "text": "@ceo prioritize Multi-Region Billing", "post_id": "ctx-crew-1"}).encode(),
            )
            self.assertEqual(s, 200)
            prd_task = store.list_tasks(role="product-manager", context_id="ctx-crew-1")[0]
            self.assertEqual(prd_task.state, TaskState.INPUT_REQUIRED)
            self.assertEqual(prd_task.hitl_gate, "prd_approval")

            # 2. Human approves PRD
            s, _ = bridge.handle(
                "POST",
                "/callbacks/mattermost/action",
                json.dumps(
                    {
                        "user_name": "milenko",
                        "context": {
                            "task_id": prd_task.task_id,
                            "role": "product-manager",
                            "gate": "prd_approval",
                            "decision": "approve",
                            "token": "cb-secret",
                        },
                    }
                ).encode(),
            )
            self.assertEqual(s, 200)
            self.assertEqual(store.get_task(prd_task.task_id).state, TaskState.COMPLETED)  # type: ignore[union-attr]

            # 3. CFO estimates Infracost ($48 > $25 threshold) & hits budget_override gate
            bridge.handle(
                "POST",
                "/callbacks/mattermost/webhook",
                json.dumps({"token": "cb-secret", "text": "@cfo audit Multi-Region Billing cost", "post_id": "ctx-crew-1"}).encode(),
            )
            cfo_task = store.list_tasks(role="cfo", context_id="ctx-crew-1")[0]
            self.assertEqual(cfo_task.state, TaskState.INPUT_REQUIRED)
            self.assertEqual(cfo_task.hitl_gate, "budget_override")

            # 4. Security scans redacted secret + Critical CVE
            bridge.handle(
                "POST",
                "/callbacks/mattermost/webhook",
                json.dumps({"token": "cb-secret", "text": "@security review billing:0.4.0", "post_id": "ctx-crew-1"}).encode(),
            )
            sec_task = store.list_tasks(role="security", context_id="ctx-crew-1")[0]
            self.assertEqual(sec_task.state, TaskState.COMPLETED)
            self.assertIn("blocked", sec_task.message.lower())

            # 5. Institutional memory search retrieves PRD-007 cleanly
            found = memory_backend.search(query="Multi-Region Billing", kind="prd")
            self.assertEqual(found["count"], 1)
            self.assertEqual(found["items"][0]["title"], "PRD-007 Multi-Region Billing")
        finally:
            store.close()
            bridge.threads.close()
            memory_backend.close()


if __name__ == "__main__":
    unittest.main()
