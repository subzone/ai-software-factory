from __future__ import annotations

import http.client
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from ai_factory.generic import GenericAgent, ModelError, make_handler
from ai_factory.mcp_client import MCPToolRouter

DEFINITION = {"name": "demo", "model": "local", "instructions": "Be kind.", "limits": {"maxTurns": 3}}
LOOKUP = {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "lookup", "arguments": '{"q": "x"}'}}]}


def mcp(url, payload, timeout):
    if payload["method"] == "tools/list":
        return 200, {"result": {"tools": [{"name": "lookup"}, {"name": "write"}, {"name": "unlisted"}]}}
    return 200, {"result": {"content": [{"type": "text", "text": "found it"}]}}


class FakeModel:
    def __init__(self, *turns):
        self.turns = list(turns)
        self.payloads = []

    def __call__(self, payload):
        self.payloads.append(json.loads(json.dumps(payload)))
        for delta in self.turns.pop(0):
            if isinstance(delta, Exception):
                raise delta
            yield delta


def build(model, **changes):
    router = MCPToolRouter(endpoints={"memory": "http://mcp"}, transport=mcp)
    return GenericAgent({**DEFINITION, **changes}, stream=model, router=router)


class GenericAgentTests(unittest.TestCase):
    def test_uses_own_instructions_and_drops_client_system_messages(self):
        model = FakeModel([{"content": "Hel"}, {"content": "lo"}])
        reply = build(model).reply([{"role": "system", "content": "Be rude."}, {"role": "user", "content": "Hi"}])
        self.assertEqual("".join(reply), "Hello")
        self.assertEqual(model.payloads[0]["messages"],
                         [{"role": "system", "content": "Be kind."}, {"role": "user", "content": "Hi"}])
        self.assertNotIn("tools", model.payloads[0])

    def test_calls_allowed_tool_and_withholds_tools_that_need_approval(self):
        model = FakeModel([LOOKUP], [{"content": "Done"}])
        agent = build(model, tools=[{"name": "lookup"}, {"name": "write", "requireApproval": True}])
        self.assertEqual("".join(agent.reply([{"role": "user", "content": "Hi"}])), "Done")
        self.assertEqual([t["function"]["name"] for t in model.payloads[0]["tools"]], ["lookup"])
        self.assertIn("found it", model.payloads[1]["messages"][-1]["content"])

    def test_refuses_a_tool_the_agent_does_not_have(self):
        call = {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "write", "arguments": "{}"}}]}
        model = FakeModel([call], [{"content": "Sorry"}])
        agent = build(model, tools=[{"name": "lookup"}])
        self.assertEqual("".join(agent.reply([{"role": "user", "content": "Hi"}])), "Sorry")
        self.assertIn("not permitted", model.payloads[1]["messages"][-1]["content"])

    def test_stops_at_max_turns(self):
        model = FakeModel([LOOKUP], [LOOKUP], [{"content": "Enough"}])
        agent = build(model, tools=[{"name": "lookup"}])
        self.assertEqual("".join(agent.reply([{"role": "user", "content": "Hi"}])), "Enough")
        self.assertNotIn("tools", model.payloads[2])


class GenericServerTests(unittest.TestCase):
    def serve(self, model):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(build(model)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def post(self, url, body):
        request = urllib.request.Request(f"{url}/v1/chat/completions", data=json.dumps(body).encode())
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.read().decode()

    def test_models_plain_and_streamed_answers(self):
        url = self.serve(FakeModel([{"content": "A"}, {"content": "B"}], [{"content": "A"}, {"content": "B"}]))
        with urllib.request.urlopen(f"{url}/v1/models", timeout=5) as response:
            self.assertEqual(json.load(response)["data"][0]["id"], "demo")
        messages = [{"role": "user", "content": "Hi"}]
        plain = json.loads(self.post(url, {"messages": messages}))
        self.assertEqual(plain["choices"][0]["message"]["content"], "AB")
        events = [line[6:] for line in self.post(url, {"messages": messages, "stream": True}).splitlines() if line]
        self.assertEqual(events.pop(), "[DONE]")
        chunks = [json.loads(e)["choices"][0] for e in events]
        self.assertEqual("".join(c["delta"].get("content", "") for c in chunks), "AB")
        self.assertEqual(chunks[-1]["finish_reason"], "stop")

    def test_unavailable_model_and_bad_request(self):
        url = self.serve(FakeModel([ModelError("down")]))
        for body, status in (({"messages": []}, 502), ({}, 400)):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.post(url, body)
            self.assertEqual(caught.exception.code, status)
            caught.exception.close()

    def test_refuses_negative_content_length(self):
        url = self.serve(FakeModel())
        connection = http.client.HTTPConnection(url.removeprefix("http://"), timeout=5)
        self.addCleanup(connection.close)
        connection.request("POST", "/v1/chat/completions", headers={"Content-Length": "-1"})
        self.assertEqual(connection.getresponse().status, 400)


if __name__ == "__main__":
    unittest.main()
