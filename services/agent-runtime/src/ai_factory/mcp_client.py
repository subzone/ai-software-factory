"""Streamable HTTP MCP client router with session support, allowlists, and safety blocks."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from typing import Any, Callable

from .models import RoleConfig

# Parameters that read files on the MCP server's own disk: agents cannot put files there,
# so offering them only produces "file does not exist" loops. The content goes inline.
STRIPPED_TOOL_PARAMS: dict[str, frozenset[str]] = {
    "confluence_create_page": frozenset({"content_file"}),
    "confluence_update_page": frozenset({"content_file"}),
    "confluence_upload_attachment": frozenset({"file_path"}),
}
HIDDEN_TOOLS = frozenset({"confluence_upload_attachments"})

# Servers with large tool catalogues are cut to the tools agents actually use. Every tool schema is
# sent on every model call: the full Atlassian catalogue alone was 97 tools (~25k tokens per call),
# of which agents used about 15. Servers not listed here offer all their tools.
ALLOWED_TOOLS: dict[str, frozenset[str]] = {
    "atlassian": frozenset({
        "jira_get_issue", "jira_search", "jira_add_comment", "jira_create_issue", "jira_update_issue",
        "jira_transition_issue", "jira_get_transitions", "jira_get_project_issues",
        "confluence_get_page", "confluence_search", "confluence_create_page", "confluence_update_page",
        "confluence_add_comment", "confluence_get_page_children", "confluence_get_space_page_tree",
        "confluence_move_page",
    }),
}


def _agent_schema(name: str, schema: dict[str, Any] | None) -> dict[str, Any]:
    schema = dict(schema or {"type": "object", "properties": {}})
    strip = STRIPPED_TOOL_PARAMS.get(name)
    if strip:
        schema["properties"] = {k: v for k, v in (schema.get("properties") or {}).items() if k not in strip}
        if schema.get("required"):
            schema["required"] = [r for r in schema["required"] if r not in strip]
    return schema


def _agent_description(name: str, text: str) -> str:
    if name in STRIPPED_TOOL_PARAMS and "content_file" in STRIPPED_TOOL_PARAMS[name]:
        return text + " Pass the full page body inline in `content` (Markdown)."
    return text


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
RawHttpPostFn = Callable[[str, dict[str, Any], dict[str, str], int], tuple[int, dict[str, str], str]]


def parse_mcp_response_body(raw: str) -> dict[str, Any]:
    """Parse either plain JSON or Streamable HTTP SSE (`data: {...}`) MCP payloads."""
    stripped = raw.strip()
    if not stripped:
        return {}
    if stripped.startswith("{"):
        return json.loads(stripped)
    last_obj: dict[str, Any] = {}
    for line in stripped.splitlines():
        if line.startswith("data: "):
            data_part = line[6:].strip()
            if data_part and data_part != "[DONE]":
                last_obj = json.loads(data_part)
    return last_obj


def _default_raw_http_post(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: int,
) -> tuple[int, dict[str, str], str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return exc.code, resp_headers, exc.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Unreachable/slow MCP server: report it as an error the agent can see, not a crash.
        return 504, {}, json.dumps(
            {"error": {"code": 504, "message": f"MCP endpoint unreachable: {exc}"}}
        )


class StreamableHttpMCPTransport:
    """MCP Streamable HTTP transport handling initialize, Mcp-Session-Id, and SSE."""

    def __init__(self, http_post: RawHttpPostFn | None = None) -> None:
        self._http_post = http_post or _default_raw_http_post
        self._lock = threading.Lock()
        self._sessions: dict[str, str] = {}
        self._initialized: set[str] = set()

    def __call__(self, url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
        self._ensure_initialized(url, timeout)
        status, resp_headers, raw = self._post_once(url, payload, timeout)
        if status in {400, 404} and url in self._sessions:
            with self._lock:
                self._sessions.pop(url, None)
                self._initialized.discard(url)
            self._ensure_initialized(url, timeout)
            status, resp_headers, raw = self._post_once(url, payload, timeout)

        if status >= 400:
            parsed = parse_mcp_response_body(raw) if raw.strip().startswith(("{", "data:")) else {}
            if "error" in parsed:
                return status, parsed
            return status, {"error": {"code": status, "message": raw}}
        return status, parse_mcp_response_body(raw)

    def _ensure_initialized(self, url: str, timeout: int) -> None:
        with self._lock:
            already = url in self._initialized
        if already:
            return
        init_payload = {
            "jsonrpc": "2.0",
            "id": "init-ai-factory",
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "ai-factory-runtime", "version": "0.4.2"},
            },
        }
        status, resp_headers, _ = self._post_once(url, init_payload, timeout, use_session=False)
        if status >= 400:
            return
        sid = resp_headers.get("mcp-session-id", "").strip()
        with self._lock:
            self._initialized.add(url)
            if sid:
                self._sessions[url] = sid
        if sid:
            self._post_once(
                url,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                timeout,
                use_session=True,
            )

    def _post_once(
        self,
        url: str,
        payload: dict[str, Any],
        timeout: int,
        *,
        use_session: bool = True,
    ) -> tuple[int, dict[str, str], str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if use_session:
            with self._lock:
                sid = self._sessions.get(url, "")
            if sid:
                headers["Mcp-Session-Id"] = sid
        return self._http_post(url, payload, headers, timeout)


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
        "web": os.environ.get("MCP_WEB_URL", "").strip(),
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
        self._transport = transport or StreamableHttpMCPTransport()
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
                if not name or name in FORBIDDEN_MCP_TOOLS or name in HIDDEN_TOOLS:
                    continue
                role_tools = getattr(role, "tools", None) or {}
                allowed = set(role_tools[server_name]) if server_name in role_tools else ALLOWED_TOOLS.get(server_name)
                if allowed is not None and name not in allowed:
                    continue
                if name in tool_owners:
                    continue
                tool_owners[name] = server_name
                openai_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": name,
                            "description": _agent_description(
                                name, str(tool.get("description") or f"{server_name} tool {name}")),
                            "parameters": _agent_schema(name, tool.get("inputSchema")),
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

        try:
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
        except Exception as exc:  # noqa: BLE001 - any transport failure is a tool error
            raise MCPError(f"MCP tool '{tool_name}' on '{server_name}' failed: {exc}") from exc
        if status >= 400 or "error" in resp:
            raise MCPError(f"MCP tool '{tool_name}' on '{server_name}' failed: {resp}")
        return dict(resp.get("result") or {})

    def _fetch_tools(self, server_name: str, url: str) -> list[dict[str, Any]]:
        if server_name in self._tool_cache:
            return self._tool_cache[server_name]
        try:
            status, resp = self._transport(
                url,
                {"jsonrpc": "2.0", "id": f"list-{server_name}", "method": "tools/list", "params": {}},
                self._timeout,
            )
        except Exception:  # noqa: BLE001 - server down: offer no tools, retry next run
            return []
        if status >= 400 or "error" in resp:
            return []
        tools = list((resp.get("result") or {}).get("tools") or [])
        self._tool_cache[server_name] = tools
        return tools
