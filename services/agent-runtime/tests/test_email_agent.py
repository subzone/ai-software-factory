from __future__ import annotations

import json
import unittest
from contextlib import contextmanager
from email.message import EmailMessage
from unittest import mock

from ai_factory.email_agent import EmailAgent, body_text, matches, parse
from ai_factory.generic import GenericAgent, ModelError
from ai_factory.mcp_client import MCPToolRouter

REPLY = {"name": "email_reply", "requireApproval": True}
TICKET = {"name": "ticket", "requireApproval": True}


def call(name, **arguments):
    return [{"tool_calls": [{"index": 0, "id": "c1", "function": {"name": name, "arguments": json.dumps(arguments)}}]}]


def incoming(sender="Ana <ana@example.com>", subject="Order 7", text="Where is my order?", **headers):
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, "support@me.test", subject
    message["Message-ID"], message["Date"] = "<1@example.com>", "Sun, 27 Dec 2026 10:00:00 +0000"
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    message.set_content(text)
    return message.as_bytes()


class FakeModel:
    def __init__(self, *turns):
        self.turns, self.payloads = list(turns), []

    def __call__(self, payload):
        self.payloads.append(json.loads(json.dumps(payload)))
        for delta in self.turns.pop(0):
            if isinstance(delta, Exception):
                raise delta
            yield delta


class FakeMailbox:
    def __init__(self, *messages):
        self.folders = {"INBOX": {str(i): m for i, m in enumerate(messages, 1)}, "Drafts": {}}
        self.marked, self.next_uid = set(), 100

    def ensure_folder(self, folder):
        self.folders.setdefault(folder, {})

    def drafts_folder(self):
        return "Drafts"

    def select(self, folder):
        self.selected = folder

    def unmarked(self, marker, days=None):
        return [uid for uid in self.folders[self.selected] if uid not in self.marked]

    def contains(self, folder, message_id):
        self.selected = folder
        return any(m["Message-ID"] == message_id for m in self.read(folder))

    def mark(self, uid, marker):
        self.marked.add(uid)

    def headers(self, uid):
        return self.folders[self.selected][uid].split(b"\n\n", 1)[0] + b"\n\n"

    def message(self, uid):
        return self.folders[self.selected][uid]

    def add(self, folder, message, flags=""):
        self.next_uid += 1
        self.folders[folder][str(self.next_uid)] = message.as_bytes()

    def delete(self, uid):
        del self.folders[self.selected][uid]

    def move_all(self, source, target):
        self.folders[target].update(self.folders[source])
        self.folders[source].clear()

    def read(self, folder):
        return [parse(raw) for raw in self.folders[folder].values()]


class FakeAccount:
    address, password, auth_server = "support@me.test", "secret", "mx.me.test"

    def __init__(self, mailbox):
        self.mailbox, self.sent = mailbox, []

    @contextmanager
    def open(self):
        yield self.mailbox

    def send(self, message):
        self.sent.append(message)


