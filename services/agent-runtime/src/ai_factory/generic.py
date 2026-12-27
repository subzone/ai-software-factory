"""Generic mode: serve one agent, described by a definition file, as an OpenAI-compatible chat API.

Run with `python3 -m ai_factory.generic`. The definition is the agent.yaml of the Sovereign Agentic
Platform rendered as JSON. Conversations are not stored: the chat client sends the history.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterator

from .mcp_client import MCPToolRouter, default_mcp_endpoints_from_env
from .models import RoleConfig

MAX_BODY_BYTES = 2_000_000
MAX_TOOL_RESULT_CHARS = 8000

# (payload) -> the `delta` objects of a streamed chat completion
StreamFn = Callable[[dict[str, Any]], Iterator[dict[str, Any]]]

# (tool name, arguments) -> result
CallFn = Callable[[str, dict[str, Any]], Any]
# The one tool that the runtime provides itself, for agents with an email trigger
EMAIL_REPLY = "email_reply"


class ModelError(RuntimeError):
    """The model gateway refused the request or could not be reached."""


def http_stream(base_url: str, api_key: str = "", timeout: int = 300) -> StreamFn:
    url = f"{base_url.rstrip('/')}/v1/chat/completions"
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def stream(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
        request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                for raw in response:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    event = json.loads(data)
                    if event.get("error"):
                        raise ModelError(str(event["error"])[:600])
                    for choice in event.get("choices") or []:
                        yield choice.get("delta") or {}
        except urllib.error.HTTPError as exc:
            raise ModelError(f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:600]}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise ModelError(str(exc)) from exc

    return stream


class GenericAgent:
    def __init__(self, definition: dict[str, Any], stream: StreamFn, router: MCPToolRouter, model: str = "") -> None:
        self.name = str(definition["name"])
        self.instructions = str(definition["instructions"])
        self.model = model or str(definition["model"])
        self.max_turns = int(definition["limits"]["maxTurns"])
        self._stream = stream
        self._router = router
        # A chat has no place to approve a tool call, so tools that need approval are not offered there.
        # An email agent offers them and asks for approval in its mailbox: see email_agent.py.
        tools = [t for t in definition.get("tools") or [] if t["name"] != EMAIL_REPLY]
        self.open_tools = tuple(t["name"] for t in tools if not t.get("requireApproval"))
        self.approval_tools = tuple(t["name"] for t in tools if t.get("requireApproval"))

    def tools(self, names: tuple[str, ...]) -> tuple[list[dict[str, Any]], CallFn]:
        """The model's description of the named tools, and the function that calls them."""
        servers = tuple(self._router.endpoints) if names else ()
        role = RoleConfig(
            role=self.name, display_name=self.name, department="", model_tier=self.model, mattermost_channel="",
            max_turns=self.max_turns, allowed_mcps=servers, tools={server: names for server in servers},
        )
        specs, owners = self._router.list_tools_for_role(role)
        return specs, lambda name, arguments: self._router.call_tool(role, name, arguments, owners)

    def reply(self, history: list[dict[str, Any]]) -> Iterator[str]:
        """Yield the answer as text pieces, calling tools in between when the model asks for them."""
        # The definition in Git decides the behaviour: system messages from the client are dropped.
        messages: list[dict[str, Any]] = [{"role": "system", "content": self.instructions}]
        messages += [
            {"role": m["role"], "content": m.get("content") or ""}
            for m in history if m.get("role") in ("user", "assistant")
        ]
        yield from self.converse(messages, *self.tools(self.open_tools))

    def converse(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], call_tool: CallFn) -> Iterator[str]:
        """Run the model until it answers without asking for a tool. Extends `messages`."""
        for turn in range(1, self.max_turns + 1):
            payload: dict[str, Any] = {"model": self.model, "messages": messages, "stream": True}
            if tools and turn < self.max_turns:  # the last turn must be an answer
                payload["tools"] = tools
            text, calls = "", {}
            for delta in self._stream(payload):
                if delta.get("content"):
                    text += delta["content"]
                    yield delta["content"]
                for part in delta.get("tool_calls") or []:
                    call = calls.setdefault(part.get("index", 0), {"id": "", "name": "", "arguments": ""})
                    function = part.get("function") or {}
                    call["id"] = part.get("id") or call["id"]
                    call["name"] = function.get("name") or call["name"]
                    call["arguments"] += function.get("arguments") or ""
            if not calls or "tools" not in payload:
                return
            for call in calls.values():
                call["id"] = call["id"] or f"call_{uuid.uuid4().hex[:12]}"
            messages.append({"role": "assistant", "content": text, "tool_calls": [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                for c in calls.values()
            ]})
            for call in calls.values():
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": self._result(call, call_tool)})

    @staticmethod
    def _result(call: dict[str, str], call_tool: CallFn) -> str:
        try:
            result = call_tool(call["name"], json.loads(call["arguments"] or "{}"))
        except Exception as exc:  # noqa: BLE001 - the model sees the failure and can answer without the tool
            return f"Tool error: {exc}"[:MAX_TOOL_RESULT_CHARS]
        return json.dumps(result, ensure_ascii=False)[:MAX_TOOL_RESULT_CHARS]


