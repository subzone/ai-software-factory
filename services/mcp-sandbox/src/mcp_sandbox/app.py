"""MCP Streamable HTTP JSON-RPC 2.0 server for ephemeral sandboxes."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .runner import KubernetesSandboxRunner, SandboxSecurityError

TOOLS_CATALOG: list[dict[str, Any]] = [
    {
        "name": "sandbox_run_workflow",
        "description": "Launch an ephemeral Argo Workflow (or K8s Job) in ai-factory-sandboxes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_url": {"type": "string"},
                "branch": {"type": "string"},
                "command": {"type": "string"},
                "image": {"type": "string"},
                "namespace": {"type": "string"},
                "deadline_seconds": {"type": "integer"},
                "mode": {"type": "string", "enum": ["argo-workflow", "k8s-job"]},
            },
            "required": ["repo_url", "branch", "command"],
        },
    },
    {
        "name": "sandbox_get_status",
        "description": (
            "Check a sandbox run. Waits up to wait_seconds (default 25) for it to finish; "
            "a finished run includes logs_tail (the end of the test output), so you can "
            "see failures without calling sandbox_get_logs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "mode": {"type": "string", "enum": ["argo-workflow", "k8s-job"]},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 25},
            },
            "required": ["run_id"],
        },
    },
    {
        "name": "sandbox_get_logs",
        "description": "Fetch the last lines of a sandbox run's output (truncated to 16KB).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "pod_name": {"type": "string"},
            },
            "required": ["run_id"],
        },
    },
    {
        "name": "sandbox_cleanup",
        "description": "Delete a sandbox workflow or job immediately.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "mode": {"type": "string", "enum": ["argo-workflow", "k8s-job"]},
            },
            "required": ["run_id"],
        },
    },
]


class MCPSandboxRouter:
    """MCP Streamable HTTP dispatcher for sandbox operations."""

    def __init__(self, runner: KubernetesSandboxRunner) -> None:
        self.runner = runner

    def handle(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_path = urlparse(path).path.rstrip("/") or "/"
        if method == "GET" and clean_path == "/healthz":
            return HTTPStatus.OK, {
                "status": "ok",
                "namespace": self.runner.namespace,
                "mode": self.runner.mode,
            }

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
                    "serverInfo": {"name": "ai-factory-mcp-sandbox", "version": "0.2.0"},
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
            if name == "sandbox_run_workflow":
                out = self.runner.submit(
                    repo_url=str(args["repo_url"]),
                    branch=str(args["branch"]),
                    command=args["command"],
                    image=args.get("image"),
                    namespace=args.get("namespace"),
                    deadline_seconds=int(args.get("deadline_seconds", 600)),
                    mode=args.get("mode"),
                )
            elif name == "sandbox_get_status":
                out = self.runner.status(
                    run_id=str(args["run_id"]),
                    mode=args.get("mode"),
                    wait_seconds=max(0, min(25, int(args.get("wait_seconds", 25)))),
                )
            elif name == "sandbox_get_logs":
                out = self.runner.logs(
                    run_id=str(args["run_id"]),
                    pod_name=args.get("pod_name"),
                )
            elif name == "sandbox_cleanup":
                out = self.runner.cleanup(
                    run_id=str(args["run_id"]),
                    mode=args.get("mode"),
                )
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
        except (SandboxSecurityError, KeyError, RuntimeError, ValueError) as exc:
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": str(exc)}],
                },
            }


def make_handler(router: MCPSandboxRouter) -> type[BaseHTTPRequestHandler]:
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
    port = int(os.environ.get("PORT", "9100"))
    runner = KubernetesSandboxRunner(
        namespace=os.environ.get("SANDBOX_NAMESPACE", "ai-factory-sandboxes"),
        mode=os.environ.get("SANDBOX_MODE", "argo-workflow"),
        default_image=os.environ.get("SANDBOX_DEFAULT_IMAGE", "python:3.12-slim"),
        ttl_seconds=int(os.environ.get("SANDBOX_TTL_SECONDS", "600")),
    )
    router = MCPSandboxRouter(runner=runner)
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(router))
    print(f"MCP Sandbox listening on :{port} (ns={runner.namespace}, mode={runner.mode})")
    server.serve_forever()


if __name__ == "__main__":
    main()
