"""MCP Streamable HTTP JSON-RPC 2.0 server for institutional memory."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .store import VALID_KINDS, MemoryBackend

TOOLS_CATALOG: list[dict[str, Any]] = [
    {
        "name": "memory_store",
        "description": "Store an institutional memory record (PRD, ADR, postmortem, runbook, convention, finops_report).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": sorted(VALID_KINDS)},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "source_url": {"type": "string"},
                "author_role": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["kind", "title", "summary"],
        },
    },
    {
        "name": "memory_search",
        "description": "Search institutional memory records by keyword and optional kind.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "kind": {"type": "string", "enum": sorted(VALID_KINDS)},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_list_recent",
        "description": "List recent institutional memory records.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": sorted(VALID_KINDS)},
                "limit": {"type": "integer"},
            },
        },
    },
]


class MCPMemoryRouter:
    """MCP Streamable HTTP dispatcher for institutional memory."""

    def __init__(self, backend: MemoryBackend) -> None:
        self.backend = backend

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
                "weaviate_configured": bool(self.backend.weaviate_url),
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
                    "serverInfo": {"name": "ai-factory-mcp-memory", "version": "0.4.0"},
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
            if name == "memory_store":
                out = self.backend.store(
                    kind=str(args["kind"]),
                    title=str(args["title"]),
                    summary=str(args["summary"]),
                    source_url=str(args.get("source_url") or ""),
                    author_role=str(args.get("author_role") or "pm-orchestrator"),
                    tags=args.get("tags"),
                )
            elif name == "memory_search":
                out = self.backend.search(
                    query=str(args["query"]),
                    kind=args.get("kind"),
                    limit=int(args.get("limit", 10)),
                )
            elif name == "memory_list_recent":
                out = self.backend.list_recent(
                    kind=args.get("kind"),
                    limit=int(args.get("limit", 10)),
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
        except (KeyError, RuntimeError, ValueError) as exc:
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": str(exc)}],
                },
            }


def make_handler(router: MCPMemoryRouter) -> type[BaseHTTPRequestHandler]:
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
    port = int(os.environ.get("PORT", "9400"))
    backend = MemoryBackend(
        weaviate_url=os.environ.get("WEAVIATE_URL", ""),
        db_path=os.environ.get("MEMORY_DB_PATH", "/var/lib/ai-factory/memory.db"),
    )
    router = MCPMemoryRouter(backend=backend)
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(router))
    print(f"MCP Memory listening on :{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
