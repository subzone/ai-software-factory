"""HTTP router and server for Mattermost <-> A2A bridge."""

from __future__ import annotations

import hmac
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from .client import MattermostClient, ThreadStore, build_hitl_attachments

ROLE_ALIASES: dict[str, str] = {
    "ceo": "ceo",
    "cfo": "cfo",
    "cto": "cto",
    "research": "research-analyst",
    "analyst": "research-analyst",
    "research-analyst": "research-analyst",
    "product": "product-manager",
    "product-manager": "product-manager",
    "pm": "pm-orchestrator",
    "pm-orchestrator": "pm-orchestrator",
    "dev": "developer",
    "developer": "developer",
    "qa": "qa",
    "sec": "security",
    "security": "security",
    "devops": "devops",
    "sre": "sre",
}

A2ACallFn = Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]]


def _urllib_a2a_call(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {"error": body}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 504, {"error": str(exc)}


def parse_human_command(text: str) -> tuple[str, str] | None:
    """Parse '@role <prompt>', '!role <prompt>', or '/factory <role> <prompt>' into (canonical_role, prompt)."""
    cleaned = text.strip()
    if not cleaned:
        return None
    slash_match = re.match(r"^/factory\s+([a-zA-Z0-9_-]+)\s+(.+)$", cleaned, flags=re.DOTALL)
    if slash_match:
        alias, prompt = slash_match.group(1).lower(), slash_match.group(2).strip()
        role = ROLE_ALIASES.get(alias)
        return (role, prompt) if role else None
    mention_match = re.match(r"^[@!]([a-zA-Z0-9_-]+)[:,]?\s+(.+)$", cleaned, flags=re.DOTALL)
    if mention_match:
        alias, prompt = mention_match.group(1).lower(), mention_match.group(2).strip()
        role = ROLE_ALIASES.get(alias)
        return (role, prompt) if role else None
    return None


def parse_role_urls_env(raw: str) -> dict[str, str]:
    text = raw.strip()
    if not text:
        return {}
    if text.startswith("{"):
        return {str(k): str(v).rstrip("/") for k, v in json.loads(text).items()}
    mapping: dict[str, str] = {}
    for item in text.split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            mapping[k.strip()] = v.strip().rstrip("/")
    return mapping


class BridgeRouter:
    """Routes A2A task events to Mattermost threads and HITL callbacks back to agents."""

    def __init__(
        self,
        *,
        mattermost_client: MattermostClient,
        thread_store: ThreadStore,
        role_base_urls: dict[str, str],
        default_agent_base_url: str,
        callback_url: str,
        callback_token: str = "",
        webhook_token: str = "",
        alertmanager_token: str = "",
        a2a_caller: A2ACallFn | None = None,
        async_dispatch: bool = False,
    ) -> None:
        self.mm = mattermost_client
        self.threads = thread_store
        self.role_base_urls = {k: v.rstrip("/") for k, v in role_base_urls.items()}
        self.default_agent_base_url = default_agent_base_url.rstrip("/")
        self.callback_url = callback_url.rstrip("/")
        self.callback_token = callback_token
        self.webhook_token = webhook_token
        self.alertmanager_token = alertmanager_token
        self._a2a_call = a2a_caller or _urllib_a2a_call
        self.async_dispatch = async_dispatch

    def handle(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, Any]]:
        parsed_url = urlparse(path)
        clean_path = parsed_url.path.rstrip("/") or "/"
        if method == "GET" and clean_path == "/healthz":
            return HTTPStatus.OK, {"status": "ok"}

        if method != "POST":
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"}

        payload = self._decode_payload(body or b"")
        if payload is None:
            return HTTPStatus.BAD_REQUEST, {"error": "Invalid request payload"}

        if clean_path == "/events/task":
            return self._handle_task_event(payload)
        if clean_path == "/board":
            return self._handle_board(payload)
        if clean_path == "/callbacks/mattermost/action":
            return self._handle_action_callback(payload)
        if clean_path == "/callbacks/mattermost/webhook":
            return self._handle_human_webhook(payload)
        if clean_path == "/webhooks/alertmanager":
            query_params = urllib.parse.parse_qs(parsed_url.query)
            query_token = (query_params.get("token") or [""])[0]
            return self._handle_alertmanager_webhook(payload, query_token=query_token)
        return HTTPStatus.NOT_FOUND, {"error": "Not found"}

    def _agent_a2a_url(self, role: str) -> str:
        base = self.role_base_urls.get(role, self.default_agent_base_url).rstrip("/")
        return f"{base}/agents/{role}/a2a"

    def _dispatch_async(self, url: str, payload: dict[str, Any]) -> None:
        """Fire an A2A RPC call on a daemon thread so Mattermost receives an immediate HTTP 200."""
        def _worker() -> None:
            try:
                status, resp = self._a2a_call(url, payload)
                if status >= 400 or "error" in resp:
                    print(
                        f"Async A2A call to {url} returned status={status}: {resp}",
                        file=sys.stderr,
                    )
            except Exception as exc:  # noqa: BLE001
                print(f"Async A2A call to {url} failed: {exc}", file=sys.stderr)

        threading.Thread(target=_worker, daemon=True).start()

    # Outcomes go to the channel itself; starts and progress stay in the work item's thread.
    _CHANNEL_STATES = {"completed", "failed", "input-required"}
    _STATE_ICONS = {
        "completed": "\u2705",
        "failed": "\u274c",
        "input-required": "\u270b",
        "canceled": "\u23f9\ufe0f",
        "working": "\u25b6\ufe0f",
    }

    def _handle_board(self, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Create once (and pin), then edit in place: one live status post per board key."""
        channel = str(data.get("channel") or "factory-board")
        key = str(data.get("key") or channel)
        message = str(data.get("message") or "")[:16000]
        post_id = self.threads.get_board(key)
        if post_id and self.mm.patch_post(post_id, message) < 400:
            return HTTPStatus.OK, {"ok": True, "post_id": post_id, "updated": True}
        self.mm.ensure_channel(channel, purpose="Live status of the AI factory: agents, tickets, PRs")
        post = self.mm.post_message(channel_name=channel, message=message, role_display_name="Factory Board")
        new_id = str(post.get("id") or "")
        if new_id:
            self.mm.pin_post(new_id)
            self.threads.set_board(key, new_id)
        return HTTPStatus.OK, {"ok": True, "post_id": new_id, "updated": False}

    def _handle_task_event(self, event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        task_id = str(event.get("id") or "")
        context_id = str(event.get("contextId") or task_id)
        meta = event.get("metadata") or {}
        role = str(meta.get("role") or "pm-orchestrator")
        display_name = str(event.get("display_name") or role)
        hitl = meta.get("hitl") or {}
        channel = str(event.get("channel") or hitl.get("channel") or "engineering")
        root_id = self.threads.get_root_post(context_id)
        ticket = context_id[5:] if context_id.startswith("jira-") else context_id
        tag = f"`{ticket}` " if ticket else ""

        if event.get("event") == "progress":
            text = f"\u2022 {tag}**{display_name}** {event.get('progress') or ''}"
            post = self.mm.post_message(
                channel_name=channel, message=text, role_display_name=display_name
            )
            post_id = str(post.get("id") or f"post-{task_id}")
            stored_root = self.threads.set_root_post_if_absent(context_id, channel, post_id)
            return HTTPStatus.OK, {"ok": True, "post_id": post_id, "root_id": stored_root}

        status_obj = event.get("status") or {}
        state = str(status_obj.get("state") or "working")
        status_msg = str(status_obj.get("message") or "")
        action = str(event.get("action") or meta.get("action") or "")
        summary = str(event.get("summary") or "").strip()
        icon = self._STATE_ICONS.get(state, "")
        what = f" `{action}`" if action else ""
        header = f"{icon} {tag}**{display_name}**{what} \u2014 **{state}**".strip()
        footer = f"\n_task `{task_id}`_"

        attachments: list[dict[str, Any]] | None = None
        if state == "input-required" and hitl.get("required"):
            gate = str(hitl.get("gate") or "approval")
            attachments = build_hitl_attachments(
                task_id=task_id,
                context_id=context_id,
                role=role,
                gate=gate,
                summary=status_msg,
                callback_url=self.callback_url,
                callback_token=self.callback_token,
            )
            text = header + (f"\n> {summary[:300]}" if summary else "") + footer
        elif state in self._CHANNEL_STATES:
            body = status_msg[:3500] + ("\u2026" if len(status_msg) > 3500 else "")
            text = header + (f"\n> {summary[:200]}" if summary else "") + f"\n\n{body}" + footer
        elif state == "working" and status_msg.startswith("Executing"):
            # A start: say what the work is, in one line.
            text = f"{header}: {summary[:160] or status_msg}"
        else:
            text = f"{header}: {status_msg[:300]}"

        post = self.mm.post_message(
            channel_name=channel,
            message=text,
            role_display_name=display_name,
            attachments=attachments,
        )
        post_id = str(post.get("id") or f"post-{task_id}")
        stored_root = self.threads.set_root_post_if_absent(context_id, channel, post_id)
        return HTTPStatus.OK, {"ok": True, "post_id": post_id, "root_id": stored_root}

    def _handle_action_callback(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        ctx = payload.get("context") or {}
        token = str(ctx.get("token") or "")
        if self.callback_token and not hmac.compare_digest(token, self.callback_token):
            return HTTPStatus.FORBIDDEN, {"error": "Invalid callback token"}

        task_id = str(ctx.get("task_id") or "")
        role = str(ctx.get("role") or "")
        gate = str(ctx.get("gate") or "approval")
        decision = str(ctx.get("decision") or "approve")
        reviewer = str(payload.get("user_name") or payload.get("user_id") or "human")
        feedback = str(payload.get("feedback") or ctx.get("feedback") or "")

        if not task_id or not role:
            return HTTPStatus.BAD_REQUEST, {"error": "Missing task_id or role in action context"}

        rpc_payload = {
            "jsonrpc": "2.0",
            "id": f"mm-resume-{task_id}",
            "method": "tasks/resume",
            "params": {
                "id": task_id,
                "decision": decision,
                "reviewer": reviewer,
                "feedback": feedback,
            },
        }
        target_url = self._agent_a2a_url(role)
        if self.async_dispatch:
            self._dispatch_async(target_url, rpc_payload)
        else:
            status, resp = self._a2a_call(target_url, rpc_payload)
            if status >= 400 or "error" in resp:
                return HTTPStatus.BAD_GATEWAY, {"error": f"Agent resume failed: {resp}"}

        label_map = {
            "approve": f"Approved by @{reviewer}",
            "request_changes": f"Changes requested by @{reviewer}",
            "reject": f"Rejected by @{reviewer}",
        }
        color_map = {"approve": "#10B981", "request_changes": "#3B82F6", "reject": "#EF4444"}
        return HTTPStatus.OK, {
            "update": {
                "message": f"**[{role}]** Gate `{gate}` — {label_map.get(decision, decision)}",
                "props": {
                    "attachments": [
                        {
                            "color": color_map.get(decision, "#6B7280"),
                            "title": f"Decision Recorded: {gate}",
                            "text": f"{label_map.get(decision, decision)} (task `{task_id}`)",
                        }
                    ]
                },
            }
        }

    def _handle_human_webhook(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self.webhook_token:
            incoming = str(payload.get("token") or "")
            if not hmac.compare_digest(incoming, self.webhook_token):
                return HTTPStatus.FORBIDDEN, {"error": "Invalid webhook token"}

        cmd_prefix = str(payload.get("command") or "").strip()
        raw_text = str(payload.get("text") or "").strip()
        text = f"{cmd_prefix} {raw_text}".strip() if cmd_prefix else raw_text
        parsed = parse_human_command(text)
        if parsed is None:
            return HTTPStatus.OK, {
                "response_type": "ephemeral",
                "text": "Usage: `@<role> <instruction>` or `/factory <role> <instruction>`",
            }

        role, prompt = parsed
        context_id = str(payload.get("root_id") or payload.get("post_id") or "")
        action = str(payload.get("action") or "execute")
        params: dict[str, Any] = {"action": action, "prompt": prompt}
        if context_id:
            params["contextId"] = context_id

        rpc_payload = {
            "jsonrpc": "2.0",
            "id": f"mm-hook-{role}",
            "method": "message/send",
            "params": params,
        }
        target_url = self._agent_a2a_url(role)
        if self.async_dispatch:
            self._dispatch_async(target_url, rpc_payload)
            reply: dict[str, Any] = {
                "text": f"Dispatched to `{role}` — working in background; updates will appear in thread."
            }
            if cmd_prefix:
                reply["response_type"] = "in_channel"
            return HTTPStatus.OK, reply

        status, resp = self._a2a_call(target_url, rpc_payload)
        if status >= 400 or "error" in resp:
            return HTTPStatus.BAD_GATEWAY, {"error": f"Failed dispatching to {role}: {resp}"}
        result = resp.get("result") or {}
        state = (result.get("status") or {}).get("state", "submitted")
        reply = {
            "text": f"Dispatched to `{role}` (task `{result.get('id')}`, state=`{state}`)."
        }
        if cmd_prefix:
            reply["response_type"] = "in_channel"
        return HTTPStatus.OK, reply

    def _handle_alertmanager_webhook(
        self,
        payload: dict[str, Any],
        *,
        query_token: str = "",
    ) -> tuple[int, dict[str, Any]]:
        if self.alertmanager_token:
            incoming = str(query_token or payload.get("token") or "")
            if not hmac.compare_digest(incoming, self.alertmanager_token):
                return HTTPStatus.FORBIDDEN, {"error": "Invalid alertmanager webhook token"}

        alerts = payload.get("alerts") or []
        if not isinstance(alerts, list):
            return HTTPStatus.BAD_REQUEST, {"error": "Invalid alerts array"}

        group_key = str(payload.get("groupKey") or "default")
        force = bool(payload.get("force", False))
        dispatched: list[dict[str, Any]] = []
        deduplicated: list[str] = []
        resolved: list[str] = []

        for alert in alerts:
            if not isinstance(alert, dict):
                continue
            status_val = str(alert.get("status") or "firing").lower()
            labels = alert.get("labels") or {}
            annotations = alert.get("annotations") or {}
            fingerprint = str(alert.get("fingerprint") or group_key)
            context_id = f"incident-{fingerprint}"
            alertname = str(labels.get("alertname") or "UnknownAlert")
            severity = str(labels.get("severity") or "warning")
            namespace = str(labels.get("namespace") or "default")
            pod = str(labels.get("pod") or "")
            summary = str(annotations.get("summary") or annotations.get("description") or alertname)

            if status_val == "resolved":
                root_id = self.threads.get_root_post(context_id)
                self.threads.set_incident_active(context_id, False)
                post = self.mm.post_message(
                    channel_name="ops-sre",
                    message=f"**[Alertmanager]** RESOLVED `{alertname}` in `{namespace}` — {summary}",
                    root_id=root_id,
                    role_display_name="Alertmanager",
                )
                post_id = str(post.get("id") or f"resolved-{fingerprint}")
                self.threads.set_root_post_if_absent(context_id, "ops-sre", post_id)
                resolved.append(context_id)
                continue

            if not force and self.threads.is_incident_active(context_id):
                deduplicated.append(context_id)
                continue

            root_id = self.threads.get_root_post(context_id)
            target = f"{namespace}/{pod}" if pod else namespace
            post = self.mm.post_message(
                channel_name="ops-sre",
                message=f"**[Alertmanager]** FIRING `{alertname}` (`{severity}`) on `{target}` — {summary}",
                root_id=root_id,
                role_display_name="Alertmanager",
            )
            post_id = str(post.get("id") or f"alert-{fingerprint}")
            self.threads.set_root_post_if_absent(context_id, "ops-sre", post_id)
            self.threads.set_incident_active(context_id, True)

            alert_meta = {
                "type": "alertmanager_alert",
                "fingerprint": fingerprint,
                "alertname": alertname,
                "severity": severity,
                "namespace": namespace,
                "pod": pod,
                "summary": summary,
            }
            rpc_payload = {
                "jsonrpc": "2.0",
                "id": f"am-{fingerprint}",
                "method": "message/send",
                "params": {
                    "contextId": context_id,
                    "action": "triage_incident",
                    "prompt": (
                        f"Triage firing alert {alertname} (severity={severity}) "
                        f"on {target}: {summary}"
                    ),
                    "artifacts": [alert_meta],
                },
            }
            sre_url = self._agent_a2a_url("sre")
            if self.async_dispatch:
                self._dispatch_async(sre_url, rpc_payload)
                dispatched.append(
                    {
                        "context_id": context_id,
                        "task_id": None,
                        "state": "dispatched",
                    }
                )
            else:
                code, resp = self._a2a_call(sre_url, rpc_payload)
                if code >= 400 or "error" in resp:
                    return HTTPStatus.BAD_GATEWAY, {"error": f"Failed dispatching to sre: {resp}"}
                result = resp.get("result") or {}
                dispatched.append(
                    {
                        "context_id": context_id,
                        "task_id": result.get("id"),
                        "state": (result.get("status") or {}).get("state"),
                    }
                )

        return HTTPStatus.OK, {
            "ok": True,
            "dispatched": dispatched,
            "deduplicated": deduplicated,
            "resolved": resolved,
        }

    @staticmethod
    def _decode_payload(raw_body: bytes) -> dict[str, Any] | None:
        if not raw_body:
            return {}
        text = raw_body.decode("utf-8")
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            # Mattermost slash commands & outgoing webhooks can send application/x-www-form-urlencoded
            form = urllib.parse.parse_qs(text, keep_blank_values=True)
            if not form:
                return None
            return {k: v[0] if len(v) == 1 else v for k, v in form.items()}


def make_handler(router: BridgeRouter) -> type[BaseHTTPRequestHandler]:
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
    port = int(os.environ.get("PORT", "8090"))
    mm_url = os.environ.get("MATTERMOST_URL", "http://mattermost.my-it-crew.svc.cluster.local:8065")
    mm_token = os.environ.get("MATTERMOST_BOT_TOKEN", "")
    team_name = os.environ.get("MATTERMOST_TEAM_NAME", "ai-factory")
    channel_ids_raw = os.environ.get("MATTERMOST_CHANNEL_IDS", "").strip()
    channel_ids = json.loads(channel_ids_raw) if channel_ids_raw else {}
    db_path = os.environ.get("BRIDGE_DB_PATH", "/var/lib/ai-factory/threads.db")
    role_urls = parse_role_urls_env(os.environ.get("A2A_PEER_URLS", ""))
    default_agent = os.environ.get(
        "DEFAULT_AGENT_URL", "http://ai-factory-exec-product.ai-factory.svc.cluster.local:8080"
    )
    callback_url = os.environ.get(
        "BRIDGE_CALLBACK_URL", f"http://mattermost-bridge.ai-factory.svc.cluster.local:{port}"
    )
    callback_token = os.environ.get("MATTERMOST_CALLBACK_TOKEN", "")
    webhook_token = os.environ.get("MATTERMOST_WEBHOOK_TOKEN", "")
    alertmanager_token = os.environ.get("ALERTMANAGER_WEBHOOK_TOKEN", "")

    router = BridgeRouter(
        mattermost_client=MattermostClient(
            base_url=mm_url,
            bot_token=mm_token,
            team_name=team_name,
            channel_ids=channel_ids,
        ),
        thread_store=ThreadStore(db_path=db_path),
        role_base_urls=role_urls,
        default_agent_base_url=default_agent,
        callback_url=callback_url,
        callback_token=callback_token,
        webhook_token=webhook_token,
        alertmanager_token=alertmanager_token,
        async_dispatch=True,
    )
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(router))
    print(f"Mattermost bridge listening on :{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
