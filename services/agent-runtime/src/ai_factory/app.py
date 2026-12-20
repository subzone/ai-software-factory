"""HTTP/A2A server for the AI Software Factory runtime."""

from __future__ import annotations

import json
import os
import pathlib
import uuid
import urllib.request
import urllib.error
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .a2a_client import A2APeerClient
from .engine import AgentExecutor, make_http_bridge_notifier
from .llm import LiteLLMClient, RateGate
from .mcp_client import MCPToolRouter, default_mcp_endpoints_from_env
from .models import TaskState
from .registry import GATED_ACTIONS, RoleRegistry
from .store import TaskStore


def default_roles_path() -> pathlib.Path:
    env_path = os.environ.get("FACTORY_ROLES_FILE", "").strip()
    if env_path:
        return pathlib.Path(env_path)
    return pathlib.Path(__file__).resolve().parents[2] / "roles.yaml"


def load_registry_from_env() -> RoleRegistry:
    roles_env = os.environ.get("FACTORY_ROLES", "").strip()
    active_roles = [r.strip() for r in roles_env.split(",") if r.strip()] if roles_env else None
    return RoleRegistry.from_yaml(default_roles_path(), active_roles=active_roles)


def _last_step(artifacts: list[Any]) -> str:
    for art in reversed(artifacts or []):
        if isinstance(art, dict) and art.get("type") in ("tool_result", "tool_error", "a2a_handoff"):
            if art["type"] == "a2a_handoff":
                return f"handoff to {art.get('to')}"
            return f"{art.get('tool')}{' (error)' if art['type'] == 'tool_error' else ''}"
    return ""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def build_executor_from_env(registry: RoleRegistry, base_url: str) -> AgentExecutor:
    db_path = os.environ.get("FACTORY_DB_PATH", "/tmp/ai-factory-tasks.db").strip() or ":memory:"
    litellm_url = os.environ.get("LITELLM_BASE_URL", "http://litellm.ollama.svc.cluster.local:4000")
    litellm_key = os.environ.get("LITELLM_API_KEY", "")
    bridge_url = os.environ.get("MATTERMOST_BRIDGE_URL", "").strip()
    max_context_tasks = int(os.environ.get("FACTORY_MAX_CONTEXT_TASKS", "20"))

    store = TaskStore(db_path=db_path)
    llm_client = LiteLLMClient(
        base_url=litellm_url,
        api_key=litellm_key,
        timeout=_env_int("LLM_TIMEOUT_SECONDS", 120),
        max_retries=_env_int("LLM_MAX_RETRIES", 4),
        backoff_seconds=_env_float("LLM_BACKOFF_SECONDS", 2.0),
        max_backoff_seconds=_env_float("LLM_MAX_BACKOFF_SECONDS", 60.0),
        max_tokens=_env_int("LLM_MAX_TOKENS", 8192),
        rate_gate=RateGate(rpm=_env_int("LLM_RPM", 0), concurrency=_env_int("LLM_MAX_CONCURRENCY", 0)),
    )
    mcp_router = MCPToolRouter(endpoints=default_mcp_endpoints_from_env())
    a2a_client = A2APeerClient(default_base_url=base_url, async_handoff=True)
    notifier = make_http_bridge_notifier(bridge_url) if bridge_url else None
    return AgentExecutor(
        registry=registry,
        store=store,
        llm_client=llm_client,
        mcp_router=mcp_router,
        a2a_client=a2a_client,
        bridge_notifier=notifier,
        max_context_tasks=max_context_tasks,
        workers=_env_int("FACTORY_WORKERS", 2),
        max_task_attempts=_env_int("FACTORY_TASK_MAX_ATTEMPTS", 10),
        retry_base_seconds=_env_float("FACTORY_RETRY_BASE_SECONDS", 30.0),
        retry_max_seconds=_env_float("FACTORY_RETRY_MAX_SECONDS", 900.0),
        max_tool_result_chars=_env_int("FACTORY_MAX_TOOL_RESULT_CHARS", 8000),
    )


