from __future__ import annotations

import json
import unittest
from typing import Any

from mcp_observability.app import MCPObservabilityRouter
from mcp_observability.client import MAX_LOG_BYTES, MAX_SERIES, ObservabilityClient


class MCPObservabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.urls_called: list[str] = []

        def fake_get(url: str, headers: dict[str, str], timeout: int) -> tuple[int, Any]:
            self.urls_called.append(url)
            if "/api/v1/query_range" in url and "prometheus" in url:
                return 200, {
                    "status": "success",
                    "data": {"resultType": "matrix", "result": [{"metric": {"pod": "p1"}}]},
                }
            if "/api/v1/query" in url and "prometheus" in url:
                series = [{"metric": {"i": str(i)}, "value": [1, str(i)]} for i in range(MAX_SERIES + 15)]
                return 200, {"status": "success", "data": {"resultType": "vector", "result": series}}
            if "/api/v2/alerts" in url:
                return 200, [
                    {
                        "fingerprint": "fp-1",
                        "status": {"state": "active"},
                        "labels": {
                            "alertname": "PodCrashLooping",
                            "severity": "critical",
                            "namespace": "mcp-servers",
                            "pod": "mcp-memory-abc",
                        },
                        "annotations": {"summary": "mcp-memory crashing"},
                        "startsAt": "2026-12-17T20:00:00Z",
                    },
                    {
                        "fingerprint": "fp-2",
                        "status": {"state": "suppressed"},
                        "labels": {"alertname": "Noise", "severity": "info", "namespace": "default"},
                        "annotations": {"summary": "ignored"},
                    },
                ]
            if "/loki/api/v1/query_range" in url:
                big_line = "E" * (MAX_LOG_BYTES + 2048)
                return 200, {
                    "data": {
                        "result": [
                            {"stream": {"pod": "mcp-memory-abc"}, "values": [["1700000000", big_line]]}
                        ]
                    }
                }
            if url.endswith("/api/v1/applications"):
                return 200, {
                    "items": [
                        {
                            "metadata": {"name": "mcp-memory"},
                            "spec": {"destination": {"namespace": "mcp-servers"}},
                            "status": {
                                "health": {"status": "Degraded"},
                                "sync": {"status": "OutOfSync", "revision": "abc123"},
                            },
                        }
                    ]
                }
            if "/api/v1/applications/mcp-memory" in url:
                return 200, {
                    "metadata": {"name": "mcp-memory"},
                    "status": {
                        "health": {"status": "Degraded"},
                        "sync": {"status": "Synced"},
                        "operationState": {"phase": "Succeeded"},
                        "conditions": [],
                        "resources": [
                            {
                                "kind": "Deployment",
                                "name": "mcp-memory",
                                "namespace": "mcp-servers",
                                "status": "Synced",
                                "health": {"status": "Healthy"},
                            },
                            {
                                "kind": "Pod",
                                "name": "mcp-memory-abc",
                                "namespace": "mcp-servers",
                                "status": "OutOfSync",
                                "health": {"status": "Degraded", "message": "CrashLoopBackOff"},
                            },
                        ],
                    },
                }
            return 404, {"error": "not found"}

        self.router = MCPObservabilityRouter(
            ObservabilityClient(
                prometheus_url="http://prometheus:80",
                alertmanager_url="http://alertmanager:9093",
                loki_url="http://loki:3100",
                argocd_url="http://argocd:80",
                argocd_token="argo-tok",
                transport=fake_get,
            )
        )

    def test_initialize_and_read_only_tools_list(self) -> None:
        s, h = self.router.handle("GET", "/healthz")
        self.assertEqual(s, 200)
        self.assertTrue(h["read_only"])

        s, init = self.router.handle(
            "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode()
        )
        self.assertEqual(s, 200)
        self.assertEqual(init["result"]["serverInfo"]["name"], "ai-factory-mcp-observability")

        _, listed = self.router.handle(
            "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode()
        )
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "prom_query",
                "prom_query_range",
                "alertmanager_list_alerts",
                "loki_query_logs",
                "argocd_list_apps",
                "argocd_get_app",
            ],
        )

    def test_prom_series_capping_alert_filtering_loki_truncation_and_argocd(self) -> None:
        _, prom = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "prom_query", "arguments": {"query": "up"}},
                }
            ).encode(),
        )
        prom_sc = prom["result"]["structuredContent"]
        self.assertTrue(prom_sc["truncated"])
        self.assertEqual(prom_sc["series_count"], MAX_SERIES)

        _, alerts = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "alertmanager_list_alerts",
                        "arguments": {"severity": "critical", "namespace": "mcp-servers"},
                    },
                }
            ).encode(),
        )
        alerts_sc = alerts["result"]["structuredContent"]
        self.assertEqual(alerts_sc["count"], 1)
        self.assertEqual(alerts_sc["alerts"][0]["alertname"], "PodCrashLooping")

        _, logs = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "loki_query_logs", "arguments": {"query": '{namespace="mcp-servers"}'}},
                }
            ).encode(),
        )
        logs_sc = logs["result"]["structuredContent"]
        self.assertTrue(logs_sc["truncated"])
        self.assertLessEqual(len(logs_sc["logs"].encode("utf-8")), MAX_LOG_BYTES)

        _, apps = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "argocd_list_apps", "arguments": {"health_status": "Degraded"}},
                }
            ).encode(),
        )
        self.assertEqual(apps["result"]["structuredContent"]["count"], 1)

        _, app = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "argocd_get_app", "arguments": {"name": "mcp-memory"}},
                }
            ).encode(),
        )
        degraded = app["result"]["structuredContent"]["degraded_or_out_of_sync_resources"]
        self.assertEqual(len(degraded), 1)
        self.assertEqual(degraded[0]["name"], "mcp-memory-abc")


if __name__ == "__main__":
    unittest.main()
