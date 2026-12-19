"""MCP Streamable HTTP JSON-RPC 2.0 server: web_search and web_fetch."""

from __future__ import annotations

import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .web import WebClient, WebError

VERSION = "0.4.21"

TOOLS_CATALOG: list[dict[str, Any]] = [
    {
        "name": "web_search",
        "description": "Search the public web. Returns titles, URLs and snippets. Use several focused queries "
                       "(competitors, pricing, market size, regulations, data sources) rather than one broad one.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "limit": {"type": "integer", "description": "Max results, 1-15 (default 8)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": "Read a public web page as plain text (HTML is converted). Use it on search results to "
                       "verify facts and cite sources. Internal and private addresses are refused.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "http(s) URL"},
                "max_chars": {"type": "integer", "description": "Max characters of text, 500-40000 (default 12000)"},
            },
            "required": ["url"],
        },
    },
]


class MCPWebRouter:
    def __init__(self, client: WebClient) -> None:
        self.client = client

    def handle(self, method: str, path: str, body: bytes | None = None) -> tuple[int, dict[str, Any]]:
        clean_path = urlparse(path).path.rstrip("/") or "/"
        if method == "GET" and clean_path == "/healthz":
            return HTTPStatus.OK, {"status": "ok", "search_engine": self.client.engine}
        if clean_path != "/mcp":
            return HTTPStatus.NOT_FOUND, {"error": "Not found"}
        if method != "POST":
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"}
        try:
            rpc = json.loads((body or b"{}").decode("utf-8"))
        except json.JSONDecodeError:
            return HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None,
                                            "error": {"code": -32700, "message": "Invalid JSON"}}
        rpc_id, rpc_method, params = rpc.get("id"), rpc.get("method"), rpc.get("params") or {}
        if rpc_method == "initialize":
            return HTTPStatus.OK, {"jsonrpc": "2.0", "id": rpc_id, "result": {
                "protocolVersion": "2025-03-26",
                "serverInfo": {"name": "ai-factory-mcp-web", "version": VERSION},
                "capabilities": {"tools": {}}}}
        if rpc_method == "tools/list":
            return HTTPStatus.OK, {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": TOOLS_CATALOG}}
        if rpc_method == "tools/call":
            return self._call_tool(rpc_id, params)
        return HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": rpc_id,
                                        "error": {"code": -32601, "message": f"Unsupported method: {rpc_method}"}}

    def _call_tool(self, rpc_id: Any, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        name = str(params.get("name") or "")
        args = dict(params.get("arguments") or {})
        try:
            if name == "web_search":
                out = self.client.search(str(args.get("query") or ""), int(args.get("limit") or 8))
            elif name == "web_fetch":
                out = self.client.fetch(str(args.get("url") or ""), int(args.get("max_chars") or 12000))
            else:
                return HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": rpc_id,
                                                "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        except (WebError, ValueError, KeyError) as exc:
            print(f"{name} failed: {exc}", file=sys.stderr)
            return HTTPStatus.OK, {"jsonrpc": "2.0", "id": rpc_id,
                                   "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]}}
        return HTTPStatus.OK, {"jsonrpc": "2.0", "id": rpc_id, "result": {
            "isError": False, "structuredContent": out, "content": [{"type": "text", "text": json.dumps(out)}]}}


def make_handler(router: MCPWebRouter) -> type[BaseHTTPRequestHandler]:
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
    port = int(os.environ.get("PORT", "9500"))
    client = WebClient(brave_api_key=os.environ.get("BRAVE_API_KEY", ""),
                       searxng_url=os.environ.get("SEARXNG_URL", ""),
                       timeout=int(os.environ.get("WEB_TIMEOUT_SECONDS", "20")))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(MCPWebRouter(client)))
    print(f"MCP Web listening on :{port} (search: {client.engine})")
    server.serve_forever()


if __name__ == "__main__":
    main()
