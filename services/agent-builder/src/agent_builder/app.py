"""HTTP server of the agent builder.

People sign in with their chat account: the page asks LibreChat for a token on the same address, and
every request carries it. Anyone with an account can fill in the form. Only chat administrators can publish.
"""

import hashlib
import json
import os
import re
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import yaml

from .definitions import SECRET_NAME, FormProblem, approval_required, build, email_trigger, to_form, to_yaml
from .github import GitHubProblem, NotFound, Repository
from .mailcheck import MailboxProblem, check_mailbox
from .seal import seal

PATH = "/agent-builder"
STATIC = Path(__file__).parent / "static"
TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}
MAX_BODY_BYTES = 100_000
MAX_AGENTS_PER_PERSON = 3
MAILBOX_CHECKS = (10, 600)  # so many in so many seconds: the check must not help anyone to guess passwords
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
}


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class ChatUsers:
    """Asks LibreChat who a token belongs to."""

    def __init__(self, url: str) -> None:
        self._url = f"{url.rstrip('/')}/api/user"
        self._known: dict[str, tuple[float, dict[str, Any]]] = {}

    def __call__(self, authorization: str, fresh: bool = False) -> dict[str, Any]:
        if not authorization.startswith("Bearer "):
            raise Refused(401, "Please sign in to the chat first.")
        key = hashlib.sha256(authorization.encode()).hexdigest()
        now = time.monotonic()
        if not fresh and key in self._known and self._known[key][0] > now:
            return self._known[key][1]
        request = urllib.request.Request(self._url, headers={"Authorization": authorization})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                found = json.load(response)
            user = {"email": str(found["email"]).lower(), "admin": found.get("role") == "ADMIN"}
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise Refused(401, "Please sign in to the chat first.") from None
            raise Refused(502, "The chat can't confirm who you are right now.") from None
        except (OSError, ValueError, KeyError, TypeError):
            raise Refused(502, "The chat can't confirm who you are right now.") from None
        # A new dict each time: other threads may be reading the old one
        self._known = {**{k: v for k, v in self._known.items() if v[0] > now}, key: (now + 60, user)}
        return user


