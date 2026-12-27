from __future__ import annotations

import base64
import datetime
import io
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from agent_builder import mailcheck
from agent_builder.app import Builder, ChatUsers, Refused, make_handler
from agent_builder.definitions import FormProblem, slug
from agent_builder.github import NotFound
from agent_builder.seal import seal

STRING = {"type": "string"}
PLATFORM = {
    "schemas/agent.schema.json": json.dumps({
        "type": "object", "properties": {"triggers": {"items": {"oneOf": [{"type": "object", "properties": {
            "mailbox": {"type": "object", "required": ["address", "imapHost", "smtpHost"], "additionalProperties": STRING}}}]}}}}),
    "catalog/models.yaml": "models: {cloud: {location: external}, local: {location: local}}",
    "catalog/tools.yaml": yaml.dump({"tools": {
        "email_reply": {"label": "Reply", "trigger": "email", "access": "write", "internet": True, "unattended": True},
        "ticket": {"label": "Add a ticket", "access": "write", "internet": True},
        "lookup": {"label": "Look up", "access": "read", "internet": False},
        "hidden": {"access": "read", "internet": False}}}),
}
ANA, BOB, ADMIN = ({"email": f"{name}@me.test", "admin": name == "admin"} for name in ("ana", "bob", "admin"))
MAILBOX = {"address": "shop@me.test", "imapHost": "imap.me.test", "smtpHost": "smtp.me.test"}


def form(**changes):
    return {"displayName": "Shop helper", "description": "Answers", "instructions": "Be kind.\nWe open at 7.",
            "dataClass": "internal", "mailbox": MAILBOX, "tools": [{"name": "email_reply", "requireApproval": True}], **changes}


class FakeRepository:
    """main, plus open changes that hold complete files"""

    def __init__(self):
        self.main, self.open, self.result = dict(PLATFORM), {}, "passed"

    def file(self, path, ref=""):
        files = self.open[int(ref)]["files"] if ref else self.main
        if files.get(path) is None:
            raise NotFound(path)
        return files[path]

    def agent(self, name, ref=""):
        return yaml.safe_load(self.file(f"agents/{name}/agent.yaml", ref))

    def agents(self):
        return [yaml.safe_load(text) for path, text in self.main.items() if path.endswith("agent.yaml")]

    def change(self, number):
        if number not in self.open:
            raise NotFound(number)
        name = self.open[number]["name"]
        removes = self.open[number]["files"][f"agents/{name}/agent.yaml"] is None
        return {"number": number, "name": name, "sha": str(number), "removes": removes,
                "agent": self.agent(name, "" if removes else str(number))}

    def changes(self):
        return [self.change(number) for number in self.open]

    def checks(self, sha):
        return self.result

    def propose(self, name, files, title, description):
        number = next((n for n, c in self.open.items() if c["name"] == name), len(self.open) + 1)
        self.open[number] = {"name": name, "files": files}
        return number

    def publish(self, change):
        for path, text in self.open.pop(change["number"])["files"].items():
            self.main.pop(path, None)
            if text is not None:
                self.main[path] = text

    def discard(self, change):
        del self.open[change["number"]]


class Certificate:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name, now = x509.Name([]), datetime.datetime.now(datetime.timezone.utc)
        self.pem = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(self.key.public_key())
                    .serial_number(1).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
                    .sign(self.key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM))

    def open(self, sealed, label):
        raw = base64.b64decode(sealed)
        size = int.from_bytes(raw[:2], "big")
        oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=label.encode())
        return AESGCM(self.key.decrypt(raw[2:2 + size], oaep)).decrypt(bytes(12), raw[2 + size:], None).decode()


CERTIFICATE = Certificate()