class FactoryRouter:
    """Pure-Python request dispatcher shared by HTTP server and offline unit tests."""

    def __init__(
        self,
        registry: RoleRegistry,
        base_url: str,
        executor: AgentExecutor | None = None,
        pipeline: Any = None,
    ) -> None:
        self.registry = registry
        self.base_url = base_url.rstrip("/")
        self.executor = executor
        self.pipeline = pipeline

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
                "live_executor": self.executor is not None,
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
        if parts == ["pipeline"] and method == "GET":
            if self.pipeline is None:
                return HTTPStatus.NOT_FOUND, {"error": "Pipeline not enabled on this runtime"}
            return HTTPStatus.OK, {"work_items": self.pipeline.snapshot()}
        if len(parts) == 3 and parts[0] == "pipeline" and parts[2] == "unblock":
            if method != "POST":
                return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"}
            if self.pipeline is None:
                return HTTPStatus.NOT_FOUND, {"error": "Pipeline not enabled on this runtime"}
            try:
                args = json.loads(body or b"{}") if body else {}
            except json.JSONDecodeError:
                return HTTPStatus.BAD_REQUEST, {"error": "Body must be JSON"}
            try:
                return HTTPStatus.OK, self.pipeline.unblock(parts[1].upper(), str(args.get("stage") or ""))
            except Exception as exc:  # noqa: BLE001 - PipelineError and dispatch failures go back to the caller
                return HTTPStatus.CONFLICT, {"error": str(exc)}
        if parts == ["usage"] and method == "GET":
            if self.executor is None:
                return HTTPStatus.NOT_FOUND, {"error": "Task store not enabled"}
            since = (parse_qs(urlparse(path).query).get("since") or [""])[0]
            return HTTPStatus.OK, {"usage": self.executor.store.usage_summary(since)}
        if parts == ["tasks"]:
            if method != "GET":
                return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"}
            if self.executor is None:
                return HTTPStatus.NOT_FOUND, {"error": "Task store not enabled"}
            query = parse_qs(urlparse(path).query)
            state = (query.get("state") or [""])[0] or None
            role = (query.get("role") or [""])[0] or None
            context_id = (query.get("contextId") or [""])[0] or None
            try:
                limit = max(1, min(200, int((query.get("limit") or ["50"])[0])))
            except ValueError:
                limit = 50
            records = self.executor.store.list_tasks(
                role=role, context_id=context_id, state=state, limit=limit
            )
            return HTTPStatus.OK, {
                "tasks": [
                    {
                        "id": r.task_id,
                        "contextId": r.context_id,
                        "role": r.role,
                        "action": r.action,
                        "state": r.state.value,
                        "message": r.message[:300],
                        "summary": r.prompt[:200],
                        "max_turns": getattr(self.registry.get(r.role), "max_turns", None),
                        "last_step": _last_step(r.artifacts),
                        "turns_used": r.turns_used,
                        "attempts": r.attempts,
                        "next_attempt_at": r.next_attempt_at,
                        "hitl_gate": r.hitl_gate,
                        "updated_at": r.updated_at,
                    }
                    for r in records
                ]
            }

        if len(parts) == 2 and parts[0] == "tasks":
            if method != "GET":
                return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"}
            if self.executor is None:
                return HTTPStatus.NOT_FOUND, {"error": "Task store not enabled"}
            record = self.executor.store.get_task(parts[1])
            if record is None:
                return HTTPStatus.NOT_FOUND, {"error": f"Task '{parts[1]}' not found"}
            role_cfg = self.registry.get(record.role)
            if role_cfg is None:
                return HTTPStatus.NOT_FOUND, {"error": f"Role '{record.role}' not found"}
            return HTTPStatus.OK, record.to_a2a_result(
                role_cfg.model_tier, role_cfg.mattermost_channel
            )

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
        role_cfg = self.registry.get(role_id)
        assert role_cfg is not None

        if self.executor is not None:
            return self._handle_live_rpc(role_id, rpc_id, method, params)

        if method not in {"message/send", "tasks/send"}:
            return HTTPStatus.BAD_REQUEST, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32601, "message": f"Unsupported method: {method}"},
            }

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

    def _handle_live_rpc(
        self,
        role_id: str,
        rpc_id: Any,
        method: str,
        params: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        assert self.executor is not None
        role_cfg = self.registry.get(role_id)
        assert role_cfg is not None

        if method in {"message/send", "tasks/send"}:
            record = self.executor.submit_task(role_id, params)
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": record.to_a2a_result(role_cfg.model_tier, role_cfg.mattermost_channel),
            }

        if method == "tasks/get":
            task_id = str(params.get("id") or "")
            record = self.executor.store.get_task(task_id)
            if record is None:
                return HTTPStatus.NOT_FOUND, {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32004, "message": f"Task '{task_id}' not found"},
                }
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": record.to_a2a_result(role_cfg.model_tier, role_cfg.mattermost_channel),
            }

        if method == "tasks/cancel":
            task_id = str(params.get("id") or "")
            try:
                record = self.executor.cancel_task(
                    task_id, reason=str(params.get("reason") or "Canceled via A2A")
                )
            except KeyError as exc:
                return HTTPStatus.NOT_FOUND, {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32004, "message": str(exc)},
                }
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": record.to_a2a_result(role_cfg.model_tier, role_cfg.mattermost_channel),
            }

        if method == "tasks/retry":
            task_id = str(params.get("id") or "")
            try:
                record = self.executor.retry_failed_task(task_id, reason=str(params.get("reason") or
                                                                         "Retrying after a model-provider outage"))
            except KeyError as exc:
                return HTTPStatus.NOT_FOUND, {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32004, "message": str(exc)}}
            except ValueError as exc:
                return HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32602, "message": str(exc)}}
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": record.to_a2a_result(role_cfg.model_tier, role_cfg.mattermost_channel),
            }

        if method == "tasks/resume":
            task_id = str(params.get("id") or "")
            decision = str(params.get("decision") or "")
            reviewer = str(params.get("reviewer") or "human")
            feedback = str(params.get("feedback") or "")
            try:
                record = self.executor.resume_task(
                    task_id,
                    decision=decision,
                    reviewer=reviewer,
                    feedback=feedback,
                )
            except KeyError as exc:
                return HTTPStatus.NOT_FOUND, {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32004, "message": str(exc)},
                }
            except ValueError as exc:
                return HTTPStatus.BAD_REQUEST, {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32602, "message": str(exc)},
                }
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": record.to_a2a_result(role_cfg.model_tier, role_cfg.mattermost_channel),
            }

        return HTTPStatus.BAD_REQUEST, {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": -32601, "message": f"Unsupported method: {method}"},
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


def build_pipeline_from_env(executor: AgentExecutor, base_url: str) -> Any:
    """The Jira-to-merge pipeline runs on one runtime only (FACTORY_PIPELINE_ENABLED)."""
    if os.environ.get("FACTORY_PIPELINE_ENABLED", "").strip().lower() not in {"1", "true", "yes"}:
        return None
    from .a2a_client import parse_peer_urls_env
    from .workflow import PipelineStore, TicketPipeline

    def _csv(name: str) -> frozenset[str]:
        return frozenset(x.strip() for x in os.environ.get(name, "").split(",") if x.strip())

    db_dir = os.path.dirname(os.environ.get("FACTORY_DB_PATH", "") or "")
    role_names: dict[str, str] = {}
    try:
        all_roles = RoleRegistry.from_yaml(default_roles_path())
        role_names = {r: all_roles.get(r).display_name.replace(" Agent", "") for r in all_roles.role_ids}  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 - names are cosmetic
        pass
    bridge = os.environ.get("MATTERMOST_BRIDGE_URL", "").rstrip("/")

    def post_board(channel: str, message: str) -> None:
        if not bridge:
            return
        req = urllib.request.Request(
            f"{bridge}/board",
            data=json.dumps({"channel": channel, "key": "factory-board", "message": message}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10):
                return
        except (urllib.error.URLError, TimeoutError, OSError):
            return

    return TicketPipeline(
        store=PipelineStore(os.path.join(db_dir, "pipeline.db") if db_dir else ":memory:"),
        mcp_endpoints=dict(executor.mcp_router.endpoints),
        mcp_transport=executor.mcp_router._transport,
        a2a_transport=executor.a2a_client._transport,
        peer_urls=parse_peer_urls_env(os.environ.get("A2A_PEER_URLS", "")),
        default_base_url=base_url,
        notifier=executor.bridge_notifier,
        project=os.environ.get("FACTORY_PIPELINE_PROJECT", "KAN"),
        default_repo=os.environ.get("FACTORY_PIPELINE_DEFAULT_REPO", ""),
        base_branch=os.environ.get("FACTORY_PIPELINE_BASE_BRANCH", "main"),
        wip_limit=_env_int("FACTORY_PIPELINE_WIP_LIMIT", 2),
        max_rounds=_env_int("FACTORY_PIPELINE_MAX_FIX_ROUNDS", 2),
        auto_merge=os.environ.get("FACTORY_AUTO_MERGE", "").strip().lower() in {"1", "true", "yes"},
        auto_merge_repos=_csv("FACTORY_AUTO_MERGE_REPOS"),
        channel=os.environ.get("FACTORY_PIPELINE_CHANNEL", "engineering"),
        exclude_keys=_csv("FACTORY_PIPELINE_EXCLUDE"),
        dev_slots=_env_int("FACTORY_PIPELINE_DEV_SLOTS", 3),
        min_ready=_env_int("FACTORY_PIPELINE_MIN_READY", 2),
        groom_interval_seconds=_env_float("FACTORY_PIPELINE_GROOM_INTERVAL_SECONDS", 1800.0),
        board_fn=post_board,
        board_channel=os.environ.get("FACTORY_BOARD_CHANNEL", "factory-board"),
        role_names=role_names,
        planning=os.environ.get("FACTORY_PLANNING_ENABLED", "true").strip().lower() in {"1", "true", "yes"},
        human_planning_approval=os.environ.get("FACTORY_PLANNING_HUMAN_APPROVAL", "true").strip().lower()
        in {"1", "true", "yes"},
        planning_channel=os.environ.get("FACTORY_PLANNING_CHANNEL", "product-and-adr"),
        confluence_space=os.environ.get("FACTORY_CONFLUENCE_SPACE", "FACTORY"),
        confluence_url=os.environ.get("FACTORY_CONFLUENCE_URL", ""),
        research=os.environ.get("FACTORY_RESEARCH_ENABLED", "true").strip().lower() in {"1", "true", "yes"},
        require_ci=os.environ.get("FACTORY_REQUIRE_CI", "true").strip().lower() in {"1", "true", "yes"},
        ci_wait_seconds=_env_int("FACTORY_CI_WAIT_SECONDS", 900),
    )


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    base_url = os.environ.get("FACTORY_BASE_URL", f"http://127.0.0.1:{port}")
    registry = load_registry_from_env()
    executor = build_executor_from_env(registry, base_url)
    executor.start_background(poll_seconds=_env_float("FACTORY_RETRY_POLL_SECONDS", 5.0))
    pipeline = build_pipeline_from_env(executor, base_url)
    if pipeline is not None:
        pipeline.start(interval_seconds=_env_float("FACTORY_PIPELINE_INTERVAL_SECONDS", 60.0))
        print(f"Ticket pipeline enabled for {pipeline.project} (WIP {pipeline.wip_limit}, auto-merge {sorted(pipeline.auto_merge_repos)})")
    router = FactoryRouter(registry=registry, base_url=base_url, executor=executor, pipeline=pipeline)
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(router))
    print(f"AI Factory A2A runtime listening on :{port} with roles={registry.role_ids}")
    server.serve_forever()


if __name__ == "__main__":
    main()
