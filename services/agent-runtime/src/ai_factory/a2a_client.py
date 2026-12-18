"""A2A peer delegation client with explicit peer allowlist checks."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable

from .models import RoleConfig


class A2ADelegationError(RuntimeError):
    """Raised when an agent cannot delegate to the requested peer."""


A2ATransportFn = Callable[[str, dict[str, Any], int], tuple[int, dict[str, Any]]]


def _urllib_a2a_post(url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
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
        return exc.code, {"error": body}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 504, {"error": str(exc)}


def parse_peer_urls_env(raw: str) -> dict[str, str]:
    text = raw.strip()
    if not text:
        return {}
    if text.startswith("{"):
        parsed = json.loads(text)
        return {str(k): str(v).rstrip("/") for k, v in parsed.items()}
    result: dict[str, str] = {}
    for entry in text.split(","):
        if "=" in entry:
            role, url = entry.split("=", 1)
            result[role.strip()] = url.strip().rstrip("/")
    return result


class A2APeerClient:
    """Sends A2A JSON-RPC message/send tasks between allowed peer agents."""

    def __init__(
        self,
        default_base_url: str,
        peer_base_urls: dict[str, str] | None = None,
        transport: A2ATransportFn | None = None,
        timeout: int = 240,
        async_handoff: bool = False,
    ) -> None:
        self.default_base_url = default_base_url.rstrip("/")
        env_peers = parse_peer_urls_env(os.environ.get("A2A_PEER_URLS", ""))
        self.peer_base_urls = {**env_peers, **(peer_base_urls or {})}
        self._transport = transport or _urllib_a2a_post
        self._timeout = timeout
        self.async_handoff = async_handoff

    def resolve_a2a_url(self, target_role: str) -> str:
        base = self.peer_base_urls.get(target_role, self.default_base_url).rstrip("/")
        return f"{base}/agents/{target_role}/a2a"

    def delegate(
        self,
        *,
        sender: RoleConfig,
        target_role: str,
        context_id: str,
        action: str,
        summary: str,
        artifacts: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if target_role not in sender.a2a_peers:
            raise A2ADelegationError(
                f"Role '{sender.role}' is not allowed to delegate to '{target_role}'. "
                f"Allowed peers: {list(sender.a2a_peers)}"
            )
        url = self.resolve_a2a_url(target_role)
        params: dict[str, Any] = {
            "contextId": context_id,
            "action": action,
            "prompt": summary,
            "fromRole": sender.role,
            "artifacts": list(artifacts or []),
        }
        if self.async_handoff:
            params["async"] = True
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": f"a2a-{sender.role}-to-{target_role}",
            "method": "message/send",
            "params": params,
        }
        status, body = self._transport(url, rpc_payload, self._timeout)
        if status >= 400 or "error" in body:
            raise A2ADelegationError(f"A2A delegation to '{target_role}' failed: {body}")
        return dict(body.get("result") or {})