class BuilderTests(unittest.TestCase):
    def setUp(self):
        self.repository = FakeRepository()
        self.builder = Builder(self.repository, None, lambda: CERTIFICATE.pem, check=lambda *a: ["INBOX"])

    def save(self, user=ANA, password="pw", **changes):
        return self.builder.handle("POST", "/agents", user, {"form": form(**changes), "password": password})["number"]

    def publish(self, number, user=ADMIN):
        self.builder.handle("POST", f"/changes/{number}/publish", user, {"sha": str(number)})

    def test_saved_agent_has_an_encrypted_password_and_waits_for_an_administrator(self):
        number = self.save()
        files = self.repository.open[number]["files"]
        agent = yaml.safe_load(files["agents/shop-helper/agent.yaml"])
        self.assertEqual((agent["owner"], agent["model"], agent["triggers"][0]["mailbox"]), ("ana@me.test", "local", MAILBOX))
        self.assertNotIn("pw", files["agents/shop-helper/agent.yaml"])
        sealed = yaml.safe_load(files["agents/shop-helper/secrets.yaml"])["sealedSecrets"]["MAIL_PASSWORD"]
        self.assertEqual(CERTIFICATE.open(sealed, "agent-shop-helper/agent-secrets"), "pw")
        with self.assertRaises(Refused):
            self.publish(number, ANA)
        self.publish(number)
        self.assertEqual([a["name"] for a in self.builder.overview(ANA, {})["agents"]], ["shop-helper"])

    def test_others_see_nothing(self):
        number = self.save()
        for path in ("/changes/1", "/changes/1/discard"):
            with self.assertRaises(NotFound):
                self.builder.handle("POST" if "discard" in path else "GET", path, BOB, {})
        self.assertEqual(self.builder.overview(BOB, {}), {"agents": [], "changes": []})
        with self.assertRaises(FormProblem):  # nor can they take over the name
            self.save(BOB)
        self.publish(number)
        with self.assertRaises(NotFound):
            self.save(BOB, name="shop-helper")
        with self.assertRaises(FormProblem):
            self.save(BOB)

    def test_password_is_kept_only_for_the_same_mailbox(self):
        self.publish(self.save())
        before = self.repository.main["agents/shop-helper/secrets.yaml"]
        number = self.save(name="shop-helper", password="", description="New")
        self.assertEqual(self.repository.open[number]["files"]["agents/shop-helper/secrets.yaml"], before)
        with self.assertRaisesRegex(FormProblem, "password"):
            self.save(ADMIN, name="shop-helper", password="", mailbox={**MAILBOX, "imapHost": "imap.evil.test"})

    def test_administrator_changes_an_agent_without_taking_it_over(self):
        self.publish(self.save())
        number = self.save(ADMIN, name="shop-helper", password="", description="New")
        self.assertEqual(self.repository.change(number)["agent"]["owner"], "ana@me.test")

    def test_waiting_agent_can_be_changed_and_keeps_its_owner(self):
        first = self.save()
        self.assertEqual(self.save(ADMIN, name="shop-helper", password="", description="New"), first)
        self.assertEqual(self.repository.change(first)["agent"]["owner"], "ana@me.test")
        self.assertEqual(self.builder.handle("GET", "/agents/shop-helper", ANA, {})["description"], "New")
        with self.assertRaises(FormProblem):  # the empty form is for new agents only
            self.save(ADMIN)
        for call in (("GET", "/agents/shop-helper", BOB, {}), ("POST", "/agents", BOB, {"form": form(name="shop-helper")})):
            with self.assertRaises(NotFound):
                self.builder.handle(*call)

    def test_publishing_needs_passed_checks_and_the_version_that_was_reviewed(self):
        number = self.save()
        with self.assertRaisesRegex(Refused, "changed after"):
            self.builder.handle("POST", f"/changes/{number}/publish", ADMIN, {"sha": "older"})
        self.repository.result = "waiting"
        with self.assertRaisesRegex(Refused, "checks"):
            self.publish(number)

    def test_removal(self):
        self.publish(self.save())
        number = self.builder.handle("POST", "/agents/shop-helper/remove", ANA, {})["number"]
        self.assertTrue(self.builder.handle("GET", f"/changes/{number}", ANA, {})["removes"])
        self.publish(number)
        self.assertEqual(self.repository.main, PLATFORM)

    def test_policy_decides_about_approval(self):
        tools = [{"name": "email_reply", "requireApproval": False}, {"name": "ticket", "requireApproval": False}]
        for data_class, expected in (("internal", [True, True]), ("public", [False, True])):
            number = self.save(tools=tools, dataClass=data_class, displayName=f"Shop {data_class}")
            chosen = self.repository.change(number)["agent"]["tools"]
            self.assertEqual([t["requireApproval"] for t in chosen], expected)
        with self.assertRaisesRegex(FormProblem, "by themselves"):
            self.save(dataClass="public", tools=[tools[0], {"name": "lookup", "requireApproval": False}])
        with self.assertRaises(FormProblem):
            self.save(tools=[{"name": "hidden"}])

    def test_incomplete_forms(self):
        for changes in ({"instructions": " "}, {"displayName": "!!"}, {"mailbox": {"address": "a@b.c"}}, {"password": ""}):
            with self.assertRaises(FormProblem):
                self.save(**changes)

    def test_limit_of_agents_for_each_person(self):
        for number in range(3):
            self.save(displayName=f"Helper {'abc'[number]}")
        with self.assertRaisesRegex(FormProblem, "3 agents"):
            self.save(displayName="Helper d")
        self.save(name="helper-a", description="Changed")  # a waiting agent can still be changed

    def test_mailbox_check_is_limited(self):
        body = {"mailbox": MAILBOX, "password": "x"}
        for _ in range(10):
            self.builder.handle("POST", "/mailbox", ANA, body)
        with self.assertRaisesRegex(Refused, "Too many"):
            self.builder.handle("POST", "/mailbox", ANA, body)
        self.builder.handle("POST", "/mailbox", BOB, body)

    def test_names(self):
        self.assertEqual(slug("  Podrška & Đorđe 24/7 "), "podrska-djordje-24-7")


