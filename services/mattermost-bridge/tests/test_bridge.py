from __future__ import annotations

import json
import threading
import unittest
from typing import Any

from mattermost_bridge.app import BridgeRouter, parse_human_command
from mattermost_bridge.client import MattermostClient, ThreadStore


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.a2a_calls: list[tuple[str, dict[str, Any]]] = []
        self._post_seq = 0

        def fake_mm_http(
            method: str,
            url: str,
            headers: dict[str, str],
            payload: dict[str, Any] | None,
            timeout: int,
        ) -> tuple[int, dict[str, Any]]:
            if not url.endswith("/api/v4/posts"):
                return 200, {"id": "ok"}  # channel lookups, pins and edits
            self._post_seq += 1
            assert payload is not None
            self.posts.append({"url": url, "payload": payload})
            return 201, {"id": f"post-{self._post_seq}"}

        def fake_a2a(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            self.a2a_calls.append((url, payload))
            return 200, {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"id": "task-99", "status": {"state": "completed"}},
            }

        self.router = BridgeRouter(
            mattermost_client=MattermostClient(
                base_url="http://mattermost:8065",
                bot_token="bot-tok",
                channel_ids={"product-and-adr": "ch-adr", "engineering": "ch-eng", "ops-sre": "ch-sre"},
                transport=fake_mm_http,
            ),
            thread_store=ThreadStore(":memory:"),
            role_base_urls={"cto": "http://exec:8080", "developer": "http://eng:8080", "sre": "http://ops:8080"},
            default_agent_base_url="http://exec:8080",
            callback_url="http://mattermost-bridge:8090",
            callback_token="secret-cb",
            alertmanager_token="am-secret",
            a2a_caller=fake_a2a,
        )

    def tearDown(self) -> None:
        self.router.threads.close()

    def test_feed_lines_are_top_level_and_tagged_with_ticket(self) -> None:
        def event(**kw):
            base = {"id": "t9", "contextId": "jira-KAN-8", "channel": "engineering",
                    "display_name": "Developer Agent", "metadata": {"role": "developer"}}
            base.update(kw)
            return self.router.handle("POST", "/events/task", json.dumps(base).encode())

        event(event="status", action="implement_task", summary="Implement KAN-8",
              status={"state": "working", "message": "Executing"})
        root = self.posts[-1]["payload"]
        self.assertNotIn("root_id", root)
        self.assertIn("Implement KAN-8", root["message"])

        event(event="progress", progress="opened a pull request · https://github.com/o/r/pull/3")
        prog = self.posts[-1]["payload"]
        self.assertNotIn("root_id", prog)
        self.assertIn("`KAN-8`", prog["message"])
        self.assertIn("pull/3", prog["message"])

        event(event="status", action="implement_task", summary="Implement KAN-8",
              status={"state": "completed", "message": "PR #3 opened with dashboard API and tests."})
        done = self.posts[-1]["payload"]
        self.assertNotIn("root_id", done)
        self.assertIn("PR #3 opened", done["message"])
        self.assertIn("completed", done["message"])

    def test_board_is_created_pinned_once_then_edited(self) -> None:
        s1, r1 = self.router.handle("POST", "/board", json.dumps(
            {"channel": "factory-board", "key": "factory-board", "message": "v1"}).encode())
        self.assertEqual((s1, r1["updated"]), (200, False))
        s2, r2 = self.router.handle("POST", "/board", json.dumps(
            {"channel": "factory-board", "key": "factory-board", "message": "v2"}).encode())
        self.assertEqual((s2, r2["updated"], r2["post_id"]), (200, True, r1["post_id"]))
        self.assertEqual(len([p for p in self.posts if p["payload"]["message"].startswith("v")]), 1)

    def test_thread_tracking_and_hitl_card_generation(self) -> None:
        status, res1 = self.router.handle(
            "POST",
            "/events/task",
            json.dumps(
                {
                    "id": "t1",
                    "contextId": "ctx-100",
                    "channel": "product-and-adr",
                    "display_name": "CTO Agent",
                    "status": {"state": "working", "message": "Drafting ADR"},
                    "metadata": {"role": "cto", "hitl": {"required": False}},
                }
            ).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(res1["root_id"], "post-1")
        self.assertNotIn("root_id", self.posts[0]["payload"])

        # Second event for same contextId replies in the root thread and builds HITL buttons
        status, res2 = self.router.handle(
            "POST",
            "/events/task",
            json.dumps(
                {
                    "id": "t2",
                    "contextId": "ctx-100",
                    "channel": "product-and-adr",
                    "display_name": "CTO Agent",
                    "status": {"state": "input-required", "message": "Approve ADR-0002?"},
                    "metadata": {
                        "role": "cto",
                        "hitl": {"required": True, "gate": "adr_approval"},
                    },
                }
            ).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(res2["root_id"], "post-1")
        p2 = self.posts[1]["payload"]
        # Approval cards need action, so they go to the channel, not into the thread.
        self.assertNotIn("root_id", p2)
        attachments = p2["props"]["attachments"]
        self.assertEqual(len(attachments[0]["actions"]), 3)
        self.assertEqual(attachments[0]["actions"][0]["id"], "approve")

    def test_action_callback_validates_token_and_updates_buttons(self) -> None:
        bad_status, _ = self.router.handle(
            "POST",
            "/callbacks/mattermost/action",
            json.dumps(
                {
                    "user_name": "milenko",
                    "context": {"task_id": "t2", "role": "cto", "gate": "adr_approval", "decision": "approve", "token": "wrong"},
                }
            ).encode(),
        )
        self.assertEqual(bad_status, 403)

        ok_status, resp = self.router.handle(
            "POST",
            "/callbacks/mattermost/action",
            json.dumps(
                {
                    "user_name": "milenko",
                    "context": {"task_id": "t2", "role": "cto", "gate": "adr_approval", "decision": "approve", "token": "secret-cb"},
                }
            ).encode(),
        )
        self.assertEqual(ok_status, 200)
        self.assertIn("Approved by @milenko", resp["update"]["message"])
        self.assertEqual(self.a2a_calls[0][0], "http://exec:8080/agents/cto/a2a")
        self.assertEqual(self.a2a_calls[0][1]["method"], "tasks/resume")

    def test_human_webhook_parses_aliases_and_dispatches_a2a(self) -> None:
        self.assertEqual(parse_human_command("@dev fix login bug"), ("developer", "fix login bug"))
        self.assertEqual(parse_human_command("!product Draft PRD"), ("product-manager", "Draft PRD"))
        self.assertEqual(parse_human_command("!dev implement feature"), ("developer", "implement feature"))
        self.assertEqual(parse_human_command("/factory pm plan sprint"), ("pm-orchestrator", "plan sprint"))
        self.assertIsNone(parse_human_command("plain chat message"))

        status, resp = self.router.handle(
            "POST",
            "/callbacks/mattermost/webhook",
            json.dumps({"token": "secret-cb", "text": "@cto design auth", "post_id": "root-42"}).encode(),
        )
        self.assertEqual(status, 200)
        self.assertIn("Dispatched to `cto`", resp["text"])
        self.assertEqual(self.a2a_calls[-1][1]["params"]["contextId"], "root-42")

        # Form-encoded Mattermost slash command (/factory cto check KAN)
        s_cmd, r_cmd = self.router.handle(
            "POST",
            "/callbacks/mattermost/webhook",
            b"token=mm-generated-tok&command=%2Ffactory&text=cto+check+KAN&channel_name=product-and-adr",
        )
        self.assertEqual(s_cmd, 200)
        self.assertEqual(r_cmd.get("response_type"), "in_channel")
        self.assertIn("Dispatched to `cto`", r_cmd["text"])
        self.assertEqual(self.a2a_calls[-1][1]["params"]["prompt"], "check KAN")

    def test_alertmanager_firing_dedup_and_resolved_in_same_thread(self) -> None:
        bad_s, _ = self.router.handle("POST", "/webhooks/alertmanager", json.dumps({"alerts": []}).encode())
        self.assertEqual(bad_s, 403)

        firing_payload = {
            "groupKey": "gk-1",
            "alerts": [
                {
                    "status": "firing",
                    "fingerprint": "fp-crash",
                    "labels": {
                        "alertname": "PodCrashLooping",
                        "severity": "critical",
                        "namespace": "mcp-servers",
                        "pod": "mcp-memory-xyz",
                    },
                    "annotations": {"summary": "mcp-memory crashlooping"},
                }
            ],
        }
        s1, r1 = self.router.handle("POST", "/webhooks/alertmanager?token=am-secret", json.dumps(firing_payload).encode())
        self.assertEqual(s1, 200)
        self.assertEqual(len(r1["dispatched"]), 1)
        self.assertEqual(self.a2a_calls[-1][0], "http://ops:8080/agents/sre/a2a")
        self.assertEqual(self.a2a_calls[-1][1]["params"]["action"], "triage_incident")

        # Duplicate firing alert is deduplicated without calling sre again
        calls_before = len(self.a2a_calls)
        s2, r2 = self.router.handle("POST", "/webhooks/alertmanager?token=am-secret", json.dumps(firing_payload).encode())
        self.assertEqual(s2, 200)
        self.assertEqual(r2["deduplicated"], ["incident-fp-crash"])
        self.assertEqual(len(self.a2a_calls), calls_before)

        # Resolved alert posts into the same #ops-sre thread without calling sre
        resolved_payload = {
            "alerts": [{**firing_payload["alerts"][0], "status": "resolved"}],
        }
        s3, r3 = self.router.handle("POST", "/webhooks/alertmanager?token=am-secret", json.dumps(resolved_payload).encode())
        self.assertEqual(s3, 200)
        self.assertEqual(r3["resolved"], ["incident-fp-crash"])
        self.assertEqual(len(self.a2a_calls), calls_before)
        self.assertEqual(self.posts[-1]["payload"]["root_id"], "post-1")
        self.assertIn("RESOLVED", self.posts[-1]["payload"]["message"])

    def test_async_dispatch_returns_immediately_and_calls_a2a_in_background(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []
        done = threading.Event()

        def bg_a2a(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            calls.append((url, payload))
            if len(calls) >= 2:
                done.set()
            return 200, {"jsonrpc": "2.0", "id": payload["id"], "result": {"id": "t-bg"}}

        async_router = BridgeRouter(
            mattermost_client=self.router.mm,
            thread_store=ThreadStore(":memory:"),
            role_base_urls={"product-manager": "http://exec:8080", "cto": "http://exec:8080"},
            default_agent_base_url="http://exec:8080",
            callback_url="http://mattermost-bridge:8090",
            callback_token="secret-cb",
            a2a_caller=bg_a2a,
            async_dispatch=True,
        )
        try:
            s_cmd, r_cmd = async_router.handle(
                "POST",
                "/callbacks/mattermost/webhook",
                b"token=mm-tok&command=%2Ffactory&text=product+Draft+PRD&channel_name=product-and-adr",
            )
            self.assertEqual(s_cmd, 200)
            self.assertEqual(r_cmd.get("response_type"), "in_channel")
            self.assertIn("working in background", r_cmd["text"])

            s_act, r_act = async_router.handle(
                "POST",
                "/callbacks/mattermost/action",
                json.dumps(
                    {
                        "user_name": "subzone",
                        "context": {"task_id": "t-2", "role": "cto", "gate": "adr_approval", "decision": "approve", "token": "secret-cb"},
                    }
                ).encode(),
            )
            self.assertEqual(s_act, 200)
            self.assertIn("Approved by @subzone", r_act["update"]["message"])
            self.assertTrue(done.wait(timeout=2.0))
            self.assertEqual(calls[0][1]["method"], "message/send")
            self.assertEqual(calls[1][1]["method"], "tasks/resume")
        finally:
            async_router.threads.close()


if __name__ == "__main__":
    unittest.main()
