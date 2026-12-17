"""MCP Streamable HTTP JSON-RPC 2.0 server for read-only observability."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .client import ObservabilityClient

TOOLS_CATALOG: list[dict[str, Any]] = [
    {
        "name": "prom_query",
        "description": "Execute a read-only instant PromQL query (capped at 50 series).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "time": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "prom_query_range",
        "description": "Execute a read-only range PromQL query (capped at 50 series).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "step": {"type": "string"},
            },
            "required": ["query", "start", "end"],
        },
    },
    {
        "name": "alertmanager_list_alerts",
        "description": "List Alertmanager alerts filtered by severity, namespace, or alertname.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "severity": {"type": "string"},
                "namespace": {"type": "string"},
                "alertname": {"type": "string"},
                "active_only": {"type": "boolean"},
            },
        },
    },
    {
        "name": "loki_query_logs",
        "description": "Query Loki logs via LogQL (output truncated to 16KB).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
                "since_minutes": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "argocd_list_apps",
        "description": "List ArgoCD Applications with health and sync status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "health_status": {"type": "string"},
                "sync_status": {"type": "string"},
            },
        },
    },
    {
        "name": "argocd_get_app",
        "description": "Inspect a single ArgoCD Application and its degraded/OutOfSync resources.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
            },
            "required": ["name"],
        },
    },
]


class MCPObservabilityRouter:
    """MCP Streamable HTTP dispatcher exposing strictly read-only telemetry tools."""

    def __init__(self, client: ObservabilityClient) -> None:
        self.client = client

    def handle(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_path = urlparse(path).path.rstrip("/") or "/"
        if method == "GET" and clean_path == "/healthz":
            return HTTPStatus.OK, {"status": "ok", "read_only": True}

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
                    "serverInfo": {"name": "ai-factory-mcp-observability", "version": "0.3.0"},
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
            if name == "prom_query":
                out = self.client.prom_query(
                    query=str(args["query"]),
                    time_ts=args.get("time"),
                )
            elif name == "prom_query_range":
                out = self.client.prom_query_range(
                    query=str(args["query"]),
                    start=str(args["start"]),
                    end=str(args["end"]),
                    step=str(args.get("step") or "60s"),
                )
            elif name == "alertmanager_list_alerts":
                out = self.client.alertmanager_list_alerts(
                    severity=args.get("severity"),
                    namespace=args.get("namespace"),
                    alertname=args.get("alertname"),
                    active_only=bool(args.get("active_only", True)),
                )
            elif name == "loki_query_logs":
                out = self.client.loki_query_logs(
                    query=str(args["query"]),
                    limit=int(args.get("limit", 100)),
                    since_minutes=int(args.get("since_minutes", 30)),
                )
            elif name == "argocd_list_apps":
                out = self.client.argocd_list_apps(
                    health_status=args.get("health_status"),
                    sync_status=args.get("sync_status"),
                )
            elif name == "argocd_get_app":
                out = self.client.argocd_get_app(name=str(args["name"]))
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


def make_handler(router: MCPObservabilityRouter) -> type[BaseHTTPRequestHandler]:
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
    port = int(os.environ.get("PORT", "9200"))
    client = ObservabilityClient(
        prometheus_url=os.environ.get("PROMETHEUS_URL", "http://prometheus-server.prometheus.svc.cluster.local:80"),
        alertmanager_url=os.environ.get("ALERTMANAGER_URL", "http://prometheus-alertmanager.prometheus.svc.cluster.local:9093"),
        loki_url=os.environ.get("LOKI_URL", "http://loki-v2.loki.svc.cluster.local:3100"),
        argocd_url=os.environ.get("ARGOCD_URL", "http://argocd-server.argocd.svc.cluster.local:80"),
        argocd_token=os.environ.get("ARGOCD_TOKEN", ""),
    )
    router = MCPObservabilityRouter(client=client)
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(router))
    print(f"MCP Observability (read-only) listening on :{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
