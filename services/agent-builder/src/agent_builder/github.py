"""The platform repository on GitHub: the only place where the builder keeps anything.

A change is a branch `builder/<agent>` with a pull request. Publishing it merges that request.
"""

import base64
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import yaml

PREFIX = "builder/"
CACHE_SECONDS = 20


class NotFound(Exception):
    pass


class GitHubProblem(Exception):
    pass


class Repository:
    def __init__(self, name: str, token: str, api: str = "https://api.github.com", base: str = "main") -> None:
        self._url, self._token, self._base = f"{api}/repos/{name}", token, base
        self._cache: dict[tuple[str, str], tuple[float, Any]] = {}
        self._lock = threading.Lock()  # one change at a time

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        request = urllib.request.Request(
            self._url + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agent-builder"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            if exc.code == 404:
                raise NotFound(path) from None
            raise GitHubProblem(f"{method} {path}: HTTP {exc.code}: {detail}") from None
        except OSError as exc:
            raise GitHubProblem(f"{method} {path}: {exc}") from None

    def file(self, path: str, ref: str = "") -> str:
        key = (path, ref or self._base)
        cached = self._cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        found = self._call("GET", f"/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(key[1], safe='')}")
        text = base64.b64decode(found["content"]).decode()
        now = time.monotonic()
        # A new dict each time: other threads may be reading the old one
        self._cache = {**{k: v for k, v in self._cache.items() if v[0] > now}, key: (now + CACHE_SECONDS, text)}
        return text

    def agent(self, name: str, ref: str = "") -> dict[str, Any]:
        return yaml.safe_load(self.file(f"agents/{name}/agent.yaml", ref))

    def agents(self) -> list[dict[str, Any]]:
        folders = [entry["name"] for entry in self._call("GET", f"/contents/agents?ref={self._base}") if entry["type"] == "dir"]
        return [self.agent(name) for name in folders]

    def changes(self) -> list[dict[str, Any]]:
        """Open changes, with the agent as it would become, or as it is now if the change removes it."""
        return [self._change(pull) for pull in self._call("GET", "/pulls?state=open&per_page=100") if self._ours(pull)]

    def change(self, number: int) -> dict[str, Any]:
        pull = self._call("GET", f"/pulls/{number}")
        if pull["state"] != "open" or not self._ours(pull):
            raise NotFound(str(number))
        return self._change(pull)

    @staticmethod
    def _ours(pull: dict[str, Any]) -> bool:
        head = pull["head"]
        return head["ref"].startswith(PREFIX) and bool(head["repo"]) and head["repo"]["id"] == pull["base"]["repo"]["id"]

    def _change(self, pull: dict[str, Any]) -> dict[str, Any]:
        name, sha = pull["head"]["ref"].removeprefix(PREFIX), pull["head"]["sha"]
        try:
            agent, removes = self.agent(name, sha), False
        except NotFound:
            agent, removes = self.agent(name), True
        return {"number": pull["number"], "name": name, "sha": sha, "agent": agent, "removes": removes}

    def checks(self, sha: str) -> str:
        """waiting, passed or failed"""
        runs = self._call("GET", f"/actions/runs?head_sha={sha}&event=pull_request")["workflow_runs"]
        if not runs or any(run["status"] != "completed" for run in runs):
            return "waiting"
        return "passed" if all(run["conclusion"] in ("success", "skipped", "neutral") for run in runs) else "failed"

    def propose(self, name: str, files: dict[str, str | None], title: str, description: str) -> int:
        """Commit the files (None deletes one) on top of the current main, and return the pull request's number."""
        with self._lock:
            branch = PREFIX + name
            parent = self._call("GET", f"/git/ref/heads/{self._base}")["object"]["sha"]
            tree = self._call("POST", "/git/trees", {
                "base_tree": self._call("GET", f"/git/commits/{parent}")["tree"]["sha"],
                "tree": [{"path": path, "mode": "100644", "type": "blob",
                          **({"sha": None} if content is None else {"content": content})}
                         for path, content in files.items()]})
            commit = self._call("POST", "/git/commits", {"message": title, "tree": tree["sha"], "parents": [parent]})["sha"]
            try:
                self._call("GET", f"/git/ref/heads/{branch}")
                self._call("PATCH", f"/git/refs/heads/{branch}", {"sha": commit, "force": True})
            except NotFound:
                self._call("POST", "/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit})
            for pull in self._call("GET", "/pulls?state=open&per_page=100"):
                if pull["head"]["ref"] == branch and self._ours(pull):
                    self._call("PATCH", f"/pulls/{pull['number']}", {"title": title, "body": description})
                    return pull["number"]
            return self._call("POST", "/pulls", {"title": title, "body": description, "head": branch, "base": self._base})["number"]

    def publish(self, change: dict[str, Any]) -> None:
        self._call("PUT", f"/pulls/{change['number']}/merge", {"sha": change["sha"], "merge_method": "squash"})
        self._cache = {}
        self._delete_branch(change["name"])

    def discard(self, change: dict[str, Any]) -> None:
        self._call("PATCH", f"/pulls/{change['number']}", {"state": "closed"})
        self._delete_branch(change["name"])

    def _delete_branch(self, name: str) -> None:
        try:
            self._call("DELETE", f"/git/refs/heads/{PREFIX}{name}")
        except (NotFound, GitHubProblem):
            pass  # already gone, for example because the repository deletes merged branches