class Builder:
    def __init__(self, repository: Repository, users: Callable[..., dict[str, Any]], certificate: Callable[[], bytes],
                 check: Callable[..., list[str]] = check_mailbox) -> None:
        self.repository, self.users, self._certificate, self._check = repository, users, certificate, check
        self._checks: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def handle(self, method: str, path: str, user: dict[str, Any], body: dict[str, Any]) -> Any:
        routes: list[tuple[str, str, Callable[..., Any]]] = [
            ("GET", r"/options", self.options),
            ("GET", r"/agents", self.overview),
            ("GET", r"/agents/([a-z0-9-]+)", self.read),
            ("POST", r"/agents", self.save),
            ("POST", r"/agents/([a-z0-9-]+)/remove", self.remove),
            ("POST", r"/mailbox", self.check_mailbox),
            ("GET", r"/changes/(\d+)", self.change),
            ("POST", r"/changes/(\d+)/publish", self.publish),
            ("POST", r"/changes/(\d+)/discard", self.discard),
        ]
        for verb, pattern, function in routes:
            match = re.fullmatch(pattern, path)
            if match and verb == method:
                return function(user, body, *match.groups())
        raise Refused(404, "Not found")

    def _platform(self) -> dict[str, Any]:
        def read(path: str) -> Any:
            return yaml.safe_load(self.repository.file(path))  # JSON is YAML too

        return {"schema": read("schemas/agent.schema.json"), "tools": read("catalog/tools.yaml")["tools"],
                "models": read("catalog/models.yaml")["models"]}

    def options(self, user: dict[str, Any], body: Any) -> dict[str, Any]:
        tools = [{"name": name, "label": tool["label"], "changes": tool["access"] != "read",
                  "approval": {c: approval_required(tool, c) for c in ("internal", "public")}}
                 for name, tool in self._platform()["tools"].items()
                 if tool.get("label") and tool.get("trigger") in (None, "email")]
        return {"user": user, "tools": tools}

    @staticmethod
    def _may_see(user: dict[str, Any], agent: dict[str, Any]) -> bool:
        return user["admin"] or agent["owner"] == user["email"]

    def _summary(self, agent: dict[str, Any]) -> dict[str, Any]:
        trigger = email_trigger(agent)
        return {"name": agent["name"], "displayName": agent["displayName"], "description": agent["description"],
                "owner": agent["owner"], "address": trigger["mailbox"]["address"] if trigger else None}

    def overview(self, user: dict[str, Any], body: Any) -> dict[str, Any]:
        return {
            "agents": [self._summary(a) for a in self.repository.agents() if self._may_see(user, a)],
            "changes": [{**self._summary(c["agent"]), "number": c["number"], "removes": c["removes"]}
                        for c in self.repository.changes() if self._may_see(user, c["agent"])],
        }

    def _own(self, user: dict[str, Any], name: str) -> dict[str, Any]:
        agent = self.repository.agent(name)
        if not self._may_see(user, agent):
            raise NotFound(name)  # don't tell that it exists
        return agent

    def _waiting(self, name: str) -> dict[str, Any] | None:
        return next((c for c in self.repository.changes() if c["name"] == name), None)

    def read(self, user: dict[str, Any], body: Any, name: str) -> dict[str, Any]:
        """The agent as it was last saved, so a change that still waits can be changed again."""
        waiting = self._waiting(name)
        agent = waiting["agent"] if waiting and not waiting["removes"] else self.repository.agent(name)
        if not self._may_see(user, agent):
            raise NotFound(name)
        if not email_trigger(agent):
            raise Refused(409, "This agent has no mailbox, so it can't be changed here.")
        return {**to_form(agent), "published": any(a["name"] == name for a in self.repository.agents())}

    def check_mailbox(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        mailbox = body.get("mailbox")
        return {"folders": self._folders(user, mailbox if isinstance(mailbox, dict) else {}, str(body.get("password") or ""))}

    def _folders(self, user: dict[str, Any], mailbox: dict[str, Any], password: str) -> list[str]:
        address = str(mailbox.get("address") or "").strip()
        hosts = [str(mailbox.get(key) or "").strip().lower() for key in ("imapHost", "smtpHost")]
        if not address or not password or not all(hosts):
            raise FormProblem("Fill in the address, the password and the mail servers first.")
        limit, seconds = MAILBOX_CHECKS
        with self._lock:
            recent, now = self._checks[user["email"]], time.monotonic()
            while recent and recent[0] < now - seconds:
                recent.popleft()
            if len(recent) >= limit:
                raise Refused(429, "Too many tries. Please wait ten minutes.")
            recent.append(now)
        return self._check(str(mailbox.get("username") or address).strip(), password, *hosts)

    def save(self, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        form = body.get("form")
        if not isinstance(form, dict):
            raise FormProblem("The form is empty.")
        changes, agents = self.repository.changes(), self.repository.agents()
        versions = [c["agent"] for c in changes] + agents  # what waits comes first
        existing = None
        if form.get("name"):
            existing = next((a for a in versions if a["name"] == form["name"]), None)
            if not existing or not self._may_see(user, existing):
                raise NotFound(form["name"])
        agent = build(form, user["email"], self._platform(), existing)
        name, password = agent["name"], str(body.get("password") or "")
        if not existing:
            if any(a["name"] == name for a in versions):
                raise FormProblem("Another agent already has this name. Please choose a different one.")
            owned = {a["name"] for a in versions if a["owner"] == user["email"]}
            if not user["admin"] and len(owned) >= MAX_AGENTS_PER_PERSON:
                raise FormProblem(f"You can have {MAX_AGENTS_PER_PERSON} agents. Remove one first.")

        if password:
            mailbox = email_trigger(agent)["mailbox"]
            self._folders(user, mailbox, password)  # an agent that can't sign in would only fail later, out of sight
            sealed = seal(password, self._certificate(), f"agent-{name}", SECRET_NAME)
        else:
            sealed = self._stored_password(name, agent, changes, agents)
        files = {f"agents/{name}/agent.yaml": to_yaml(agent),
                 f"agents/{name}/secrets.yaml": to_yaml({"sealedSecrets": {"MAIL_PASSWORD": sealed}})}
        verb = "Change" if any(a["name"] == name for a in agents) else "Add"
        return {"number": self.repository.propose(
            name, files, f"{verb} the agent {name}",
            f"{verb}s the agent `{name}`. Prepared in the agent builder, where an administrator publishes it.")}

    def _stored_password(self, name: str, agent: dict[str, Any], changes: list, agents: list) -> str:
        """The encrypted password that is already in Git, if the mailbox is still the same one.

        A password must not go to a server that its owner did not type it for.
        """
        before = [(c["agent"], c["sha"]) for c in changes if c["name"] == name and not c["removes"]]
        before += [(a, "") for a in agents if a["name"] == name]
        for old, ref in before:
            if (email_trigger(old) or {}).get("mailbox") == email_trigger(agent)["mailbox"]:
                return yaml.safe_load(self.repository.file(f"agents/{name}/secrets.yaml", ref))["sealedSecrets"]["MAIL_PASSWORD"]
        raise FormProblem("Type the password of the mailbox.")

    def remove(self, user: dict[str, Any], body: Any, name: str) -> dict[str, Any]:
        agent = self._own(user, name)
        files: dict[str, str | None] = {f"agents/{name}/agent.yaml": None}
        try:
            self.repository.file(f"agents/{name}/secrets.yaml")
            files[f"agents/{name}/secrets.yaml"] = None
        except NotFound:
            pass
        return {"number": self.repository.propose(
            name, files, f"Remove the agent {agent['name']}",
            f"Removes the agent `{name}`. Prepared in the agent builder, where an administrator publishes it.")}

    def _visible_change(self, user: dict[str, Any], number: str) -> dict[str, Any]:
        change = self.repository.change(int(number))
        if not self._may_see(user, change["agent"]):
            raise NotFound(number)
        return change

    def change(self, user: dict[str, Any], body: Any, number: str) -> dict[str, Any]:
        change = self._visible_change(user, number)
        return {"number": change["number"], "sha": change["sha"], "removes": change["removes"],
                "form": to_form(change["agent"]), "checks": self.repository.checks(change["sha"])}

    def publish(self, user: dict[str, Any], body: dict[str, Any], number: str) -> dict[str, Any]:
        if not user["admin"]:
            raise Refused(403, "Only an administrator can publish.")
        change = self._visible_change(user, number)
        if body.get("sha") != change["sha"]:
            raise Refused(409, "This agent was changed after you opened it. Please look at it again.")
        if self.repository.checks(change["sha"]) != "passed":
            raise Refused(409, "The automatic checks haven't passed.")
        self.repository.publish(change)
        return {}

    def discard(self, user: dict[str, Any], body: Any, number: str) -> dict[str, Any]:
        self.repository.discard(self._visible_change(user, number))
        return {}


def make_handler(builder: Builder) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.partition("?")[0]
            if path == "/healthz":
                return self._json(200, {"status": "ok"})
            if path == PATH:
                self.send_response(301)
                self.send_header("Location", PATH + "/")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            if path.startswith(f"{PATH}/api/"):
                return self._api("GET", path)
            name = path.removeprefix(PATH + "/") or "index.html"
            if path.startswith(PATH + "/") and re.fullmatch(r"[a-z]+\.(html|js|css)", name) and (STATIC / name).is_file():
                return self._send(200, TYPES[Path(name).suffix], (STATIC / name).read_bytes())
            return self._json(404, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.partition("?")[0]
            return self._api("POST", path) if path.startswith(f"{PATH}/api/") else self._json(404, {"error": "Not found"})

        def _api(self, method: str, path: str) -> None:
            try:
                # Whoever changes something is checked with the chat every time, in case they just lost access
                user = builder.users(self.headers.get("Authorization") or "", fresh=method == "POST")
                body = self._body() if method == "POST" else {}
                self._json(200, builder.handle(method, path.removeprefix(f"{PATH}/api"), user, body))
            except Refused as exc:
                self._json(exc.status, {"error": str(exc)})
            except (FormProblem, MailboxProblem) as exc:
                self._json(422, {"error": str(exc)})
            except NotFound:
                self._json(404, {"error": "This doesn't exist, or it is not yours."})
            except GitHubProblem as exc:
                print(f"github: {exc}", flush=True)
                self._json(502, {"error": "Saving isn't possible right now. Please try again in a minute."})
            except Exception:  # noqa: BLE001 - the trace shows code, never what the person typed
                traceback.print_exc(limit=5, chain=False)
                self._json(500, {"error": "Something went wrong. Please try again."})

        def _body(self) -> dict[str, Any]:
            self.close_connection = True  # an unread body must not be taken for the next request
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= MAX_BODY_BYTES:
                    raise ValueError
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                raise Refused(400, "The request can't be read.") from None
            return body

        def _json(self, status: int, payload: Any) -> None:
            self._send(status, "application/json", json.dumps(payload).encode())

        def _send(self, status: int, kind: str, content: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return Handler


def main() -> None:
    def certificate() -> bytes:
        with urllib.request.urlopen(os.environ["SEALING_CERTIFICATE_URL"], timeout=10) as response:
            return response.read()

    repository = Repository(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"],
                            os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    builder = Builder(repository, ChatUsers(os.environ["CHAT_URL"]), certificate)
    print("agent builder listening on :8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), make_handler(builder)).serve_forever()


if __name__ == "__main__":
    main()