def make_handler(agent: GenericAgent) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/healthz":
                self._json(200, {"status": "ok", "agent": agent.name})
            elif self.path == "/v1/models":
                self._json(200, {"object": "list", "data": [{"id": agent.name, "object": "model", "owned_by": "platform"}]})
            else:
                self._error(404, "Not found")

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/v1/chat/completions":
                return self._error(404, "Not found")
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY_BYTES:
                    return self._error(413, "The conversation is too long")
                if length < 0:  # read() would wait for the end of the connection
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                history = body["messages"]
                if not isinstance(history, list) or not all(isinstance(m, dict) for m in history):
                    raise TypeError
            except (ValueError, KeyError, TypeError):
                return self._error(400, "Expected a JSON object with a list of messages")

            started = time.monotonic()
            pieces = agent.reply(history)
            try:
                # Read the first piece before answering, so an unavailable model is a proper HTTP error.
                first = next(pieces, "")
                if body.get("stream"):
                    self._stream(first, pieces)
                else:
                    self._json(200, self._completion("chat.completion", message={
                        "role": "assistant", "content": first + "".join(pieces)}))
            except ModelError as exc:
                print(f"model error: {exc}", flush=True)
                self._error(502, "The model is not available right now")
            except (BrokenPipeError, ConnectionResetError):
                pieces.close()
            print(f"chat finished in {time.monotonic() - started:.1f}s", flush=True)

        def _stream(self, first: str, pieces: Iterator[str]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self._event(self._completion("chat.completion.chunk", delta={"role": "assistant", "content": first}))
            try:
                for piece in pieces:
                    self._event(self._completion("chat.completion.chunk", delta={"content": piece}))
            except ModelError as exc:  # the headers are sent: say it in the answer
                print(f"model error: {exc}", flush=True)
                self._event(self._completion("chat.completion.chunk", delta={
                    "content": "\n\n[The model stopped answering. Please try again.]"}))
            self._event(self._completion("chat.completion.chunk", "stop", delta={}))
            self.wfile.write(b"data: [DONE]\n\n")

        def _event(self, payload: dict[str, Any]) -> None:
            self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
            self.wfile.flush()

        def _completion(self, kind: str, finish: str | None = None, **content: Any) -> dict[str, Any]:
            if kind == "chat.completion":
                finish = "stop"
            if not hasattr(self, "completion_id"):
                self.completion_id = f"chatcmpl-{uuid.uuid4().hex}"
            return {"id": self.completion_id, "object": kind, "created": int(time.time()), "model": agent.name,
                    "choices": [{"index": 0, "finish_reason": finish, **content}]}

        def _error(self, status: int, message: str) -> None:
            self._json(status, {"error": {"message": message, "type": "agent_error"}})

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return Handler


def main() -> None:
    with open(os.environ.get("AGENT_FILE", "/etc/agent/agent.json"), encoding="utf-8") as file:
        definition = json.load(file)
    agent = GenericAgent(
        definition,
        stream=http_stream(os.environ["MODEL_BASE_URL"], os.environ.get("MODEL_API_KEY", "")),
        router=MCPToolRouter(endpoints=default_mcp_endpoints_from_env()),
        model=os.environ.get("MODEL_NAME", ""),
    )
    port = int(os.environ.get("PORT", "8080"))
    if agent.approval_tools:
        print(f"tools that need approval, not offered in the chat: {', '.join(agent.approval_tools)}", flush=True)
    for trigger in definition.get("triggers") or []:
        if trigger["type"] == "email":
            from .email_agent import start_email_agent

            start_email_agent(agent, definition, trigger)
    print(f"agent {agent.name} listening on :{port}, model {agent.model}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), make_handler(agent)).serve_forever()


if __name__ == "__main__":
    main()
