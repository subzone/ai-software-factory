"""Lightweight zero-dependency HTTP/A2A server for Phase 1 runtime."""

from __future__ import annotations

import json
import os
import pathlib
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .models import TaskState
from .registry import GATED_ACTIONS, RoleRegistry


def default_roles_path() -> pathlib.Path:
    env_path = os.environ.get("FACTORY_ROLES_FILE", "").strip()
    if env_path:
        return pathlib.Path(env_path)
    return pathlib.Path(__file__).resolve().parents[2] / "roles.yaml"


def load_registry_from_env() -> RoleRegistry:
    roles_env = os.environ.get("FACTORY_ROLES", "").strip()
    active_roles = [r.strip() for r in roles_env.split(",") if r.strip()] if roles_env else None
    return RoleRegistry.from_yaml(default_roles_path(), active_roles=active_roles)


class FactoryRouter:
    """Pure-Python request dispatcher shared by HTTP server and offline unit tests."""

    def __init__(self, registry: RoleRegistry, base_url: str) -> None:
        self.registry = registry
        self.base_url = base_url.rstrip("/")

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
                "active_roles": self.registry.role_ids,
            }

        if method == "GET" and clean_path == "/agents":
            return HTTPStatus.OK, {
                "agents": [
                    {
                        "role": role_id,
                        "card_url": f"{self.base_url}/agents/{role_id}/.well-known/agent-card.json",
                        "a2a_url": f"{self.base_url}/agents/{role_id}/a2a",
                    }
                    for role_id in self.registry.role_ids
                ]
            }

        parts = [p for p in clean_path.split("/") if p]
        if len(parts) == 4 and parts[0] == "agents" and parts[2] == ".well-known" and parts[3] == "agent-card.json":
            role_id = parts[1]
            if self.registry.get(role_id) is None:
                return HTTPStatus.NOT_FOUND, {"error": f"Unknown role: {role_id}"}
            if method != "GET":
                return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"}
            return HTTPStatus.OK, self.registry.build_agent_card(role_id, self.base_url).to_dict()

        if len(parts) == 3 and parts[0] == "agents" and parts[2] == "a2a":
            role_id = parts[1]
            role_cfg = self.registry.get(role_id)
            if role_cfg is None:
                return HTTPStatus.NOT_FOUND, {"error": f"Unknown role: {role_id}"}
            if method != "POST":
                return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"}
            return self._handle_a2a_rpc(role_id, body or b"{}")

        return HTTPStatus.NOT_FOUND, {"error": "Not found"}

    def _handle_a2a_rpc(self, role_id: str, raw_body: bytes) -> tuple[int, dict[str, Any]]:
        try:
            rpc = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError:
            return HTTPStatus.BAD_REQUEST, {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Invalid JSON payload"},
            }

        rpc_id = rpc.get("id")
        method = rpc.get("method", "message/send")
        params = rpc.get("params") or {}
        if method not in {"message/send", "tasks/send"}:
            return HTTPStatus.BAD_REQUEST, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32601, "message": f"Unsupported method: {method}"},
            }

        role_cfg = self.registry.get(role_id)
        assert role_cfg is not None
        task_id = str(params.get("id") or uuid.uuid4())
        context_id = str(params.get("contextId") or uuid.uuid4())
        action = str(params.get("action") or "").strip().lower()

        gate = GATED_ACTIONS.get(action)
        if gate is not None or action in role_cfg.hitl_gates:
            gate_name = gate.value if gate is not None else action
            state = TaskState.INPUT_REQUIRED
            message = (
                f"Human-in-the-Loop approval required for gate '{gate_name}' "
                f"in #{role_cfg.mattermost_channel}."
            )
            hitl = {"required": True, "gate": gate_name, "channel": role_cfg.mattermost_channel}
        else:
            state = TaskState.SUBMITTED
            message = f"Task accepted by {role_cfg.display_name} (tier={role_cfg.model_tier})."
            hitl = {"required": False}

        return HTTPStatus.OK, {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "id": task_id,
                "contextId": context_id,
                "status": {
                    "state": state.value,
                    "message": message,
                },
                "metadata": {
                    "role": role_cfg.role,
                    "model_tier": role_cfg.model_tier,
                    "hitl": hitl,
                },
            },
        }


def make_handler(router: FactoryRouter) -> type[BaseHTTPRequestHandler]:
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
    port = int(os.environ.get("PORT", "8080"))
    base_url = os.environ.get("FACTORY_BASE_URL", f"http://127.0.0.1:{port}")
    registry = load_registry_from_env()
    router = FactoryRouter(registry=registry, base_url=base_url)
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(router))
    print(f"AI Factory A2A runtime listening on :{port} with roles={registry.role_ids}")
    server.serve_forever()


if __name__ == "__main__":
    main()