class EmailAgentTests(unittest.TestCase):
    def setUp(self):
        self.tool_calls = []
        quiet = mock.patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)

    def mcp(self, url, payload, timeout):
        if payload["method"] == "tools/list":
            return 200, {"result": {"tools": [{"name": "ticket"}, {"name": "lookup"}, {"name": "unlisted"}]}}
        self.tool_calls.append(payload["params"])
        return 200, {"result": {"content": [{"type": "text", "text": "SAP-1"}]}}

    def build(self, mailbox, *turns, tools=(REPLY, TICKET), **trigger):
        self.model = FakeModel(*turns)
        definition = {"name": "helper", "model": "m", "instructions": "Help.", "limits": {"maxTurns": 4},
                      "tools": list(tools)}
        router = MCPToolRouter(endpoints={"x": "http://mcp"}, transport=self.mcp)
        account = FakeAccount(mailbox)
        agent = EmailAgent(GenericAgent(definition, self.model, router), definition,
                           {"type": "email", "mailbox": "support", **trigger}, account)
        return agent, account

    def test_reply_with_approval_becomes_a_draft_once(self):
        box = FakeMailbox(incoming())
        agent, account = self.build(box, call("email_reply", text="On its way."), [{"content": "Done"}])
        agent.poll()
        agent.poll()
        [draft] = box.read("Drafts")
        self.assertEqual((draft["To"], draft["Subject"]), ("ana@example.com", "Re: Order 7"))
        self.assertEqual(draft["In-Reply-To"], "<1@example.com>")
        self.assertIn("On its way.", draft.get_content())
        self.assertIn("> Where is my order?", draft.get_content())
        self.assertEqual(account.sent, [])
        offered = [t["function"]["name"] for t in self.model.payloads[0]["tools"]]
        self.assertEqual(offered, ["email_reply", "ticket"])

    def test_action_runs_only_after_a_person_moves_it_and_only_once(self):
        box = FakeMailbox(incoming())
        agent, _ = self.build(box, call("ticket", title="Late order"), [{"content": "Done"}])
        agent.poll()
        self.assertEqual(self.tool_calls, [])
        [request] = box.read(agent.to_approve)
        self.assertIn("Late order", request.get_body().get_content())
        box.move_all(agent.to_approve, agent.approved)
        agent.poll()
        agent.poll()
        self.assertEqual(self.tool_calls, [{"name": "ticket", "arguments": {"title": "Late order"}}])
        self.assertEqual(box.folders[agent.approved], {})
        [record] = box.read(agent.done)
        self.assertIn("SAP-1", record.get_content())

    def test_crash_before_the_marker_does_not_repeat_an_action(self):
        box = FakeMailbox(incoming())
        turns = (call("ticket", title="Late"), [{"content": "Done"}])
        agent, _ = self.build(box, *turns, *turns)
        with mock.patch.object(box, "mark", side_effect=OSError("gone")), self.assertRaises(OSError):
            agent.poll()
        copy = dict(box.folders[agent.to_approve])
        box.move_all(agent.to_approve, agent.approved)
        agent.poll()
        self.assertEqual((len(self.tool_calls), box.folders[agent.to_approve]), (1, {}))
        box.folders[agent.approved] = {"300": next(iter(copy.values()))}  # approving a copy does nothing either
        agent.poll()
        self.assertEqual((len(self.tool_calls), box.folders[agent.approved]), (1, {}))

    def test_replies_go_to_the_sender_and_not_to_reply_to(self):
        box = FakeMailbox(incoming(Reply_To="victim@other.test"))
        agent, _ = self.build(box, call("email_reply", text="Hi"), [{"content": "Done"}])
        agent.poll()
        self.assertEqual(box.read("Drafts")[0]["To"], "ana@example.com")

    def test_forged_or_foreign_message_in_the_approved_folder_does_nothing(self):
        box = FakeMailbox(incoming())
        agent, _ = self.build(box, call("ticket", title="Real"), [{"content": "Done"}])
        agent.poll()
        [(uid, raw)] = box.folders[agent.to_approve].items()
        forged = parse(raw)
        [part] = forged.iter_attachments()
        signed = json.loads(part.get_payload(decode=True))
        part.set_content(json.dumps({**signed, "signature": "0" * 64}).encode(),
                         maintype="application", subtype="json", filename="request.json")
        box.folders[agent.approved] = {"200": forged.as_bytes(), "201": incoming()}
        agent.poll()
        self.assertEqual(self.tool_calls, [])
        self.assertEqual(len(box.folders[agent.approved]), 2)  # a misplaced email is not deleted

    def test_tool_that_was_removed_from_the_agent_no_longer_runs(self):
        box = FakeMailbox(incoming())
        agent, _ = self.build(box, call("ticket"), [{"content": "Done"}])
        agent.poll()
        box.move_all(agent.to_approve, agent.approved)
        agent, _ = self.build(box, tools=[REPLY])
        agent.poll()
        self.assertEqual(self.tool_calls, [])
        self.assertIn("may no longer use", box.read(agent.done)[0].get_content())

    def test_unlisted_tool_is_refused(self):
        box = FakeMailbox(incoming())
        agent, _ = self.build(box, call("unlisted"), [{"content": "Sorry"}])
        agent.poll()
        self.assertEqual(self.tool_calls, [])
        self.assertIn("not permitted", self.model.payloads[1]["messages"][-1]["content"])

    def test_sends_without_approval_only_to_a_verified_sender(self):
        tools = [{"name": "email_reply", "requireApproval": False}]
        verified = {"Authentication_Results": "mx.me.test; dkim=pass; dmarc=pass header.from=example.com"}
        cases = [
            (incoming(**verified), 1),
            (incoming(), 0),
            (incoming(**verified, Reply_To="victim@other.test"), 0),
            (incoming(Authentication_Results="mx.me.test; dmarc=fail"), 0),
            (incoming(Authentication_Results="mx.evil.test; dmarc=pass header.from=example.com"), 0),
            (incoming(Authentication_Results="mx.me.test; dmarc=pass header.from=other.test"), 0),
            (incoming(Authentication_Results='mx.me.test; spf=pass smtp.mailfrom="; dmarc=pass header.from=example.com"'), 0),
        ]
        for raw, sent in cases:
            box = FakeMailbox(raw)
            agent, account = self.build(box, call("email_reply", text="Hi"), [{"content": "Done"}], tools=tools)
            agent.poll()
            self.assertEqual((len(account.sent), len(box.folders["Drafts"])), (sent, 1 - sent))
            for message in account.sent:
                self.assertEqual(message["Auto-Submitted"], "auto-replied")

    def test_same_action_in_other_words_is_requested_once(self):
        box = FakeMailbox(incoming())
        agent, _ = self.build(box, call("ticket", key="SAP-1", text="Export fails"),
                              call("ticket", key="SAP-1", text="The export fails"),
                              call("ticket", key="SAP-2", text="Login fails"), [{"content": "Done"}])
        agent.poll()
        self.assertEqual(len(box.folders[agent.to_approve]), 2)

    def test_does_not_send_while_an_action_waits(self):
        box = FakeMailbox(incoming(Authentication_Results="mx.me.test; dmarc=pass header.from=example.com"))
        agent, account = self.build(box, call("email_reply", text="It is logged."), call("ticket"),
                                    call("email_reply", text="A colleague will look at it."), [{"content": "Done"}],
                                    tools=[{"name": "email_reply", "requireApproval": False}, TICKET])
        agent.poll()
        self.assertEqual(account.sent, [])
        self.assertIn("call email_reply again", self.model.payloads[2]["messages"][-1]["content"])
        self.assertIn("A colleague will look", box.read("Drafts")[0].get_content())

    def test_reply_is_a_draft_when_approval_is_not_mentioned(self):
        box = FakeMailbox(incoming(Authentication_Results="mx; dmarc=pass"))
        agent, account = self.build(box, call("email_reply", text="Hi"), [{"content": "Done"}],
                                    tools=[{"name": "email_reply"}])
        agent.poll()
        self.assertEqual((len(account.sent), len(box.folders["Drafts"])), (0, 1))

    def test_ignores_robots_itself_and_emails_that_do_not_match(self):
        box = FakeMailbox(
            incoming(Auto_Submitted="auto-replied"), incoming(List_Unsubscribe="<mailto:x@y.z>"),
            incoming(sender="noreply@example.com"), incoming(sender="support@me.test"),
            incoming(sender="bob@other.test"), incoming(subject="Hello"),
        )
        agent, _ = self.build(box, match={"from": ["*@example.com"], "subject": ["order"]})
        agent.poll()
        self.assertEqual(self.model.payloads, [])
        self.assertEqual(box.marked, set())

    def test_automatic_email_can_start_an_action_but_gets_no_reply(self):
        box = FakeMailbox(incoming(sender="noreply@example.com"))
        agent, _ = self.build(box, call("email_reply", text="Hi"), call("ticket"), [{"content": "Done"}],
                              includeAutomatic=True)
        agent.poll()
        self.assertEqual([t["function"]["name"] for t in self.model.payloads[0]["tools"]], ["ticket"])
        self.assertEqual(box.folders["Drafts"], {})
        self.assertEqual(len(box.folders[agent.to_approve]), 1)

    def test_model_failure_is_tried_again(self):
        box = FakeMailbox(incoming())
        agent, _ = self.build(box, [ModelError("down")], call("email_reply", text="Hi"), [{"content": "Done"}])
        agent.poll()
        self.assertEqual(box.marked, set())
        agent.poll()
        self.assertEqual(len(box.folders["Drafts"]), 1)

    def test_hourly_limit(self):
        box = FakeMailbox(incoming(), incoming(), incoming())
        agent, _ = self.build(box, [{"content": "-"}], [{"content": "-"}], maxPerHour=2)
        agent.poll()
        self.assertEqual(len(self.model.payloads), 2)


class ParsingTests(unittest.TestCase):
    def test_html_only_and_unknown_character_set(self):
        html = b"Content-Type: text/html\n\n<style>x{}</style><p>Hello</p><script>bad()</script>there"
        self.assertEqual(body_text(parse(html)), "Hello\nthere")
        self.assertEqual(body_text(parse(b"Content-Type: text/plain; charset=nonsense\n\nHi")), "Hi")

    def test_display_name_cannot_pass_as_the_sender(self):
        message = parse(incoming(sender='"boss@example.com" <evil@other.test>'))
        self.assertFalse(matches(message, {"from": ["*@example.com"]}))
        self.assertTrue(matches(message, {"to": ["support@*"]}))


if __name__ == "__main__":
    unittest.main()
