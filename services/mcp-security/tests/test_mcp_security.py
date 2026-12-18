from __future__ import annotations

import json
import unittest
from typing import Any

from mcp_security.app import MCPSecurityRouter
from mcp_security.scanners import MAX_FINDINGS, SecurityFinOpsClient


class MCPSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw_secret = "ghp_1234567890ABCDEFGHIJKLMNOPQRSTUV"

        def fake_cmd(cmd: list[str]) -> tuple[int, str, str]:
            if cmd[0] == "semgrep":
                results = [
                    {
                        "check_id": f"rule-{i}",
                        "path": "app.py",
                        "start": {"line": i + 1},
                        "extra": {"severity": "ERROR" if i == 0 else "WARNING", "message": "issue"},
                    }
                    for i in range(MAX_FINDINGS + 10)
                ]
                return 1, json.dumps({"results": results}), ""
            if cmd[0] == "trivy":
                return 0, json.dumps(
                    {
                        "Results": [
                            {
                                "Vulnerabilities": [
                                    {
                                        "VulnerabilityID": "CVE-2026-0001",
                                        "PkgName": "openssl",
                                        "Severity": "CRITICAL",
                                        "FixedVersion": "3.2.1",
                                    }
                                ]
                            }
                        ]
                    }
                ), ""
            if cmd[0] == "infracost":
                return 0, json.dumps({"totalMonthlyCost": "40.50", "diffTotalMonthlyCost": "30.00"}), ""
            return 1, "", "unknown cmd"

        def fake_get(url: str, headers: dict[str, str], timeout: int) -> tuple[int, Any]:
            if "litellm_requests_metric" in url:
                return 200, {
                    "data": {
                        "result": [
                            {"metric": {"custom_llm_provider": "nvidia_nim"}, "value": [1, "120"]},
                            {"metric": {"custom_llm_provider": "groq"}, "value": [1, "45"]},
                        ]
                    }
                }
            if "litellm_deployment_failure_responses" in url:
                return 200, {
                    "data": {
                        "result": [
                            {"metric": {"custom_llm_provider": "groq"}, "value": [1, "4"]},
                        ]
                    }
                }
            return 200, {"data": {"result": []}}

        self.router = MCPSecurityRouter(
            SecurityFinOpsClient(
                prometheus_url="http://prometheus:80",
                litellm_url="http://litellm:4000",
                cmd_runner=fake_cmd,
                http_get=fake_get,
                which_fn=lambda _: None,
            )
        )

    def test_secret_scan_redacts_matches_and_blocks(self) -> None:
        _, resp = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "security_scan_secrets",
                        "arguments": {"text": f"GITHUB_TOKEN={self.raw_secret}"},
                    },
                }
            ).encode(),
        )
        sc = resp["result"]["structuredContent"]
        self.assertTrue(sc["blocked"])
        self.assertEqual(sc["count"], 1)
        serialized = json.dumps(sc)
        self.assertNotIn(self.raw_secret, serialized)
        self.assertIn("REDACTED", serialized)

    def test_sast_cap_trivy_block_infracost_gate_and_quota_report(self) -> None:
        _, sast = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "security_scan_sast", "arguments": {"target_path": "."}},
                }
            ).encode(),
        )
        sast_sc = sast["result"]["structuredContent"]
        self.assertTrue(sast_sc["truncated"])
        self.assertEqual(sast_sc["count"], MAX_FINDINGS)
        self.assertTrue(sast_sc["blocked"])

        _, img = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "security_scan_image", "arguments": {"image": "app:0.4.0"}},
                }
            ).encode(),
        )
        img_sc = img["result"]["structuredContent"]
        self.assertEqual(img_sc["critical"], 1)
        self.assertTrue(img_sc["blocked"])

        _, cost = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "finops_estimate_cost", "arguments": {"target_path": "infra/", "threshold_usd": 25.0}},
                }
            ).encode(),
        )
        cost_sc = cost["result"]["structuredContent"]
        self.assertTrue(cost_sc["requires_budget_gate"])
        self.assertEqual(cost_sc["diff_monthly_cost_usd"], 30.0)

        _, quota = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "finops_llm_quota_report", "arguments": {}},
                }
            ).encode(),
        )
        q_sc = quota["result"]["structuredContent"]
        self.assertEqual(q_sc["throttled_providers"], ["groq"])
        self.assertIn("generated_at", q_sc)

    def test_finops_quota_report_supports_litellm_total_metrics_by_model(self) -> None:
        def fake_total_get(url: str, headers: dict[str, str], timeout: int) -> tuple[int, Any]:
            if "litellm_requests_metric_total" in url:
                return 200, {
                    "data": {
                        "result": [
                            {"metric": {"model": "qwen/qwen4-35b-a3b"}, "value": [1, "7"]},
                        ]
                    }
                }
            if "litellm_total_tokens_metric_total" in url:
                return 200, {
                    "data": {
                        "result": [
                            {"metric": {"model": "qwen/qwen4-35b-a3b"}, "value": [1, "1420"]},
                        ]
                    }
                }
            return 200, {"data": {"result": []}}

        router = MCPSecurityRouter(
            SecurityFinOpsClient(
                prometheus_url="http://prometheus:80",
                litellm_url="http://litellm:4000",
                http_get=fake_total_get,
                which_fn=lambda _: None,
            )
        )
        _, resp = router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "finops_llm_quota_report", "arguments": {}},
                }
            ).encode(),
        )
        sc = resp["result"]["structuredContent"]
        self.assertTrue(sc["generated_at"])
        self.assertEqual(len(sc["providers"]), 1)
        self.assertEqual(sc["providers"][0]["provider"], "qwen/qwen4-35b-a3b")
        self.assertEqual(sc["providers"][0]["requests"], 7.0)
        self.assertEqual(sc["providers"][0]["tokens"], 1420.0)


if __name__ == "__main__":
    unittest.main()
