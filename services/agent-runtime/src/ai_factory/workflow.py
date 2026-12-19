"""Ticket pipeline: Jira To Do -> developer -> PR -> QA + security review -> auto-merge -> Done.

The workflow lives in code so a ticket never stalls because a model forgot a step.
Agents do the creative work (implement, review); this controller moves tickets,
opens PRs, starts reviews, merges and picks the next ticket.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

Transport = Callable[[str, dict[str, Any], int], tuple[int, dict[str, Any]]]
NotifyFn = Callable[[dict[str, Any]], None]
HttpGet = Callable[[str, int], tuple[int, dict[str, Any]]]
BoardFn = Callable[[str, str], None]

GROOM_PROMPT = (
    "Backlog grooming requested by the ticket pipeline: fewer than {min_ready} tickets are ready. "
    "Inspect Jira project {project} (ignore starter tasks KAN-1..KAN-4) and Confluence for approved "
    "ADRs/Epics. Create {min_ready}-3 new small, concrete To Do tasks under the active Epic(s), each with "
    "acceptance criteria, the target repository written as subzone/<repo> in the description and the "
    "Epic as parent. Never duplicate existing tickets. Do NOT dispatch developer, qa or security and do "
    "NOT move tickets: the pipeline picks the new tickets up. Finish with the keys you created."
)


def _urllib_get(url: str, timeout: int) -> tuple[int, dict[str, Any]]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return 504, {}

ACTIVE_STAGES = ("dev", "review", "merge")
_VERDICT_RE = re.compile(r"VERDICT:\s*(APPROVE|REQUEST[_ ]CHANGES)", re.IGNORECASE)
_REPO_RE = re.compile(r"\b(subzone/[A-Za-z0-9_.-]*[A-Za-z0-9_])")
_TASK_DONE = ("completed", "failed", "canceled", "rejected", "input-required")


class PipelineError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class WorkItem:
    key: str
    summary: str = ""
    repo: str = ""
    branch: str = ""
    stage: str = "dev"
    pr_number: int | None = None
    pr_url: str = ""
    dev_task: str = ""
    qa_task: str = ""
    sec_task: str = ""
    rounds: int = 0
    retries: int = 0
    note: str = ""
    updated_at: str = field(default_factory=_now)


class PipelineStore:
    COLUMNS = (
        "key", "summary", "repo", "branch", "stage", "pr_number", "pr_url", "dev_task",
        "qa_task", "sec_task", "rounds", "retries", "note", "updated_at",
    )

    def __init__(self, path: str = ":memory:") -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS work_items (
                    key TEXT PRIMARY KEY, summary TEXT, repo TEXT, branch TEXT, stage TEXT,
                    pr_number INTEGER, pr_url TEXT, dev_task TEXT, qa_task TEXT, sec_task TEXT,
                    rounds INTEGER, retries INTEGER, note TEXT, updated_at TEXT)"""
            )
            self._conn.commit()

    def get(self, key: str) -> WorkItem | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {','.join(self.COLUMNS)} FROM work_items WHERE key = ?", (key,)
            ).fetchone()
        return WorkItem(*row) if row else None

    def save(self, item: WorkItem) -> WorkItem:
        item.updated_at = _now()
        values = [getattr(item, c) for c in self.COLUMNS]
        with self._lock:
            self._conn.execute(
                f"INSERT OR REPLACE INTO work_items ({','.join(self.COLUMNS)}) "
                f"VALUES ({','.join('?' * len(self.COLUMNS))})",
                values,
            )
            self._conn.commit()
        return item

    def list(self, stages: tuple[str, ...] | None = None) -> list[WorkItem]:
        sql = f"SELECT {','.join(self.COLUMNS)} FROM work_items"
        args: tuple[Any, ...] = ()
        if stages:
            sql += f" WHERE stage IN ({','.join('?' * len(stages))})"
            args = stages
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY updated_at DESC", args).fetchall()
        return [WorkItem(*r) for r in rows]


