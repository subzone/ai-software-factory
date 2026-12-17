"""MCP Streamable HTTP JSON-RPC 2.0 server for AppSec & FinOps tools."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .scanners import DEFAULT_BUDGET_THRESHOLD_USD, SecurityFinOpsClient

TOOLS_CATALOG: list[dict[str, Any]] = [
    {
        "name": "security_scan_secrets",
        "description": "Scan text or repository path for leaked secrets (redacts matches).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "target_path": {"type": "string"},
            },
        },
    },
    {
        "name": "security_scan_sast",
        "description": "Run Semgrep SAST scan on a path (capped at 50 findings).",
        "inputSchema": {
            "type": "object",
            "properties": {"target_path": {"type": "string"}},
            "required": ["target_path"],
        },
    },
    {
        "name": "security_scan_image",
        "description": "Scan container image with Trivy for HIGH/CRITICAL CVEs.",
        "inputSchema": {
            "type": "object",
            "properties": {"image": {"type": "string"}},
            "required": ["image"],
        },
    },
    {
        "name": "finops_estimate_cost",
        "description": "Estimate infrastructure monthly/diff cost via Infracost.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_path": {"type": "string"},
                "threshold_usd": {"type": "number"},
            },
            "required": ["target_path"],
        },
    },
    {
        "name": "finops_llm_quota_report",
        "description": "Report per-provider LLM request, token, and 429 rate-limit telemetry.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class MCPSecurityRouter:
    """MCP Streamable HTTP dispatcher for AppSec and FinOps checks."""

    def __init__(self, client: SecurityFinOpsClient) -> None:
        self.client = client

    def handle(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_path = urlparse(path).path.rstrip("/") or "/"
        if method == "GET" and clean_path == "/healthz":
            return HTTPStatus.OK, {"status": "ok"}

        if clean_path != "/mcp":
            return HTTPStatus.NOT_FOUND, {"error": "Not found"}
        if method != "POST":
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"}

        try:
            rpc = json.loads((body or b"{}").decode("utf-8"))
        except json.JSONDecodeError:
            return HTTPStatus.BAD_REQUEST, {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Invalid JSON"},
            }

        rpc_id = rpc.get("id")
        rpc_method = rpc.get("method")
        params = rpc.get("params") or {}

        if rpc_method == "initialize":
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "serverInfo": {"name": "ai-factory-mcp-security", "version": "0.4.0"},
                    "capabilities": {"tools": {}},
                },
            }

        if rpc_method == "tools/list":
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"tools": TOOLS_CATALOG},
            }

        if rpc_method == "tools/call":
            return self._call_tool(rpc_id, params)

        return HTTPStatus.BAD_REQUEST, {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": -32601, "message": f"Unsupported method: {rpc_method}"},
        }

    def _call_tool(self, rpc_id: Any, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        name = str(params.get("name") or "")
        args = dict(params.get("arguments") or {})
        try:
            if name == "security_scan_secrets":
                out = self.client.security_scan_secrets(
                    text=str(args.get("text") or ""),
                    target_path=str(args.get("target_path") or ""),
                )
            elif name == "security_scan_sast":
                out = self.client.security_scan_sast(target_path=str(args["target_path"]))
            elif name == "security_scan_image":
                out = self.client.security_scan_image(image=str(args["image"]))
            elif name == "finops_estimate_cost":
                out = self.client.finops_estimate_cost(
                    target_path=str(args["target_path"]),
                    threshold_usd=args.get("threshold_usd"),
                )
            elif name == "finops_llm_quota_report":
                out = self.client.finops_llm_quota_report()
            else:
                return HTTPStatus.BAD_REQUEST, {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {name}"},
                }
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "isError": False,
                    "structuredContent": out,
                    "content": [{"type": "text", "text": json.dumps(out)}],
                },
            }
        except (KeyError, RuntimeError, ValueError) as exc:
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": str(exc)}],
                },
            }


def make_handler(router: MCPSecurityRouter) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def _dispatch(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length > 0 else b""
            status, payload = router.handle(method, self.path, body)
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return Handler


def main() -> None:
    port = int(os.environ.get("PORT", "9300"))
    client = SecurityFinOpsClient(
        prometheus_url=os.environ.get(
            "PROMETHEUS_URL", "http://prometheus-server.prometheus.svc.cluster.local:80"
        ),
        litellm_url=os.environ.get(
            "LITELLM_BASE_URL", "http://litellm.ollama.svc.cluster.local:4000"
        ),
        litellm_api_key=os.environ.get("LITELLM_API_KEY", ""),
        default_budget_threshold_usd=float(
            os.environ.get("FINOPS_BUDGET_THRESHOLD_USD", str(DEFAULT_BUDGET_THRESHOLD_USD))
        ),
    )
    router = MCPSecurityRouter(client=client)
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(router))
    print(f"MCP Security & FinOps listening on :{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
