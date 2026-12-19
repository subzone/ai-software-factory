from __future__ import annotations

import json
import pathlib
import sys
import unittest
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "mattermost-bridge" / "src"))
sys.path.insert(0, str(ROOT / "services" / "mcp-sandbox" / "src"))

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
from mcp_sandbox.app import MCPSandboxRouter
from mcp_sandbox.runner import KubernetesSandboxRunner

ROLES_YAML = ROOT / "services" / "agent-runtime" / "roles.yaml"


class MVPLoopIntegrationTests(unittest.TestCase):
    def test_end_to_end_four_agent_hitl_loop(self) -> None:
        registry = RoleRegistry.from_yaml(
            ROLES_YAML, active_roles=["cto", "pm-orchestrator", "developer", "qa"]
        )
        store = TaskStore(":memory:")

        mm_posts: list[dict[str, Any]] = []
        mm_seq = 0
        external_calls: list[str] = []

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
            return 201, {"id": f"mm-post-{mm_seq}"}

        def fake_kube(
            method: str,
            path: str,
            payload: dict[str, Any] | None,
            headers: dict[str, str],
            timeout: int,
        ) -> tuple[int, Any]:
            external_calls.append(f"kube:{method}:{path}")
            if method == "POST":
                return 201, {"metadata": {"name": payload["metadata"]["name"]}}  # type: ignore[index]
            return 200, {"status": {"phase": "Succeeded"}}

        sandbox_router = MCPSandboxRouter(
            KubernetesSandboxRunner(
                namespace="ai-factory-sandboxes",
                mode="argo-workflow",
                token="test-token",
                transport=fake_kube,
            )
        )

        def mcp_transport(url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            if "sandbox" in url:
                return sandbox_router.handle("POST", "/mcp", json.dumps(payload).encode())
            if payload["method"] == "tools/list":
                if "atlassian" in url:
                    return 200, {
                        "result": {
                            "tools": [
                                {"name": "create_jira_issue", "description": "Create Jira issue"},
                            ]
                        }
                    }
                if "github" in url:
                    return 200, {
                        "result": {
                            "tools": [
                                {"name": "create_pull_request", "description": "Open GitHub PR"},
                            ]
                        }
                    }
            if payload["method"] == "tools/call":
                tname = payload["params"]["name"]
                external_calls.append(f"mcp:{tname}")
                if tname == "create_jira_issue":
                    return 200, {"result": {"key": "FACT-101"}}
                if tname == "create_pull_request":
                    return 200, {"result": {"pr_url": "https://github.com/subzone/app/pull/42"}}
            return 404, {"error": "unknown mcp"}

        # Scripted deterministic LLM turns per role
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

            if role == "cto":
                if turn == 1:
                    # Requests gated ADR publication -> pauses at adr_approval
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "cto-1",
                                            "type": "function",
                                            "function": {
                                                "name": "publish_adr",
                                                "arguments": json.dumps({"title": "ADR-0002 Auth"}),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                if turn == 2:
                    # After human approves ADR, delegates to pm-orchestrator
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "cto-2",
                                            "type": "function",
                                            "function": {
                                                "name": "delegate_a2a",
                                                "arguments": json.dumps(
                                                    {
                                                        "target_role": "pm-orchestrator",
                                                        "action": "break_down_adr",
                                                        "summary": "Break down ADR-0002 Auth into FACT tasks.",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                return 200, {"choices": [{"message": {"content": "CTO delegated ADR-0002.", "tool_calls": []}}]}

            if role == "pm-orchestrator":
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
                                                "name": "create_jira_issue",
                                                "arguments": json.dumps({"project": "FACT", "summary": "Implement Auth"}),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                if turn == 2:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "pm-2",
                                            "type": "function",
                                            "function": {
                                                "name": "delegate_a2a",
                                                "arguments": json.dumps(
                                                    {
                                                        "target_role": "developer",
                                                        "action": "implement",
                                                        "summary": "Implement FACT-101 on branch feat/fact-101",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                return 200, {"choices": [{"message": {"content": "PM dispatched FACT-101.", "tool_calls": []}}]}

            if role == "developer":
                if turn == 1:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "dev-1",
                                            "type": "function",
                                            "function": {
                                                "name": "sandbox_run_workflow",
                                                "arguments": json.dumps(
                                                    {
                                                        "repo_url": "https://github.com/subzone/app.git",
                                                        "branch": "feat/fact-101",
                                                        "command": "pytest -q",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                if turn == 2:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "dev-2",
                                            "type": "function",
                                            "function": {
                                                "name": "create_pull_request",
                                                "arguments": json.dumps({"branch": "feat/fact-101", "title": "FACT-101 Auth"}),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                if turn == 3:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "dev-3",
                                            "type": "function",
                                            "function": {
                                                "name": "delegate_a2a",
                                                "arguments": json.dumps(
                                                    {
                                                        "target_role": "qa",
                                                        "action": "verify_pr",
                                                        "summary": "Verify FACT-101 PR #42",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                return 200, {"choices": [{"message": {"content": "Developer opened PR #42.", "tool_calls": []}}]}

            if role == "qa":
                if turn == 1:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "qa-1",
                                            "type": "function",
                                            "function": {
                                                "name": "sandbox_run_workflow",
                                                "arguments": json.dumps(
                                                    {
                                                        "repo_url": "https://github.com/subzone/app.git",
                                                        "branch": "feat/fact-101",
                                                        "command": "pytest -m e2e",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                # QA finishes verification and requests human PR merge gate
                return 200, {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "qa-2",
                                        "type": "function",
                                        "function": {
                                            "name": "merge_pr",
                                            "arguments": json.dumps({"pr_url": "https://github.com/subzone/app/pull/42"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }

            raise AssertionError(f"Unexpected role {role}")

        # Wire BridgeRouter <-> FactoryRouter mutually via in-process dispatchers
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
                    "sandbox": "http://mcp-sandbox:9100/mcp",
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
                channel_ids={"product-and-adr": "ch-adr", "engineering": "ch-eng"},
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

        # 1. Human posts @cto in Mattermost -> CTO pauses on publish_adr HITL gate
        s, hook_resp = bridge.handle(
            "POST",
            "/callbacks/mattermost/webhook",
            json.dumps(
                {
                    "token": "cb-secret",
                    "text": "@cto design auth service",
                    "post_id": "ctx-mvp-1",
                }
            ).encode(),
        )
        self.assertEqual(s, 200)
        self.assertIn("state=`input-required`", hook_resp["text"])

        # Bridge posted an interactive Approve card for CTO
        cto_tasks = store.list_tasks(role="cto", context_id="ctx-mvp-1")
        self.assertEqual(len(cto_tasks), 1)
        cto_task = cto_tasks[0]
        self.assertEqual(cto_task.state, TaskState.INPUT_REQUIRED)
        self.assertEqual(cto_task.hitl_gate, "adr_approval")

        # 2. Human clicks Approve -> CTO -> PM -> Developer -> QA -> pauses at pr_merge HITL gate
        s, action_resp = bridge.handle(
            "POST",
            "/callbacks/mattermost/action",
            json.dumps(
                {
                    "user_name": "milenko",
                    "context": {
                        "task_id": cto_task.task_id,
                        "role": "cto",
                        "gate": "adr_approval",
                        "decision": "approve",
                        "token": "cb-secret",
                    },
                }
            ).encode(),
        )
        self.assertEqual(s, 200)
        self.assertIn("Approved by @milenko", action_resp["update"]["message"])

        # Verify full chain executed in order
        self.assertEqual(store.get_task(cto_task.task_id).state, TaskState.COMPLETED)  # type: ignore[union-attr]
        pm_tasks = store.list_tasks(role="pm-orchestrator", context_id="ctx-mvp-1")
        dev_tasks = store.list_tasks(role="developer", context_id="ctx-mvp-1")
        qa_tasks = store.list_tasks(role="qa", context_id="ctx-mvp-1")
        self.assertEqual(pm_tasks[0].state, TaskState.COMPLETED)
        self.assertEqual(dev_tasks[0].state, TaskState.COMPLETED)
        self.assertEqual(qa_tasks[0].state, TaskState.INPUT_REQUIRED)
        self.assertEqual(qa_tasks[0].hitl_gate, "pr_merge")

        # Verify Jira, Sandbox Argo Workflows, and GitHub PR were invoked, and all Mattermost posts share one thread
        self.assertIn("mcp:create_jira_issue", external_calls)
        self.assertIn("mcp:create_pull_request", external_calls)
        self.assertEqual(
            [c for c in external_calls if c.startswith("kube:POST:")],
            [
                "kube:POST:/apis/argoproj.io/v1alpha1/namespaces/ai-factory-sandboxes/workflows",
                "kube:POST:/apis/argoproj.io/v1alpha1/namespaces/ai-factory-sandboxes/workflows",
            ],
        )
        # First post starts the thread; progress and starts reply in it,
        # outcomes (completed / failed / approval cards) are posted to the channel.
        self.assertNotIn("root_id", mm_posts[0])
        outcomes = [p for p in mm_posts[1:] if any(k in p["message"] for k in ("**completed**", "**failed**", "**input-required**"))]
        self.assertTrue(outcomes)
        self.assertTrue(all("root_id" not in p for p in outcomes))
        self.assertTrue(all(p.get("root_id") == "mm-post-1" for p in mm_posts[1:] if p not in outcomes))
        store.close()
        bridge.threads.close()


if __name__ == "__main__":
    unittest.main()