class TicketPipeline:
    def __init__(
        self,
        *,
        store: PipelineStore,
        mcp_endpoints: dict[str, str],
        mcp_transport: Transport,
        a2a_transport: Transport,
        peer_urls: dict[str, str],
        default_base_url: str,
        notifier: NotifyFn | None = None,
        project: str = "KAN",
        default_repo: str = "",
        base_branch: str = "main",
        wip_limit: int = 2,
        max_rounds: int = 2,
        auto_merge: bool = True,
        auto_merge_repos: frozenset[str] = frozenset(),
        channel: str = "engineering",
        exclude_keys: frozenset[str] = frozenset(),
        http_get: HttpGet | None = None,
        dev_slots: int = 3,
        min_ready: int = 2,
        groom_interval_seconds: float = 1800.0,
        board_fn: BoardFn | None = None,
        board_channel: str = "factory-board",
        role_names: dict[str, str] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._get = http_get or _urllib_get
        self.dev_slots = max(1, dev_slots)
        self.min_ready = max(0, min_ready)
        self.groom_interval = groom_interval_seconds
        self.board_fn = board_fn
        self.board_channel = board_channel
        self.role_names = role_names or {}
        self._clock = clock
        self._groom_task = ""
        self._last_groom = 0.0
        self._last_board = ("", 0.0)
        self._ready: list[dict[str, Any]] = []
        self.store = store
        self.endpoints = {k: v.rstrip("/") for k, v in mcp_endpoints.items() if v}
        self._mcp = mcp_transport
        self._a2a = a2a_transport
        self.peer_urls = {k: v.rstrip("/") for k, v in peer_urls.items()}
        self.default_base_url = default_base_url.rstrip("/")
        self.notifier = notifier
        self.project = project
        self.default_repo = default_repo
        self.base_branch = base_branch
        self.wip_limit = max(1, wip_limit)
        self.max_rounds = max(0, max_rounds)
        self.auto_merge = auto_merge
        self.auto_merge_repos = auto_merge_repos
        self.channel = channel
        self.exclude_keys = exclude_keys
        self._tick_lock = threading.Lock()

    # ----------------------------------------------------------------- driver

    def start(self, interval_seconds: float = 60.0) -> None:
        def _loop() -> None:
            while True:
                try:
                    self.tick()
                except Exception as exc:  # noqa: BLE001 - keep the pipeline alive
                    print(f"Pipeline tick failed: {exc}", file=sys.stderr)
                time.sleep(max(5.0, interval_seconds))

        threading.Thread(target=_loop, name="ticket-pipeline", daemon=True).start()

    def tick(self) -> None:
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            self._adopt()
            for item in self.store.list(ACTIVE_STAGES):
                try:
                    self._advance(item)
                except PipelineError as exc:
                    item.note = f"waiting: {exc}"[:500]
                    self.store.save(item)
            self._intake()
            try:
                self._publish_board()
            except Exception as exc:  # noqa: BLE001 - the board is best-effort
                print(f"Board update failed: {exc}", file=sys.stderr)
        finally:
            self._tick_lock.release()

    # ----------------------------------------------------------------- intake

    def _jql(self, statuses: str) -> str:
        return (
            f'project = {self.project} AND status in ({statuses}) AND issuetype in (Task, Story, Bug) '
            f"AND parent is not EMPTY ORDER BY priority DESC, rank ASC"
        )

    def _issues(self, statuses: str) -> list[dict[str, Any]]:
        res = self._tool("atlassian", "jira_search", {
            "jql": self._jql(statuses), "fields": "summary,status,description,parent,issuetype", "limit": 25,
        })
        issues = res.get("issues", []) if isinstance(res, dict) else []
        return [i for i in issues if i.get("key") and i["key"] not in self.exclude_keys]

    def _intake(self) -> None:
        """Fill free developer slots; reviews run in parallel and do not take a slot."""
        ready = [t for t in self._issues('"To Do"') if self.store.get(t["key"]) is None]
        active = self.store.list(ACTIVE_STAGES)
        developing = sum(1 for w in active if w.stage == "dev")
        started = 0
        for issue in ready:
            if developing >= self.dev_slots or len(active) + started >= self.wip_limit:
                break
            item = self._new_item(issue)
            self._transition(item.key, "In Progress")
            self._dispatch_dev(item, issue)
            self._notify(item, f"picked up **{item.key}**: {item.summary} → developer (repo `{item.repo}`)")
            developing += 1
            started += 1
        self._ready = ready[started:]
        if len(self._ready) < self.min_ready:
            self._maybe_groom()

    def _maybe_groom(self) -> None:
        if self._groom_task:
            state, _ = self._task_state("pm-orchestrator", self._groom_task)
            if state not in _TASK_DONE and state is not None:
                return  # grooming in progress
            self._groom_task = ""
        if self._clock() - self._last_groom < self.groom_interval:
            return
        self._last_groom = self._clock()
        status, resp = self._a2a(self._a2a_url("pm-orchestrator"), {
            "jsonrpc": "2.0", "id": "pipeline-groom", "method": "message/send",
            "params": {"contextId": f"groom-{int(self._last_groom)}", "action": "groom_backlog",
                       "prompt": GROOM_PROMPT.format(min_ready=self.min_ready, project=self.project),
                       "fromRole": "pipeline", "async": True},
        }, 30)
        self._groom_task = str((resp.get("result") or {}).get("id") or "") if status < 400 else ""

    def _adopt(self) -> None:
        """Take over tickets already In Progress / In Review without duplicating work."""
        for issue in self._issues('"In Progress", "In Review"'):
            if self.store.get(issue["key"]) is not None:
                continue
            item = self._new_item(issue)
            pr = self._find_pr(item)
            if pr and pr.get("merged_at"):
                self._finish(item, pr)
                continue
            if pr and pr.get("state") == "open":
                self._set_pr(item, pr)
                self._start_reviews(item)
                self._notify(item, f"adopted **{item.key}** with open PR #{item.pr_number} → reviews")
                continue
            running = self._running_dev_task(item.key)
            if running:
                item.dev_task = running
                self.store.save(item)
                self._notify(item, f"adopted **{item.key}**; developer task `{running[:8]}` already running")
                continue
            self._dispatch_dev(item, issue)
            self._notify(item, f"adopted **{item.key}** (no PR yet) → developer")

    def _new_item(self, issue: dict[str, Any]) -> WorkItem:
        key = issue["key"]
        text = f"{issue.get('summary', '')}\n{issue.get('description') or ''}"
        match = _REPO_RE.search(text)
        repo = match.group(1) if match else self.default_repo
        return self.store.save(WorkItem(
            key=key, summary=str(issue.get("summary") or "")[:200], repo=repo, branch=f"feat/{key.lower()}",
        ))

    # ----------------------------------------------------------------- stages

    def _advance(self, item: WorkItem) -> None:
        if item.stage == "dev":
            self._advance_dev(item)
        elif item.stage == "review":
            self._advance_review(item)
        elif item.stage == "merge":
            self._advance_merge(item)

    def _advance_dev(self, item: WorkItem) -> None:
        state, message = self._task_state("developer", item.dev_task)
        if state not in _TASK_DONE and state is not None:
            return
        if state == "input-required":
            self._cancel("developer", item.dev_task, "Pipeline takes over: PR and reviews run automatically.")
        pr = self._find_pr(item) or self._open_pr(item)
        if pr:
            self._set_pr(item, pr)
            self._start_reviews(item)
            return
        if item.retries < 1:
            item.retries += 1
            self.store.save(item)
            self._dispatch_dev(item, None, extra=(
                f"The previous attempt ended '{state}' without a pull request ({message[:300]}). "
                f"Push your work to {item.branch} and open the PR."
            ))
            self._notify(item, f"developer ended `{state}` without a PR; retrying once")
            return
        self._block(item, f"developer produced no pull request (last state `{state}`: {message[:300]})")

    def _advance_review(self, item: WorkItem) -> None:
        verdicts: dict[str, tuple[str, str]] = {}
        for role, attr in (("qa", "qa_task"), ("security", "sec_task")):
            state, message = self._task_state(role, getattr(item, attr))
            if state not in _TASK_DONE and state is not None:
                return  # still reviewing
            match = _VERDICT_RE.search(message or "")
            verdict = match.group(1).upper().replace(" ", "_") if match else ""
            if state != "completed" or not verdict:
                if state == "input-required":
                    self._cancel(role, getattr(item, attr), "Pipeline re-requests a verdict.")
                if item.retries < 2:
                    item.retries += 1
                    setattr(item, attr, self._dispatch_review(item, role, retry=True))
                    self.store.save(item)
                    return
                self._block(item, f"{role} gave no verdict (state `{state}`)")
                return
            verdicts[role] = (verdict, message)

        changes = {r: m for r, (v, m) in verdicts.items() if v == "REQUEST_CHANGES"}
        if not changes:
            item.stage, item.retries = "merge", 0
            self.store.save(item)
            self._notify(item, f"QA and security approved PR #{item.pr_number}")
            self._advance_merge(item)
            return
        feedback = "\n\n".join(f"[{r}] {m[-1500:]}" for r, m in changes.items())
        self._request_fixes(item, feedback, reason=f"{' and '.join(changes)} requested changes")

    def _advance_merge(self, item: WorkItem) -> None:
        if not self.auto_merge or item.repo not in self.auto_merge_repos:
            self._block(item, f"approved; auto-merge is not enabled for `{item.repo}`: merge PR #{item.pr_number} by hand")
            return
        pr = self._pr(item)
        if pr.get("merged") or pr.get("merged_at"):
            self._finish(item, pr)
            return
        if pr.get("state") == "closed":
            self._block(item, f"PR #{item.pr_number} was closed without merging")
            return
        checks = self._checks(item)
        if checks == "pending":
            return
        if checks == "failure":
            self._request_fixes(item, "CI checks on the PR are failing; fix them.", reason="CI failing")
            return
        if pr.get("mergeable") is False:
            self._request_fixes(
                item, f"The PR has merge conflicts with {self.base_branch}; rebase or merge {self.base_branch} into the branch.",
                reason="merge conflict",
            )
            return
        self._tool("github", "merge_pull_request", {
            **self._owner_repo(item), "pull_number": item.pr_number, "merge_method": "squash",
            "commit_title": f"{item.key}: {item.summary} (#{item.pr_number})"[:200],
        })
        self._finish(item, pr)

    def _request_fixes(self, item: WorkItem, feedback: str, *, reason: str) -> None:
        if item.rounds >= self.max_rounds:
            self._block(item, f"{reason} after {item.rounds} fix rounds")
            return
        item.rounds += 1
        item.stage, item.retries = "dev", 0
        self.store.save(item)
        self._transition(item.key, "In Progress")
        item.dev_task = self._send("developer", "fix_review", item, (
            f"Address review feedback on PR {item.pr_url} for Jira {item.key} "
            f"(round {item.rounds}/{self.max_rounds}). Push fixes to branch {item.branch} so they land "
            f"in the same PR; do not open a new PR, move the ticket or hand off: the pipeline re-reviews "
            f"and merges.\n\nFeedback:\n{feedback[:3500]}\n\nFinish with a summary of what you changed."
        ))
        self.store.save(item)
        self._notify(item, f"{reason} → developer fix round {item.rounds}/{self.max_rounds}")

    def _finish(self, item: WorkItem, pr: dict[str, Any]) -> None:
        item.pr_number = item.pr_number or pr.get("number")
        item.pr_url = item.pr_url or str(pr.get("html_url") or "")
        item.stage = "done"
        self.store.save(item)
        self._transition(item.key, "Done")
        self._jira_comment(item.key, f"Merged by the AI factory pipeline: {item.pr_url}")
        self._notify(item, f"merged PR #{item.pr_number} into `{self.base_branch}` and moved {item.key} to Done: {item.pr_url}",
                     state="completed")

    def _block(self, item: WorkItem, reason: str) -> None:
        item.stage, item.note = "blocked", reason[:500]
        self.store.save(item)
        self._jira_comment(item.key, f"AI factory pipeline needs a human: {reason}")
        self._notify(item, f"needs a human: {reason}", state="failed")

    # ----------------------------------------------------------------- dispatch

    def _dispatch_dev(self, item: WorkItem, issue: dict[str, Any] | None, extra: str = "") -> None:
        description = str((issue or {}).get("description") or "")[:2000]
        item.stage = "dev"
        item.dev_task = self._send("developer", "implement_task", item, (
            f"Implement Jira {item.key}: {item.summary}\n\n{description}\n\n"
            f"Repository: {item.repo}. Work ONLY on branch {item.branch} (create it from "
            f"{self.base_branch} if it does not exist). Commit with push_files. Open a pull request from "
            f"{item.branch} to {self.base_branch} titled '{item.key}: <short title>' right after the first push. "
            f"Do not move the Jira ticket and do not hand off to qa or security: the factory pipeline "
            f"does that, reviews the PR and merges it. Finish with what you built and the PR URL. {extra}"
        ).strip())
        self.store.save(item)

    def _start_reviews(self, item: WorkItem) -> None:
        item.stage, item.retries = "review", 0
        self.store.save(item)
        self._transition(item.key, "In Review")
        if item.rounds == 0:
            self._jira_comment(item.key, f"Pull request: {item.pr_url}")
        item.qa_task = self._dispatch_review(item, "qa")
        item.sec_task = self._dispatch_review(item, "security")
        self.store.save(item)
        self._notify(item, f"PR #{item.pr_number} {item.pr_url} → QA and security review")

    def _dispatch_review(self, item: WorkItem, role: str, retry: bool = False) -> str:
        what = (
            "Check the acceptance criteria in the Jira ticket and run the tests in the sandbox "
            "(check them with one sandbox_get_status call)."
            if role == "qa"
            else "Review the diff (get_pull_request_files) for secrets, injection, authz, unsafe "
            "dependencies and insecure defaults."
        )
        again = "Your previous review ended without a verdict line. " if retry else ""
        return self._send(role, "verify_pr" if role == "qa" else "security_review", item, (
            f"{again}Review PR {item.pr_url} (repo {item.repo}, PR #{item.pr_number}, branch {item.branch}) "
            f"for Jira {item.key}: {item.summary}. {what} Post your findings on the PR with "
            f"create_pull_request_review (event COMMENT). Do not delegate to other agents and do not "
            f"merge: the pipeline routes fixes and merges. End your final answer with exactly one line: "
            f"'VERDICT: APPROVE' or 'VERDICT: REQUEST_CHANGES' followed by the required changes. "
            f"Request changes only for real defects (failing tests, missing acceptance criteria, "
            f"security issues), not style."
        ))

    def _send(self, role: str, action: str, item: WorkItem, prompt: str) -> str:
        status, resp = self._a2a(self._a2a_url(role), {
            "jsonrpc": "2.0", "id": f"pipeline-{item.key}-{role}", "method": "message/send",
            "params": {"contextId": f"jira-{item.key}", "action": action, "prompt": prompt,
                       "fromRole": "pm-orchestrator", "async": True,
                       "artifacts": [{"type": "work_item", "jira_key": item.key, "repo": item.repo,
                                      "branch": item.branch, "pr_url": item.pr_url}]},
        }, 30)
        result = resp.get("result") or {}
        if status >= 400 or not result.get("id"):
            raise PipelineError(f"dispatch to {role} failed ({status}): {str(resp)[:200]}")
        return str(result["id"])

    # ----------------------------------------------------------------- A2A reads

    def _a2a_url(self, role: str) -> str:
        return f"{self.peer_urls.get(role, self.default_base_url)}/agents/{role}/a2a"

    def _task_state(self, role: str, task_id: str) -> tuple[str | None, str]:
        if not task_id:
            return None, "no task"
        status, resp = self._a2a(self._a2a_url(role), {
            "jsonrpc": "2.0", "id": "pipeline-get", "method": "tasks/get", "params": {"id": task_id},
        }, 15)
        if status == 404 or (resp.get("error") and status < 500):
            return None, "task not found"
        if status >= 400:
            raise PipelineError(f"{role} runtime unreachable ({status})")
        st = (resp.get("result") or {}).get("status") or {}
        return str(st.get("state") or ""), str(st.get("message") or "")

    def _cancel(self, role: str, task_id: str, reason: str) -> None:
        if task_id:
            self._a2a(self._a2a_url(role), {
                "jsonrpc": "2.0", "id": "pipeline-cancel", "method": "tasks/cancel",
                "params": {"id": task_id, "reason": reason},
            }, 15)

    def _running_dev_task(self, key: str) -> str:
        base = self.peer_urls.get("developer", self.default_base_url)
        status, resp = self._get(f"{base}/tasks?state=working&role=developer&limit=50", 15)
        for t in resp.get("tasks", []) if status < 400 else []:
            if t.get("contextId") == f"jira-{key}" or re.search(rf"\b{re.escape(key)}\b", str(t.get("summary") or "")):
                return str(t.get("id") or "")
        return ""

    # ----------------------------------------------------------------- GitHub / Jira

    def _owner_repo(self, item: WorkItem) -> dict[str, str]:
        owner, _, repo = item.repo.partition("/")
        return {"owner": owner, "repo": repo}

    def _find_pr(self, item: WorkItem) -> dict[str, Any] | None:
        if not item.repo:
            return None
        prs = self._tool("github", "list_pull_requests", {**self._owner_repo(item), "state": "all", "per_page": 50})
        best = None
        for pr in prs if isinstance(prs, list) else []:
            ref = str((pr.get("head") or {}).get("ref") or "")
            title = str(pr.get("title") or "")
            if ref == item.branch or re.search(rf"\b{re.escape(item.key)}\b", title, re.IGNORECASE) \
                    or ref.lower().startswith(f"feat/{item.key.lower()}"):
                if pr.get("state") == "open":
                    return pr
                best = best or pr
        return best if best and best.get("merged_at") else None

    def _open_pr(self, item: WorkItem) -> dict[str, Any] | None:
        try:
            pr = self._tool("github", "create_pull_request", {
                **self._owner_repo(item), "title": f"{item.key}: {item.summary}"[:200],
                "head": item.branch, "base": self.base_branch,
                "body": f"Implements Jira {item.key}. Opened by the AI factory pipeline.",
            })
        except PipelineError:
            return None
        return pr if isinstance(pr, dict) and pr.get("number") else None

    def _set_pr(self, item: WorkItem, pr: dict[str, Any]) -> None:
        item.pr_number = int(pr["number"])
        item.pr_url = str(pr.get("html_url") or "")
        item.branch = str((pr.get("head") or {}).get("ref") or item.branch)
        self.store.save(item)

    def _pr(self, item: WorkItem) -> dict[str, Any]:
        pr = self._tool("github", "get_pull_request", {**self._owner_repo(item), "pull_number": item.pr_number})
        return pr if isinstance(pr, dict) else {}

    def _checks(self, item: WorkItem) -> str:
        st = self._tool("github", "get_pull_request_status", {**self._owner_repo(item), "pull_number": item.pr_number})
        if not isinstance(st, dict) or not st.get("total_count"):
            return "success"  # repo without status checks: QA's sandbox run is the test gate
        return str(st.get("state") or "pending")

    def _transition(self, key: str, status_name: str) -> None:
        try:
            transitions = self._tool("atlassian", "jira_get_transitions", {"issue_key": key})
            for t in transitions if isinstance(transitions, list) else []:
                if str(t.get("name", "")).lower() == status_name.lower() or \
                        str(t.get("to_status", "")).lower() == status_name.lower():
                    self._tool("atlassian", "jira_transition_issue", {"issue_key": key, "transition_id": str(t["id"])})
                    return
        except PipelineError as exc:
            print(f"Jira transition {key} -> {status_name} failed: {exc}", file=sys.stderr)

    def _jira_comment(self, key: str, body: str) -> None:
        try:
            self._tool("atlassian", "jira_add_comment", {"issue_key": key, "body": body})
        except PipelineError as exc:
            print(f"Jira comment on {key} failed: {exc}", file=sys.stderr)

    def _tool(self, server: str, name: str, args: dict[str, Any]) -> Any:
        url = self.endpoints.get(server)
        if not url:
            raise PipelineError(f"MCP server '{server}' not configured")
        try:
            status, resp = self._mcp(url, {
                "jsonrpc": "2.0", "id": f"pipeline-{name}", "method": "tools/call",
                "params": {"name": name, "arguments": args},
            }, 60)
        except Exception as exc:  # noqa: BLE001
            raise PipelineError(f"{name}: {exc}") from exc
        result = resp.get("result") or {}
        text = "\n".join(c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text")
        if status >= 400 or "error" in resp or result.get("isError"):
            raise PipelineError(f"{name} failed: {text[:300] or resp.get('error')}")
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text

    # ----------------------------------------------------------------- chat

    def _notify(self, item: WorkItem, text: str, state: str | None = None) -> None:
        if self.notifier is None:
            return
        base = {"id": f"pipeline-{item.key}", "contextId": f"jira-{item.key}", "channel": self.channel,
                "display_name": "Factory Pipeline", "metadata": {"role": "pm-orchestrator", "hitl": {}}}
        if state is None:
            self.notifier({**base, "event": "progress", "progress": text})
        else:
            self.notifier({**base, "event": "status", "action": "pipeline",
                           "summary": f"{item.key}: {item.summary}",
                           "status": {"state": state, "message": text}})

    # ----------------------------------------------------------------- live board

    def _working_tasks(self) -> list[dict[str, Any]]:
        tasks: list[dict[str, Any]] = []
        for base in sorted(set(self.peer_urls.values()) | {self.default_base_url}):
            status, resp = self._get(f"{base}/tasks?state=working&limit=50", 10)
            if status < 400:
                tasks.extend(resp.get("tasks", []))
        return tasks

    def _ago(self, iso: str) -> str:
        try:
            secs = self._clock() - datetime.fromisoformat(iso).timestamp()
        except (TypeError, ValueError):
            return ""
        return f"{int(secs // 60)}m ago" if secs >= 60 else "just now"

    def _review_marks(self, item: WorkItem) -> str:
        marks = []
        for label, role, task in (("QA", "qa", item.qa_task), ("Security", "security", item.sec_task)):
            state, message = self._task_state(role, task)
            verdict = _VERDICT_RE.search(message or "")
            if state not in _TASK_DONE and state is not None:
                mark = "⏳"
            elif verdict:
                mark = "✅" if verdict.group(1).upper() == "APPROVE" else "❌"
            else:
                mark = "❔"
            marks.append(f"{label} {mark}")
        return " · ".join(marks)

    def render_board(self) -> str:
        working = self._working_tasks()
        by_role: dict[str, list[dict[str, Any]]] = {}
        for t in working:
            by_role.setdefault(str(t.get("role")), []).append(t)
        roles = sorted(set(self.peer_urls) | set(by_role))
        busy = sum(1 for r in roles if by_role.get(r))

        lines = ["#### 🏭 AI Factory · live board", "",
                 f"**Agents** · {busy}/{len(roles)} busy", "",
                 "| Agent | Status | Working on | Progress | Last step |", "|---|---|---|---|---|"]
        for role in roles:
            name = self.role_names.get(role, role)
            tasks = by_role.get(role) or []
            if not tasks:
                lines.append(f"| {name} | ⚪ idle | | | |")
                continue
            for n, t in enumerate(tasks):
                ctx = str(t.get("contextId") or "")
                ticket = ctx[5:] if ctx.startswith("jira-") else ctx
                turns = t.get("turns_used") or 0
                progress = "queued" if not turns else f"turn {turns}/{t.get('max_turns') or '?'}"
                if t.get("next_attempt_at"):
                    progress = f"retrying (attempt {int(t.get('attempts') or 0) + 1})"
                lines.append(
                    f"| {name if n == 0 else ''} | {'🟢 busy' if n == 0 else ''} | **{ticket}** "
                    f"`{t.get('action')}` | {progress} | {t.get('last_step') or ''} |"
                )

        work = self.store.list()
        active = [w for w in work if w.stage in ACTIVE_STAGES]
        developing = sum(1 for w in active if w.stage == "dev")
        lines += ["", f"**Tickets** · {len(active)} in flight · developer slots {developing}/{self.dev_slots}", "",
                  "| Ticket | Stage | PR | Updated |", "|---|---|---|---|"]
        for w in active:
            if w.stage == "dev":
                stage = "🛠️ developing" if not w.rounds else f"🛠️ fixing review (round {w.rounds}/{self.max_rounds})"
            elif w.stage == "review":
                stage = f"🔍 review · {self._review_marks(w)}"
            else:
                stage = "🔀 merging"
            pr = f"[#{w.pr_number}]({w.pr_url})" if w.pr_number else "—"
            lines.append(f"| **{w.key}** {w.summary[:60]} | {stage} | {pr} | {self._ago(w.updated_at)} |")
        if not active:
            lines.append("| — | idle: waiting for ready tickets | | |")

        blocked = [w for w in work if w.stage == "blocked"]
        done = [w for w in work if w.stage == "done"][:5]
        up_next = ", ".join(t["key"] for t in self._ready[:5])
        if not up_next:
            up_next = "none (PM is grooming the backlog)" if self._groom_task else "none"
        lines += ["", f"**Up next:** {up_next}"]
        if blocked:
            lines.append("**Blocked (needs you):** " + "; ".join(f"**{w.key}**: {w.note[:120]}" for w in blocked))
        if done:
            lines.append("**Recently merged:** " + ", ".join(
                f"[{w.key} #{w.pr_number}]({w.pr_url})" if w.pr_url else w.key for w in done))
        return "\n".join(lines)

    def _publish_board(self) -> None:
        if self.board_fn is None:
            return
        body = self.render_board()
        last_body, last_at = self._last_board
        if body == last_body and self._clock() - last_at < 300:
            return
        stamp = datetime.fromtimestamp(self._clock(), timezone.utc).strftime("%H:%M:%S UTC")
        self.board_fn(self.board_channel, f"{body}\n\n_updated {stamp}_")
        self._last_board = (body, self._clock())

    def snapshot(self) -> list[dict[str, Any]]:
        return [vars(i) for i in self.store.list()]
