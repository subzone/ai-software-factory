"""Streamable HTTP MCP client router with per-role allowlists and safety blocks."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable

from .models import RoleConfig

FORBIDDEN_MCP_TOOLS = frozenset(
    {
        "merge_pr",
        "merge_pull_request",
        "delete_namespace",
        "kubectl_apply",
        "apply_manifest",
    }
)


class MCPPermissionError(PermissionError):
    """Raised when a role attempts to invoke an unauthorized or forbidden MCP tool."""


class MCPError(RuntimeError):
    """Raised when an MCP server returns a JSON-RPC or HTTP error."""


MCPTransportFn = Callable[[str, dict[str, Any], int], tuple[int, dict[str, Any]]]


def _urllib_mcp_post(url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {"error": {"code": exc.code, "message": body}}


def default_mcp_endpoints_from_env() -> dict[str, str]:
    mapping = {
        "atlassian": os.environ.get("MCP_ATLASSIAN_URL", "").strip(),
        "github": os.environ.get("MCP_GITHUB_URL", "").strip(),
        "kubernetes": os.environ.get("MCP_KUBERNETES_URL", "").strip(),
        "filesystem": os.environ.get("MCP_FILESYSTEM_URL", "").strip(),
        "sandbox": os.environ.get("MCP_SANDBOX_URL", "").strip(),
        "observability": os.environ.get("MCP_OBSERVABILITY_URL", "").strip(),
        "security": os.environ.get("MCP_SECURITY_URL", "").strip(),
        "memory": os.environ.get("MCP_MEMORY_URL", "").strip(),
    }
    return {k: v for k, v in mapping.items() if v}


class MCPToolRouter:
    """Discovers and invokes MCP tools scoped strictly to each role's allowed_mcps."""

    def __init__(
        self,
        endpoints: dict[str, str],
        transport: MCPTransportFn | None = None,
        timeout: int = 30,
    ) -> None:
        self.endpoints = {k: v.rstrip("/") for k, v in endpoints.items() if v}
        self._transport = transport or _urllib_mcp_post
        self._timeout = timeout
        self._tool_cache: dict[str, list[dict[str, Any]]] = {}

    def list_tools_for_role(self, role: RoleConfig) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Return OpenAI-format tool specs and a tool_name -> mcp_server map."""
        openai_tools: list[dict[str, Any]] = []
        tool_owners: dict[str, str] = {}

        for server_name in role.allowed_mcps:
            url = self.endpoints.get(server_name)
            if not url:
                continue
            tools = self._fetch_tools(server_name, url)
            for tool in tools:
                name = str(tool.get("name") or "")
                if not name or name in FORBIDDEN_MCP_TOOLS:
                    continue
                if name in tool_owners:
                    continue
                tool_owners[name] = server_name
                openai_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": name,
                            "description": str(tool.get("description") or f"{server_name} tool {name}"),
                            "parameters": tool.get("inputSchema")
                            or {"type": "object", "properties": {}},
                        },
                    }
                )
        return openai_tools, tool_owners

    def call_tool(
        self,
        role: RoleConfig,
        tool_name: str,
        arguments: dict[str, Any],
        tool_owners: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if tool_name in FORBIDDEN_MCP_TOOLS:
            raise MCPPermissionError(
                f"Tool '{tool_name}' is permanently blocked; human approval/merge is required."
            )

        owners = tool_owners
        if owners is None:
            _, owners = self.list_tools_for_role(role)

        server_name = owners.get(tool_name)
        if not server_name or server_name not in role.allowed_mcps:
            raise MCPPermissionError(
                f"Role '{role.role}' is not permitted to invoke tool '{tool_name}'"
            )

        url = self.endpoints.get(server_name)
        if not url:
            raise MCPError(f"MCP server '{server_name}' endpoint is not configured")

        status, resp = self._transport(
            url,
            {
                "jsonrpc": "2.0",
                "id": f"call-{tool_name}",
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
            self._timeout,
        )
        if status >= 400 or "error" in resp:
            raise MCPError(f"MCP tool '{tool_name}' on '{server_name}' failed: {resp}")
        return dict(resp.get("result") or {})

    def _fetch_tools(self, server_name: str, url: str) -> list[dict[str, Any]]:
        if server_name in self._tool_cache:
            return self._tool_cache[server_name]
        status, resp = self._transport(
            url,
            {"jsonrpc": "2.0", "id": f"list-{server_name}", "method": "tools/list", "params": {}},
            self._timeout,
        )
        if status >= 400 or "error" in resp:
            return []
        tools = list((resp.get("result") or {}).get("tools") or [])
        self._tool_cache[server_name] = tools
        return tools
