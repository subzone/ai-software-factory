from __future__ import annotations

import json
import pathlib
import sys
import unittest
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "mattermost-bridge" / "src"))
sys.path.insert(0, str(ROOT / "services" / "mcp-sandbox" / "src"))
sys.path.insert(0, str(ROOT / "services" / "mcp-observability" / "src"))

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
from mcp_observability.app import MCPObservabilityRouter
from mcp_observability.client import ObservabilityClient
from mcp_sandbox.app import MCPSandboxRouter
from mcp_sandbox.runner import KubernetesSandboxRunner

ROLES_YAML = ROOT / "services" / "agent-runtime" / "roles.yaml"


class SRELoopIntegrationTests(unittest.TestCase):
    def test_alertmanager_sre_rca_to_devops_gitops_pr_and_resolve(self) -> None:
        registry = RoleRegistry.from_yaml(ROLES_YAML, active_roles=["sre", "devops"])
        store = TaskStore(":memory:")

        mm_posts: list[dict[str, Any]] = []
        mm_seq = 0
        recorded_actions: list[str] = []
        llm_calls = 0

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
            return 201, {"id": f"sre-post-{mm_seq}"}

        def fake_obs_get(url: str, headers: dict[str, str], timeout: int) -> tuple[int, Any]:
            recorded_actions.append(f"obs:{url.split('?')[0]}")
            if "/api/v1/query" in url:
                return 200, {
                    "status": "success",
                    "data": {"resultType": "vector", "result": [{"metric": {"pod": "mcp-memory-xyz"}, "value": [1, "5"]}]},
                }
            if "/loki/api/v1/query_range" in url:
                return 200, {
                    "data": {
                        "result": [
                            {
                                "stream": {"pod": "mcp-memory-xyz"},
                                "values": [["1700000000", "Error: OOMKilled while loading memory graph"]],
                            }
                        ]
                    }
                }
            if "/api/v1/applications/mcp-memory" in url:
                return 200, {
                    "metadata": {"name": "mcp-memory"},
                    "status": {
                        "health": {"status": "Degraded"},
                        "sync": {"status": "Synced"},
                        "resources": [
                            {
                                "kind": "Pod",
                                "name": "mcp-memory-xyz",
                                "namespace": "mcp-servers",
                                "status": "Synced",
                                "health": {"status": "Degraded", "message": "CrashLoopBackOff"},
                            }
                        ],
                    },
                }
            return 404, {"error": "not found"}

        def fake_kube(
            method: str,
            path: str,
            payload: dict[str, Any] | None,
            headers: dict[str, str],
            timeout: int,
        ) -> tuple[int, Any]:
            recorded_actions.append(f"kube:{method}:{path}")
            return 201, {"metadata": {"name": payload["metadata"]["name"]}}  # type: ignore[index]

        obs_router = MCPObservabilityRouter(
            ObservabilityClient(
                prometheus_url="http://prometheus:80",
                alertmanager_url="http://alertmanager:9093",
                loki_url="http://loki:3100",
                argocd_url="http://argocd:80",
                transport=fake_obs_get,
            )
        )
        sandbox_router = MCPSandboxRouter(
            KubernetesSandboxRunner(
                namespace="ai-factory-sandboxes",
                mode="argo-workflow",
                token="test-token",
                transport=fake_kube,
            )
        )

        def mcp_transport(url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
            if "observability" in url:
                return obs_router.handle("POST", "/mcp", json.dumps(payload).encode())
            if "sandbox" in url:
                return sandbox_router.handle("POST", "/mcp", json.dumps(payload).encode())
            if payload["method"] == "tools/list":
                if "atlassian" in url:
                    return 200, {
                        "result": {
                            "tools": [
                                {"name": "create_confluence_page", "description": "Create Confluence page"},
                                {"name": "create_jira_issue", "description": "Create Jira incident"},
                            ]
                        }
                    }
                if "github" in url:
                    return 200, {
                        "result": {
                            "tools": [
                                {"name": "create_pull_request", "description": "Open GitOps PR"},
                            ]
                        }
                    }
            if payload["method"] == "tools/call":
                tname = payload["params"]["name"]
                recorded_actions.append(f"mcp:{tname}")
                if tname == "create_jira_issue":
                    return 200, {"result": {"key": "FACT-201"}}
                if tname == "create_confluence_page":
                    return 200, {"result": {"page_id": "conf-999"}}
                if tname == "create_pull_request":
                    return 200, {"result": {"pr_url": "https://github.com/subzone/argocd-app-of-apps/pull/88"}}
            return 404, {"error": "unknown mcp"}

        role_turns: dict[str, int] = {}

        def fake_llm(
            url: str,
            headers: dict[str, str],
            payload: dict[str, Any],
            timeout: int,
        ) -> tuple[int, dict[str, Any]]:
            nonlocal llm_calls
            llm_calls += 1
            tags = (payload.get("metadata") or {}).get("tags") or []
            role = tags[1] if len(tags) > 1 else ""
            turn = role_turns.get(role, 0) + 1
            role_turns[role] = turn

            if role == "sre":
                if turn == 1:
                    return 200, {
                        "choices": [
                            {
                                "message": {
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "sre-1",
                                            "type": "function",
                                            "function": {
                                                "name": "prom_query",
                                                "arguments": json.dumps({"query": "kube_pod_container_status_restarts_total{namespace='mcp-servers'}"}),
                                            },
                                        },
                                        {
                                            "id": "sre-2",
                                            "type": "function",
                                            "function": {
                                                "name": "loki_query_logs",
                                                "arguments": json.dumps({"query": "{namespace='mcp-servers',pod=~'mcp-memory.*'}"}),
                                            },
                                        },
                                        {
                                            "id": "sre-3",
                                            "type": "function",
                                            "function": {
                                                "name": "argocd_get_app",
                                                "arguments": json.dumps({"name": "mcp-memory"}),
                                            },
                                        },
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
                                            "id": "sre-4",
                                            "type": "function",
                                            "function": {
                                                "name": "create_confluence_page",
                                                "arguments": json.dumps({"space": "FACTORY", "title": "Postmortem: mcp-memory OOMKilled"}),
                                            },
                                        },
                                        {
                                            "id": "sre-5",
                                            "type": "function",
                                            "function": {
                                                "name": "create_jira_issue",
                                                "arguments": json.dumps({"project": "FACT", "summary": "FACT-201 mcp-memory OOMKilled"}),
                                            },
                                        },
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
                                            "id": "sre-6",
                                            "type": "function",
                                            "function": {
                                                "name": "delegate_a2a",
                                                "arguments": json.dumps(
                                                    {
                                                        "target_role": "devops",
                                                        "action": "remediate_gitops",
                                                        "summary": "Raise mcp-memory memory limit to 256Mi for FACT-201",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                return 200, {"choices": [{"message": {"content": "SRE logged FACT-201 & handed off to DevOps.", "tool_calls": []}}]}

            if role == "devops":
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
                                                        "repo_url": "https://github.com/subzone/argocd-app-of-apps.git",
                                                        "branch": "fix/mcp-memory-crashloop",
                                                        "command": "helm lint apps/mcp-servers",
                                                    }
                                                ),
                                            },
                                        },
                                        {
                                            "id": "dev-2",
                                            "type": "function",
                                            "function": {
                                                "name": "create_pull_request",
                                                "arguments": json.dumps(
                                                    {
                                                        "branch": "fix/mcp-memory-crashloop",
                                                        "title": "fix(mcp-memory): bump memory limit to 256Mi (FACT-201)",
                                                    }
                                                ),
                                            },
                                        },
                                    ],
                                }
                            }
                        ]
                    }
                # Request human merge/self-update approval -> pauses in input-required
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
                                            "name": "factory_self_update",
                                            "arguments": json.dumps({"pr_url": "https://github.com/subzone/argocd-app-of-apps/pull/88"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                }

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
                    "observability": "http://mcp-observability:9200/mcp",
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
                channel_ids={"ops-sre": "ch-sre"},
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
            alert_payload = {
                "groupKey": "gk-mem",
                "alerts": [
                    {
                        "status": "firing",
                        "fingerprint": "fp-mem-oom",
                        "labels": {
                            "alertname": "PodCrashLooping",
                            "severity": "critical",
                            "namespace": "mcp-servers",
                            "pod": "mcp-memory-xyz",
                        },
                        "annotations": {"summary": "mcp-memory pod restarting repeatedly"},
                    }
                ],
            }
            s1, r1 = bridge.handle("POST", "/webhooks/alertmanager", json.dumps(alert_payload).encode())
            self.assertEqual(s1, 200)
            self.assertEqual(len(r1["dispatched"]), 1)

            ctx_id = "incident-fp-mem-oom"
            sre_tasks = store.list_tasks(role="sre", context_id=ctx_id)
            devops_tasks = store.list_tasks(role="devops", context_id=ctx_id)
            self.assertEqual(sre_tasks[0].state, TaskState.COMPLETED)
            self.assertEqual(devops_tasks[0].state, TaskState.INPUT_REQUIRED)
            self.assertEqual(devops_tasks[0].hitl_gate, "factory_self_update")

            # Verify telemetry, Confluence, Jira, sandbox, and GitHub PR calls all ran
            self.assertIn("obs:http://prometheus:80/api/v1/query", recorded_actions)
            self.assertIn("obs:http://loki:3100/loki/api/v1/query_range", recorded_actions)
            self.assertIn("obs:http://argocd:80/api/v1/applications/mcp-memory", recorded_actions)
            self.assertIn("mcp:create_confluence_page", recorded_actions)
            self.assertIn("mcp:create_jira_issue", recorded_actions)
            self.assertIn("mcp:create_pull_request", recorded_actions)
            self.assertIn(
                "kube:POST:/apis/argoproj.io/v1alpha1/namespaces/ai-factory-sandboxes/workflows",
                recorded_actions,
            )

            # Resolved alert updates the same #ops-sre thread with zero additional LLM calls
            calls_before_resolve = llm_calls
            resolved_payload = {"alerts": [{**alert_payload["alerts"][0], "status": "resolved"}]}
            s2, r2 = bridge.handle("POST", "/webhooks/alertmanager", json.dumps(resolved_payload).encode())
            self.assertEqual(s2, 200)
            self.assertEqual(r2["resolved"], [ctx_id])
            self.assertEqual(llm_calls, calls_before_resolve)

            # First post starts the thread; progress and starts reply in it,
            # outcomes (completed / failed / approval cards) are posted to the channel.
            self.assertNotIn("root_id", mm_posts[0])
            outcomes = [p for p in mm_posts[1:] if any(k in p["message"] for k in ("**completed**", "**failed**", "**input-required**"))]
            self.assertTrue(outcomes)
            self.assertTrue(all("root_id" not in p for p in outcomes))
            self.assertTrue(all(p.get("root_id") == "sre-post-1" for p in mm_posts[1:] if p not in outcomes))
            self.assertIn("RESOLVED", mm_posts[-1]["message"])
        finally:
            store.close()
            bridge.threads.close()


if __name__ == "__main__":
    unittest.main()
