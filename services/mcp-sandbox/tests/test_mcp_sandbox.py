from __future__ import annotations

import json
import unittest
from typing import Any

from mcp_sandbox.app import MCPSandboxRouter
from mcp_sandbox.runner import (
    MAX_LOG_BYTES,
    KubernetesSandboxRunner,
    build_argo_workflow_manifest,
    build_k8s_job_manifest,
)


class MCPSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api_calls: list[tuple[str, str, dict[str, Any] | None]] = []

        def fake_kube(
            method: str,
            path: str,
            payload: dict[str, Any] | None,
            headers: dict[str, str],
            timeout: int,
        ) -> tuple[int, Any]:
            self.api_calls.append((method, path, payload))
            if method == "POST":
                return 201, {"metadata": {"name": payload["metadata"]["name"]}}  # type: ignore[index]
            if method == "GET" and "/log?" in path:
                return 200, "X" * (MAX_LOG_BYTES + 2048)
            if method == "GET" and "pods?" in path:
                return 200, {"items": [{"metadata": {"name": "sbx-pod-1"}}]}
            if method == "GET":
                return 200, {"status": {"phase": "Succeeded"}}
            if method == "DELETE":
                return 200, {"status": "Success"}
            return 404, {"error": "not found"}

        self.runner = KubernetesSandboxRunner(
            namespace="ai-factory-sandboxes",
            mode="argo-workflow",
            token="test-sa-token",
            transport=fake_kube,
        )
        self.router = MCPSandboxRouter(self.runner)

    def test_status_waits_and_includes_logs_from_main_container(self) -> None:
        phases = iter(["Running", "Running", "Failed"])
        calls: list[str] = []
        sleeps: list[float] = []

        def kube(method, path, payload, headers, timeout):
            calls.append(path)
            if "/log?" in path:
                return 200, "E   ModuleNotFoundError: No module named 'fastapi'\n"
            if "pods?" in path:
                return 200, {"items": [{"metadata": {"name": "sbx-9"},
                                        "spec": {"containers": [{"name": "wait"}, {"name": "main"}]}}]}
            return 200, {"status": {"phase": next(phases), "message": "Error (exit code 2)"}}

        runner = KubernetesSandboxRunner(namespace="ns", token="t", transport=kube, sleep_fn=sleeps.append)
        out = runner.status(run_id="sbx-9", wait_seconds=25)
        self.assertEqual(out["phase"], "Failed")
        self.assertTrue(out["finished"])
        self.assertIn("ModuleNotFoundError", out["logs_tail"])
        self.assertEqual(len(sleeps), 2)
        log_path = next(p for p in calls if "/log?" in p)
        self.assertIn("container=main", log_path)

        def gone(method, path, payload, headers, timeout):
            if "/log?" in path:
                return 404, {"kind": "Status", "reason": "NotFound"}
            if "pods?" in path:
                return 200, {"items": []}
            return 200, {"status": {"phase": "Failed"}}

        runner2 = KubernetesSandboxRunner(namespace="ns", token="t", transport=gone, sleep_fn=lambda s: None)
        self.assertIn("no longer exists", runner2.status(run_id="sbx-old")["logs_tail"])

    def test_manifests_enforce_non_root_and_disable_istio_injection(self) -> None:
        wf = build_argo_workflow_manifest(
            name="sbx-1",
            namespace="ai-factory-sandboxes",
            repo_url="https://github.com/subzone/app.git",
            branch="feat/fact-12",
            command=["pytest"],
        )
        self.assertEqual(wf["spec"]["podMetadata"]["annotations"]["sidecar.istio.io/inject"], "false")
        self.assertTrue(wf["spec"]["templates"][0]["container"]["securityContext"]["runAsNonRoot"])

        job = build_k8s_job_manifest(
            name="sbx-2",
            namespace="ai-factory-sandboxes",
            repo_url="https://github.com/subzone/app.git",
            branch="qa/fact-12",
            command=["pytest"],
        )
        self.assertEqual(job["spec"]["template"]["metadata"]["annotations"]["sidecar.istio.io/inject"], "false")
        self.assertEqual(job["spec"]["ttlSecondsAfterFinished"], 600)

    def test_mcp_initialize_list_and_submit_status_logs_cleanup(self) -> None:
        s, init_resp = self.router.handle(
            "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode()
        )
        self.assertEqual(s, 200)
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "ai-factory-mcp-sandbox")

        s, list_resp = self.router.handle(
            "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode()
        )
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(
            tool_names,
            ["sandbox_run_workflow", "sandbox_get_status", "sandbox_get_logs", "sandbox_cleanup"],
        )

        # Submit
        s, sub = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "sandbox_run_workflow",
                        "arguments": {
                            "repo_url": "https://github.com/subzone/app.git",
                            "branch": "ai/fact-12",
                            "command": "pytest -q",
                        },
                    },
                }
            ).encode(),
        )
        self.assertFalse(sub["result"]["isError"])
        run_id = sub["result"]["structuredContent"]["run_id"]

        # Status
        _, st = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "sandbox_get_status", "arguments": {"run_id": run_id}},
                }
            ).encode(),
        )
        self.assertEqual(st["result"]["structuredContent"]["phase"], "Succeeded")

        # Logs truncated at 16KB
        _, logs = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "sandbox_get_logs", "arguments": {"run_id": run_id}},
                }
            ).encode(),
        )
        log_text = logs["result"]["structuredContent"]["logs"]
        self.assertLessEqual(len(log_text.encode("utf-8")), MAX_LOG_BYTES)
        self.assertIn("truncated to 16KB limit", log_text)

        # Cleanup
        _, clean = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "sandbox_cleanup", "arguments": {"run_id": run_id}},
                }
            ).encode(),
        )
        self.assertTrue(clean["result"]["structuredContent"]["deleted"])

    def test_rejects_protected_branch_and_wrong_namespace(self) -> None:
        for bad_args in (
            {"repo_url": "https://github.com/subzone/app.git", "branch": "main", "command": "pytest"},
            {"repo_url": "https://github.com/subzone/app.git", "branch": "master", "command": "pytest"},
            {"repo_url": "https://github.com/subzone/app.git", "branch": "ai/ok", "namespace": "kube-system", "command": "pytest"},
        ):
            _, resp = self.router.handle(
                "POST",
                "/mcp",
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {"name": "sandbox_run_workflow", "arguments": bad_args},
                    }
                ).encode(),
            )
            self.assertTrue(resp["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