class ServerTests(unittest.TestCase):
    def setUp(self):
        def users(authorization, fresh=False):
            if authorization != "Bearer good":
                raise Refused(401, "Please sign in to the chat first.")
            return ANA

        builder = Builder(FakeRepository(), users, lambda: CERTIFICATE.pem)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(builder))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def get(self, path, **headers):
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url + path, headers=headers), timeout=5) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.headers, exc.read()

    def test_page_and_sign_in(self):
        status, headers, content = self.get("/agent-builder/")
        self.assertEqual((status, b"<main" in content), (200, True))
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(self.get("/agent-builder/../app.py")[0], 404)
        self.assertEqual(self.get("/agent-builder/api/options")[0], 401)
        status, _, content = self.get("/agent-builder/api/options", Authorization="Bearer good")
        self.assertEqual([t["name"] for t in json.loads(content)["tools"]], ["email_reply", "lookup", "ticket"])


class ChatUsersTests(unittest.TestCase):
    def test_changes_ask_the_chat_again(self):
        users = ChatUsers("http://chat")
        answers = [io.BytesIO(json.dumps({"email": "Ana@me.test", "role": role}).encode()) for role in ("ADMIN", "USER")]
        with mock.patch("urllib.request.urlopen", side_effect=answers):
            self.assertEqual(users("Bearer x"), {"email": "ana@me.test", "admin": True})
            self.assertTrue(users("Bearer x")["admin"])
            self.assertFalse(users("Bearer x", fresh=True)["admin"])


class MailcheckTests(unittest.TestCase):
    def test_connects_to_the_address_that_was_checked(self):
        with mock.patch.object(mailcheck.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("8.8.8.8", 0))]), \
                mock.patch.object(mailcheck.socket, "create_connection", side_effect=OSError) as connect:
            with self.assertRaises(mailcheck.MailboxProblem):
                mailcheck.check_mailbox("a", "b", "imap.me.test", "smtp.me.test")
        self.assertEqual(connect.call_args.args[0], ("8.8.8.8", 993))

    def test_refuses_servers_inside_the_network(self):
        for address in ("10.0.0.5", "127.0.0.1", "169.254.169.254", "fd00::1"):
            found = [(0, 0, 0, "", ("8.8.8.8", 0)), (0, 0, 0, "", (address, 0))]
            with mock.patch.object(mailcheck.socket, "getaddrinfo", return_value=found):
                with self.assertRaisesRegex(mailcheck.MailboxProblem, "not a public"):
                    mailcheck.check_mailbox("a", "b", "imap.me.test", "smtp.me.test")

    def test_folder_names(self):
        lines = [b'(\\HasNoChildren) "/" "Orders 2026"', b'(\\Noselect) "/" "[Gmail]"', b'(\\HasNoChildren) "/" INBOX',
                 b'() "/" "Agent x - done"', b'() "/" "Gel&APY-scht"']
        self.assertEqual(mailcheck.folder_names(lines), ["INBOX", "Orders 2026"])


if __name__ == "__main__":
    unittest.main()
