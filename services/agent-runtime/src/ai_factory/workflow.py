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
EPIC_STAGES = ("research", "prd", "prd_review", "adr", "adr_review", "breakdown", "building", "docs", "acceptance")
_PAGE_URL_RE = re.compile(r"PAGE_URL\W*(https?://[^\s*`)>\]]+)")
_WIKI_URL_RE = re.compile(r"https://[\w.-]+\.atlassian\.net/wiki/[^\s*`)>\]]+")
_PAGE_ID_RE = re.compile(r"(?:page[ _-]?id|pageId=|/pages/)\W*(\d{4,})", re.IGNORECASE)
_VERDICT_RE = re.compile(r"VERDICT:\W*(APPROVE|REQUEST[_ ]CHANGES)", re.IGNORECASE)
_FOLLOW_UP_RE = re.compile(r"^\W*FOLLOW[_ -]?UP\W*:?\s*(.+)$", re.IGNORECASE | re.MULTILINE)
REVIEW_ROLES = (("qa", "qa_task"), ("security", "sec_task"))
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
    approved: str = ""   # comma-separated reviewer roles whose approval still stands
    feedback: str = ""   # JSON {role: last requested changes}
    fix_kind: str = ""   # "", "review" or "conflict"

    def approvals(self) -> set[str]:
        return {r for r in self.approved.split(",") if r}

    def set_approvals(self, roles: set[str]) -> None:
        self.approved = ",".join(sorted(roles))

    def feedback_map(self) -> dict[str, str]:
        try:
            return dict(json.loads(self.feedback or "{}"))
        except (ValueError, TypeError):
            return {}


@dataclass
class Initiative:
    key: str
    summary: str = ""
    stage: str = "prd"
    prd_url: str = ""
    adr_url: str = ""
    task_a: str = ""
    task_b: str = ""
    rounds: int = 0
    retries: int = 0
    note: str = ""
    updated_at: str = field(default_factory=_now)
    docs_url: str = ""
    release_url: str = ""
    research_url: str = ""


class PipelineStore:
    COLUMNS = (
        "key", "summary", "repo", "branch", "stage", "pr_number", "pr_url", "dev_task",
        "qa_task", "sec_task", "rounds", "retries", "note", "updated_at", "approved", "feedback", "fix_kind",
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
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS initiatives (
                    key TEXT PRIMARY KEY, summary TEXT, stage TEXT, prd_url TEXT, adr_url TEXT,
                    task_a TEXT, task_b TEXT, rounds INTEGER, retries INTEGER, note TEXT, updated_at TEXT)"""
            )
            wcols = {r[1] for r in self._conn.execute("PRAGMA table_info(work_items)")}
            for col in ("approved", "feedback", "fix_kind"):
                if col not in wcols:
                    self._conn.execute(f"ALTER TABLE work_items ADD COLUMN {col} TEXT DEFAULT ''")
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(initiatives)")}
            for col in ("docs_url", "release_url", "research_url"):
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE initiatives ADD COLUMN {col} TEXT DEFAULT ''")
            self._conn.commit()

    INIT_COLUMNS = ("key", "summary", "stage", "prd_url", "adr_url", "task_a", "task_b",
                    "rounds", "retries", "note", "updated_at", "docs_url", "release_url", "research_url")

    def get_initiative(self, key: str) -> Initiative | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {','.join(self.INIT_COLUMNS)} FROM initiatives WHERE key = ?", (key,)
            ).fetchone()
        return Initiative(*row) if row else None

    def save_initiative(self, ini: Initiative) -> Initiative:
        ini.updated_at = _now()
        with self._lock:
            self._conn.execute(
                f"INSERT OR REPLACE INTO initiatives ({','.join(self.INIT_COLUMNS)}) "
                f"VALUES ({','.join('?' * len(self.INIT_COLUMNS))})",
                [getattr(ini, c) for c in self.INIT_COLUMNS],
            )
            self._conn.commit()
        return ini

    def list_initiatives(self) -> list[Initiative]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {','.join(self.INIT_COLUMNS)} FROM initiatives ORDER BY key"
            ).fetchall()
        return [Initiative(*r) for r in rows]

    def get(self, key: str) -> WorkItem | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {','.join(self.COLUMNS)} FROM work_items WHERE key = ?", (key,)
            ).fetchone()
        return self._item(row) if row else None

    @staticmethod
    def _item(row: tuple[Any, ...]) -> WorkItem:
        item = WorkItem(*row)
        for col in ("approved", "feedback", "fix_kind"):
            if getattr(item, col) is None:
                setattr(item, col, "")
        return item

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
        return [self._item(r) for r in rows]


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
        planning: bool = True,
        human_planning_approval: bool = True,
        planning_channel: str = "product-and-adr",
        confluence_space: str = "FACTORY",
        confluence_url: str = "",
        research: bool = True,
        require_ci: bool = True,
        ci_wait_seconds: int = 900,
        outage_retry_seconds: float = 600.0,
    ) -> None:
        # No CI result is not a pass: approved PRs wait for a green status, then block if none arrives.
        self.require_ci = require_ci
        self.ci_wait_seconds = ci_wait_seconds
        self._ci_wait: dict[str, float] = {}
        self.outage_retry_seconds = outage_retry_seconds
        self._outage_park: dict[str, float] = {}
        self.confluence_url = confluence_url.rstrip("/")
        self.research = research
        self.planning = planning
        self.human_planning_approval = human_planning_approval
        self.planning_channel = planning_channel
        self.confluence_space = confluence_space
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
            if self.planning:
                try:
                    self._plan()
                except PipelineError as exc:
                    print(f"Planning step failed: {exc}", file=sys.stderr)
            self._adopt()
            self._drop_closed()
            for item in self.store.list(ACTIVE_STAGES):
                try:
                    self._advance(item)
                    fresh = self.store.get(item.key)
                    if fresh and fresh.note.startswith("waiting:"):
                        fresh.note = ""
                        self.store.save(fresh)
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
        if len(self._ready) < self.min_ready and not self.planning:
            self._maybe_groom()  # with epic planning on, tickets come from the breakdown stage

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

    def _drop_closed(self) -> None:
        """A ticket a human closed in Jira (duplicate, won't do) leaves the pipeline; its agents stop."""
        active = [i for i in self.store.list(ACTIVE_STAGES) if i.stage != "merge"]
        if not active:
            return
        res = self._tool("atlassian", "jira_search", {
            "jql": f"key in ({', '.join(i.key for i in active)})", "fields": "status", "limit": 50,
        })
        closed = {i["key"] for i in (res.get("issues", []) if isinstance(res, dict) else [])
                  if self._status(i).lower() == "done"}
        for item in active:
            if item.key not in closed:
                continue
            for role, task in (("developer", item.dev_task), ("qa", item.qa_task), ("security", item.sec_task)):
                self._cancel(role, task, f"{item.key} was closed in Jira")
            item.stage, item.note = "dropped", "closed in Jira"
            self.store.save(item)
            self._notify(item, f"{item.key} closed in Jira → removed from the pipeline, agents stopped")

    def _new_item(self, issue: dict[str, Any]) -> WorkItem:
        key = issue["key"]
        text = f"{issue.get('summary', '')}\n{issue.get('description') or ''}"
        match = _REPO_RE.search(text)
        repo = match.group(1) if match else self.default_repo
        return self.store.save(WorkItem(
            key=key, summary=str(issue.get("summary") or "")[:200], repo=repo, branch=f"feat/{key.lower()}",
        ))

    # ----------------------------------------------------------------- epic planning

    def _epics(self) -> list[dict[str, Any]]:
        res = self._tool("atlassian", "jira_search", {
            "jql": f"project = {self.project} AND issuetype = Epic AND status != Done ORDER BY priority DESC, rank ASC",
            "fields": "summary,status,description,labels", "limit": 25,
        })
        issues = res.get("issues", []) if isinstance(res, dict) else []
        return [i for i in issues if i.get("key") and i["key"] not in self.exclude_keys]

    def _children(self, epic: str) -> list[dict[str, Any]]:
        res = self._tool("atlassian", "jira_search", {
            "jql": f"parent = {epic} ORDER BY rank ASC", "fields": "summary,status", "limit": 50,
        })
        issues = res.get("issues", []) if isinstance(res, dict) else []
        return [i for i in issues if i.get("key") not in self.exclude_keys]

    @staticmethod
    def _status(issue: dict[str, Any]) -> str:
        st = issue.get("status")
        return str(st.get("name") if isinstance(st, dict) else st or "")

    def _plan(self) -> None:
        for epic in self._epics():
            ini = self.store.get_initiative(epic["key"])
            if ini is None:
                ini = self._adopt_epic(epic)
            if ini.stage in EPIC_STAGES:
                try:
                    self._advance_epic(ini, epic)
                    fresh = self.store.get_initiative(ini.key)
                    if fresh and fresh.note.startswith("waiting:"):
                        fresh.note = ""
                        self.store.save_initiative(fresh)
                except PipelineError as exc:
                    ini.note = f"waiting: {exc}"[:500]
                    self.store.save_initiative(ini)

    def _adopt_epic(self, epic: dict[str, Any]) -> Initiative:
        text = f"{epic.get('description') or ''} {' '.join(epic.get('labels') or [])}"
        labels = [str(x).lower() for x in epic.get("labels") or []]
        has_prd = any(x.startswith("prd") for x in labels) or "prd" in text.lower()
        has_adr = any(x.startswith("adr") for x in labels) or "adr-" in text.lower()
        children = self._children(epic["key"])
        if children:
            stage = "building"
        elif has_prd and has_adr:
            stage = "breakdown"
        elif has_prd:
            stage = "adr"
        elif self._research_on():
            stage = "research"
        else:
            stage = "prd"
        ini = self.store.save_initiative(Initiative(
            key=epic["key"], summary=str(epic.get("summary") or "")[:200], stage=stage,
            prd_url="existing" if has_prd else "", adr_url="existing" if has_adr else "",
        ))
        self._epic_notify(ini, f"tracking epic **{ini.key}** from stage `{stage}`")
        return ini

    def _research_on(self) -> bool:
        return self.research and (not self.role_names or "research-analyst" in self.role_names)

    def _advance_epic(self, ini: Initiative, epic: dict[str, Any]) -> None:
        stage = ini.stage
        if stage == "research":
            if not ini.task_a:
                return self._epic_dispatch(ini, "research-analyst", "research_epic", self._research_prompt(ini, epic))
            state, message, _ = self._task_full("research-analyst", ini.task_a)
            if self._running(state):
                return
            url = self._page_url(message)
            if state != "completed" or not url:
                if ini.retries < 1:
                    ini.retries += 1
                    return self._epic_dispatch(ini, "research-analyst", "research_epic", self._research_prompt(
                        ini, epic) + f"\n\nThe previous attempt ended `{state}` without PAGE_URL.")
                # Research informs the PRD but must not stall the epic.
                self._epic_next(ini, "prd", f"research ended `{state}` without a page → PRD without research")
            else:
                ini.research_url = url
                self._jira_comment(ini.key, f"Product research: {url}")
                self._epic_next(ini, "prd", f"research published: {url} → PRD")
            return self._epic_dispatch(ini, "product-manager", "write_prd", self._prd_prompt(ini, epic))
        if stage == "prd":
            if not ini.task_a:
                return self._epic_dispatch(ini, "product-manager", "write_prd", self._prd_prompt(ini, epic))
            state, message, _ = self._task_full("product-manager", ini.task_a)
            if self._running(state):
                return
            url = self._page_url(message)
            if state != "completed" or not url:
                return self._epic_retry(ini, epic, "product-manager", "write_prd", self._prd_prompt(ini, epic),
                                        f"PRD step ended `{state}` without PAGE_URL")
            ini.prd_url = url
            self._jira_comment(ini.key, f"PRD: {url}")
            self._epic_next(ini, "prd_review", f"PRD ready: {url}")
            return self._start_prd_review(ini)

        if stage == "prd_review":
            verdict, feedback = self._review_outcome("ceo", ini.task_a)
            if verdict == "pending":
                return
            if verdict == "APPROVE":
                self._epic_next(ini, "adr", "PRD approved")
                return self._epic_dispatch(ini, "cto", "write_adr", self._adr_prompt(ini))
            if verdict == "REJECTED":
                return self._epic_block(ini, f"PRD rejected: {feedback[:300]}")
            return self._revise(ini, "prd", "product-manager", "write_prd",
                                self._prd_prompt(ini, epic, feedback=feedback), "PRD changes requested")

        if stage == "adr":
            state, message, _ = self._task_full("cto", ini.task_a)
            if self._running(state):
                return
            url = self._page_url(message)
            if state != "completed" or not url:
                return self._epic_retry(ini, epic, "cto", "write_adr", self._adr_prompt(ini),
                                        f"ADR step ended `{state}` without PAGE_URL")
            ini.adr_url = url
            self._jira_comment(ini.key, f"ADR: {url}")
            self._epic_next(ini, "adr_review", f"ADR ready: {url}")
            return self._start_adr_review(ini)

        if stage == "adr_review":
            outcomes = [self._review_outcome("security", ini.task_a)]
            if ini.task_b:
                outcomes.append(self._review_outcome("cto", ini.task_b))
            if any(v == "pending" for v, _ in outcomes):
                return
            if any(v == "REJECTED" for v, _ in outcomes):
                return self._epic_block(ini, "ADR rejected: " + " ".join(f for _, f in outcomes)[:300])
            if all(v == "APPROVE" for v, _ in outcomes):
                self._epic_next(ini, "breakdown", "ADR approved (threat model passed)")
                return self._epic_dispatch(ini, "pm-orchestrator", "breakdown_epic", self._breakdown_prompt(ini))
            feedback = "\n\n".join(f for v, f in outcomes if v != "APPROVE")
            return self._revise(ini, "adr", "cto", "write_adr", self._adr_prompt(ini, feedback=feedback),
                                "ADR changes requested")

        if stage == "breakdown":
            if not ini.task_a:
                return self._epic_dispatch(ini, "pm-orchestrator", "breakdown_epic", self._breakdown_prompt(ini))
            state, message, _ = self._task_full("pm-orchestrator", ini.task_a)
            if self._running(state):
                return
            children = self._children(ini.key)
            if not children:
                return self._epic_retry(ini, epic, "pm-orchestrator", "breakdown_epic", self._breakdown_prompt(ini),
                                        f"breakdown ended `{state}` without tickets")
            self._transition(ini.key, "In Progress")
            self._epic_next(ini, "building", f"{len(children)} tickets created: "
                            + ", ".join(c["key"] for c in children[:8]))
            return

        if stage == "building":
            children = self._children(ini.key)
            if children and all(self._status(c).lower() == "done" for c in children):
                self._epic_next(ini, "docs", f"all {len(children)} tickets done → technical documentation")
                return self._epic_dispatch(ini, "cto", "write_docs", self._docs_prompt(ini, children))
            return

        if stage == "docs":
            state, message, _ = self._task_full("cto", ini.task_a)
            if self._running(state):
                return
            url = self._page_url(message)
            if state != "completed" or not url:
                return self._epic_retry(ini, epic, "cto", "write_docs",
                                        self._docs_prompt(ini, self._children(ini.key)),
                                        f"docs step ended `{state}` without PAGE_URL")
            ini.docs_url = url
            self._jira_comment(ini.key, f"Technical documentation: {url}")
            children = self._children(ini.key)
            self._epic_next(ini, "acceptance", f"technical docs published: {url} → acceptance check")
            return self._epic_dispatch(ini, "product-manager", "accept_epic", self._acceptance_prompt(ini, children))

        if stage == "acceptance":
            verdict, feedback = self._review_outcome("product-manager", ini.task_a)
            if verdict == "pending":
                return
            if verdict == "APPROVE":
                ini.stage = "done"
                _, message, _ = self._task_full("product-manager", ini.task_a)
                ini.release_url = self._page_url(message)
                self.store.save_initiative(ini)
                self._transition(ini.key, "Done")
                self._jira_comment(ini.key, "Accepted against the PRD and closed by the AI factory pipeline.")
                docs = " · ".join(f"[{n}]({u})" for n, u in (("Research", ini.research_url),
                                  ("PRD", ini.prd_url), ("ADR", ini.adr_url),
                                  ("Docs", ini.docs_url), ("Release notes", ini.release_url)) if u.startswith("http"))
                self._epic_notify(ini, f"epic **{ini.key}** {ini.summary} shipped and accepted. {docs}",
                                  state="completed")
                return
            if ini.rounds >= self.max_rounds:
                return self._epic_block(ini, f"acceptance still failing after {ini.rounds} rounds: {feedback[:300]}")
            ini.rounds += 1
            ini.stage, ini.task_a = "building", ""
            self.store.save_initiative(ini)
            self._epic_notify(ini, f"acceptance found gaps → follow-up tickets (round {ini.rounds}): {feedback[:200]}")
            return

    # --- planning helpers

    @staticmethod
    def _running(state: str | None) -> bool:
        return state is not None and state not in _TASK_DONE

    def _page_url(self, message: str) -> str:
        text = message or ""
        m = _PAGE_URL_RE.search(text) or _WIKI_URL_RE.search(text)
        if m:
            return (m.group(1) if m.groups() else m.group(0)).rstrip(").,*`")
        page = _PAGE_ID_RE.search(text)
        if page and self.confluence_url:
            return f"{self.confluence_url}/spaces/{self.confluence_space}/pages/{page.group(1)}"
        return ""

    def _review_outcome(self, role: str, task_id: str) -> tuple[str, str]:
        """APPROVE / REQUEST_CHANGES / REJECTED / pending. A human gate decision wins over the agent."""
        state, message, hitl = self._task_full(role, task_id)
        decision = str(hitl.get("decision") or "")
        if state in ("canceled", "rejected") and decision == "reject":
            return "REJECTED", str(hitl.get("feedback") or message)
        if self._running(state) or state == "input-required":
            return "pending", ""
        if decision == "approve":
            return "APPROVE", message
        if decision == "request_changes":
            return "REQUEST_CHANGES", str(hitl.get("feedback") or message)
        verdict = _VERDICT_RE.search(message or "")
        if state == "completed" and verdict:
            return verdict.group(1).upper().replace(" ", "_"), message[-2000:]
        return "REQUEST_CHANGES", f"(review ended `{state}` without a verdict) {message[-500:]}"

    def _start_prd_review(self, ini: Initiative) -> None:
        action = "approve_prd" if self.human_planning_approval else "review_prd"
        self._epic_dispatch(ini, "ceo", action, (
            f"Review the PRD {ini.prd_url} for epic {ini.key}: {ini.summary}. Check it fits the roadmap, the MVP "
            f"scope is small and the acceptance criteria are testable. Do not delegate. End with exactly one "
            f"line: 'VERDICT: APPROVE' or 'VERDICT: REQUEST_CHANGES' followed by the required changes."
        ))

    def _start_adr_review(self, ini: Initiative) -> None:
        ini.task_a = self._send_epic("security", "threat_model_adr", ini, (
            f"Threat-model the ADR {ini.adr_url} (PRD {ini.prd_url}) for epic {ini.key}: {ini.summary}. Check "
            f"authn/authz, secrets handling, data exposure and dependencies. Post findings as a comment on the "
            f"Confluence page or on {ini.key}. Do not delegate. End with exactly one line: 'VERDICT: APPROVE' or "
            f"'VERDICT: REQUEST_CHANGES' followed by the required changes."
        ))
        ini.task_b = ""
        if self.human_planning_approval:
            ini.task_b = self._send_epic("cto", "approve_adr", ini, (
                f"Human approval of ADR {ini.adr_url} for epic {ini.key}: {ini.summary}. After approval, confirm "
                f"the ADR is final in one sentence and end with 'VERDICT: APPROVE'."
            ))
        self.store.save_initiative(ini)

    def _research_prompt(self, ini: Initiative, epic: dict[str, Any]) -> str:
        return (
            f"Do the product research for Jira epic {ini.key}: {ini.summary}\n\n"
            f"{str(epic.get('description') or '')[:2000]}\n\n"
            f"Budget: at most 10 web_search and 8 web_fetch calls, then write; publish the page by turn 20 at the "
            f"latest (pass the whole page body inline in `content`). "
            f"Use web_search (several focused queries) and web_fetch to read the best sources. Cover: the problem "
            f"and who has it, market size and trends, 3-6 existing competitors or alternatives (what they do, "
            f"pricing, gaps), data sources and APIs the product could use (with access terms and cost), legal or "
            f"compliance constraints, risks, and 3-5 concrete recommendations for the MVP scope. Cite every fact "
            f"with its source URL; mark estimates as estimates. Publish one page in Confluence space "
            f"{self.confluence_space} under a parent page 'Product Research' (create it if missing), titled "
            f"'{ini.key}: <topic> - research'. Do not delegate: the pipeline hands it to the Product Manager. "
            f"End your final answer with the line 'PAGE_URL: <url of the page>'."
        )

    def _prd_prompt(self, ini: Initiative, epic: dict[str, Any], feedback: str = "") -> str:
        revise = f"Revise the existing PRD {ini.prd_url} with this feedback:\n{feedback[:2500]}\n\n" if feedback else ""
        research = (f"Base it on the product research {ini.research_url} (read it with confluence_get_page) and "
                    f"link it from the PRD.\n\n" if ini.research_url.startswith("http") else "")
        return (
            f"{revise}{research}Write the PRD for Jira epic {ini.key}: {ini.summary}\n\n{str(epic.get('description') or '')[:2000]}\n\n"
            f"Publish it in Confluence space {self.confluence_space} under 'Product Requirements (PRDs)': problem, "
            f"target users, MVP scope, non-goals, testable acceptance criteria and the target GitHub repository "
            f"(subzone/<repo>, new or existing). Do not delegate: the pipeline routes approval and architecture. "
            f"End your final answer with the line 'PAGE_URL: <url of the PRD page>'."
        )

    def _adr_prompt(self, ini: Initiative, feedback: str = "") -> str:
        revise = f"Revise the existing ADR {ini.adr_url} with this feedback:\n{feedback[:2500]}\n\n" if feedback else ""
        return (
            f"{revise}Write the ADR for epic {ini.key}: {ini.summary}, based on the PRD {ini.prd_url}. Publish it in "
            f"Confluence space {self.confluence_space} under 'Architecture Decisions (ADRs)': architecture, tech "
            f"stack, data model, API contracts, repository layout and trade-offs. Do not delegate: the pipeline "
            f"routes the threat model, approval and ticket breakdown. End your final answer with the line "
            f"'PAGE_URL: <url of the ADR page>'."
        )

    def _breakdown_prompt(self, ini: Initiative) -> str:
        return (
            f"Break epic {ini.key}: {ini.summary} into 3-6 right-sized Jira tasks in project {self.project}, using "
            f"the PRD {ini.prd_url} and ADR {ini.adr_url}. Each task: issue type Task, parent {ini.key}, status To Do, "
            f"testable acceptance criteria, and the target repository written as subzone/<repo> in the description. "
            f"Order them by dependency using priority (foundations first). Check existing children of {ini.key} and "
            f"never duplicate them. Do NOT dispatch developers or move tickets: the pipeline does that. "
            f"Finish with the list of keys you created."
        )

    def _docs_prompt(self, ini: Initiative, children: list[dict[str, Any]]) -> str:
        keys = ", ".join(c["key"] for c in children)
        return (
            f"Write the as-built technical documentation for epic {ini.key}: {ini.summary} (tickets {keys}; PRD "
            f"{ini.prd_url}; ADR {ini.adr_url}). Read the merged code in the target repository. Publish one page in "
            f"Confluence space {self.confluence_space} under a parent page 'Technical Documentation' (create the "
            f"parent if missing), titled '{ini.key}: <system name> - technical documentation': architecture as built "
            f"(and any deviation from the ADR), components and data model, API reference, configuration, how to run "
            f"and test locally, operations notes, and links to the merged PRs. Do not delegate. End your final answer "
            f"with the line 'PAGE_URL: <url of the page>'."
        )

    def _acceptance_prompt(self, ini: Initiative, children: list[dict[str, Any]]) -> str:
        keys = ", ".join(c["key"] for c in children)
        return (
            f"Acceptance check for epic {ini.key}: {ini.summary}. All tickets are done ({keys}). Compare what was "
            f"delivered (merged PRs linked on the tickets, technical docs {ini.docs_url}) with the acceptance "
            f"criteria in the PRD {ini.prd_url}. If something is missing, create follow-up To Do tasks under "
            f"{ini.key} (with acceptance criteria and subzone/<repo>) and answer 'VERDICT: REQUEST_CHANGES' with the "
            f"gaps. If it is complete, publish a release-notes page in Confluence space {self.confluence_space} under "
            f"a parent page 'Release Notes' (create it if missing): what shipped, for whom, how to use it, known "
            f"limits, links to PRD, ADR, docs and PRs. Then add the line 'PAGE_URL: <url of the release notes>' and "
            f"answer 'VERDICT: APPROVE'. Do not delegate."
        )

    def _epic_dispatch(self, ini: Initiative, role: str, action: str, prompt: str) -> None:
        ini.task_a, ini.task_b = self._send_epic(role, action, ini, prompt), ""
        self.store.save_initiative(ini)
        self._epic_notify(ini, f"`{ini.stage}` → **{self.role_names.get(role, role)}** `{action}`")

    def _send_epic(self, role: str, action: str, ini: Initiative, prompt: str) -> str:
        status, resp = self._a2a(self._a2a_url(role), {
            "jsonrpc": "2.0", "id": f"pipeline-{ini.key}-{role}", "method": "message/send",
            "params": {"contextId": f"jira-{ini.key}", "action": action, "prompt": prompt,
                       "fromRole": "pipeline", "async": True,
                       "artifacts": [{"type": "epic", "jira_key": ini.key, "research": ini.research_url,
                                      "prd": ini.prd_url, "adr": ini.adr_url}]},
        }, 30)
        result = resp.get("result") or {}
        if status >= 400 or not result.get("id"):
            raise PipelineError(f"dispatch to {role} failed ({status}): {str(resp)[:200]}")
        return str(result["id"])

    def _epic_retry(self, ini: Initiative, epic: dict[str, Any], role: str, action: str, prompt: str, why: str) -> None:
        if ini.retries >= 1:
            return self._epic_block(ini, why)
        ini.retries += 1
        self._epic_dispatch(ini, role, action, f"{prompt}\n\nThe previous attempt failed: {why}.")

    def _revise(self, ini: Initiative, stage: str, role: str, action: str, prompt: str, why: str) -> None:
        if ini.rounds >= self.max_rounds:
            return self._epic_block(ini, f"{why} after {ini.rounds} revisions")
        ini.rounds += 1
        ini.stage, ini.retries = stage, 0
        self._epic_dispatch(ini, role, action, prompt)
        self._epic_notify(ini, f"{why} → revision {ini.rounds}/{self.max_rounds}")

    def _epic_next(self, ini: Initiative, stage: str, text: str) -> None:
        ini.stage, ini.retries, ini.task_a, ini.task_b = stage, 0, "", ""
        if stage in ("adr", "breakdown", "building"):
            ini.rounds = 0
        self.store.save_initiative(ini)
        self._epic_notify(ini, text)

    def _epic_block(self, ini: Initiative, reason: str) -> None:
        ini.stage, ini.note = "blocked", reason[:500]
        self.store.save_initiative(ini)
        self._jira_comment(ini.key, f"AI factory pipeline needs a human: {reason}")
        self._epic_notify(ini, f"epic needs a human: {reason}", state="failed")

    def _epic_notify(self, ini: Initiative, text: str, state: str | None = None) -> None:
        self._notify(WorkItem(key=ini.key, summary=ini.summary), text, state=state, channel=self.planning_channel)

    def _task_full(self, role: str, task_id: str) -> tuple[str | None, str, dict[str, Any]]:
        if not task_id:
            return None, "no task", {}
        status, resp = self._a2a(self._a2a_url(role), {
            "jsonrpc": "2.0", "id": "pipeline-get", "method": "tasks/get", "params": {"id": task_id},
        }, 15)
        if status == 404 or (resp.get("error") and status < 500):
            return None, "task not found", {}
        if status >= 400:
            raise PipelineError(f"{role} runtime unreachable ({status})")
        result = resp.get("result") or {}
        st = result.get("status") or {}
        hitl = (result.get("metadata") or {}).get("hitl") or {}
        state, message = str(st.get("state") or ""), str(st.get("message") or "")
        if self._outage(state, message):
            return self._retry_later(role, task_id, message), message, hitl
        return state, message, hitl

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
            if item.fix_kind == "conflict":
                # Resolving conflicts changed code: QA re-runs the tests; security's approval stands.
                item.set_approvals(item.approvals() - {"qa"})
            item.fix_kind = ""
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
        pending = [(r, a) for r, a in REVIEW_ROLES if r not in item.approvals()]
        results: dict[str, tuple[str, str]] = {}
        for role, attr in pending:
            state, message = self._task_state(role, getattr(item, attr))
            if self._running(state):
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
                self._block(item, f"{role} gave no verdict (state `{state}`: {(message or '')[:200]})")
                return
            results[role] = (verdict, message)

        feedback = item.feedback_map()
        approvals = item.approvals()
        for role, (verdict, message) in results.items():
            self._file_follow_ups(item, role, message)
            if verdict == "APPROVE":
                approvals.add(role)
                feedback.pop(role, None)
            else:
                feedback[role] = message[-1500:]
        item.set_approvals(approvals)
        item.feedback = json.dumps(feedback)
        self.store.save(item)

        changes = {r: m for r, (v, m) in results.items() if v == "REQUEST_CHANGES"}
        if not changes:
            item.stage, item.retries = "merge", 0
            self.store.save(item)
            self._notify(item, f"QA and security approved PR #{item.pr_number} → conflict check and merge")
            self._advance_merge(item)
            return
        text = "\n\n".join(f"[{r}] {m[-1500:]}" for r, m in changes.items())
        self._request_fixes(item, text, reason=f"{' and '.join(changes)} requested changes")

    def _file_follow_ups(self, item: WorkItem, role: str, message: str) -> None:
        """Non-blocking findings become low-priority Jira tasks under the same epic."""
        items = [m.strip() for m in _FOLLOW_UP_RE.findall(message or "") if m.strip()][:3]
        if not items:
            return
        epic = ""
        try:
            issue = self._tool("atlassian", "jira_get_issue", {"issue_key": item.key, "fields": "parent"})
            parent = issue.get("parent") if isinstance(issue, dict) else None
            epic = str(parent.get("key") if isinstance(parent, dict) else parent or "")
        except PipelineError:
            pass
        created = []
        for text in items:
            fields: dict[str, Any] = {"labels": ["follow-up"], "priority": {"name": "Low"}}
            if epic:
                fields["parent"] = epic  # mcp-atlassian wants the key string
            try:
                res = self._tool("atlassian", "jira_create_issue", {
                    "project_key": self.project, "issue_type": "Task",
                    "summary": f"Follow-up from {item.key} ({role}): {text}"[:200],
                    "description": f"Non-blocking finding from the {role} review of {item.pr_url}:\n\n{text}\n\n"
                                   f"Target repository: {item.repo}",
                    "additional_fields": json.dumps(fields),
                })
                key = (res.get("issue") or res).get("key") if isinstance(res, dict) else None
                if key:
                    created.append(str(key))
            except PipelineError as exc:
                print(f"Follow-up ticket for {item.key} failed: {exc}", file=sys.stderr)
        if created:
            self._notify(item, f"{role} filed non-blocking follow-ups: {', '.join(created)}")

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
        # Conflict check: bring the branch up to date with the base branch first, so CI is judged on
        # the code that would actually land.
        try:
            self._tool("github", "update_pull_request_branch", {**self._owner_repo(item), "pull_number": item.pr_number})
            self._ci_wait.pop(item.key, None)
            self._notify(item, f"PR #{item.pr_number} updated with latest `{self.base_branch}`; waiting for CI")
            return  # CI re-runs on the new head
        except PipelineError as exc:
            text = str(exc).lower()
            if "conflict" in text:
                self._resolve_conflicts(item, str(exc))
                return
            # "no new commits" / already up to date: nothing to update, go ahead.
        checks, detail = self._checks(item)
        if checks == "missing":
            first = self._ci_wait.setdefault(item.key, self._clock())
            if self._clock() - first < self.ci_wait_seconds:
                return
            self._ci_wait.pop(item.key, None)
            self._block(item, f"no CI result on PR #{item.pr_number} after {self.ci_wait_seconds // 60} min: the "
                              f"repository needs a CI workflow that reports a commit status")
            return
        if checks == "pending":
            return
        self._ci_wait.pop(item.key, None)
        if checks == "failure":
            self._request_fixes(item, (
                f"CI is failing on PR #{item.pr_number}: {detail}\n"
                f"Open the CI run, find the failing tests or steps, fix the code (not the tests, unless a test is "
                f"wrong) and push to {item.branch}. Run the same commands as CI before pushing."
            ), reason="CI failing")
            return
        try:
            self._tool("github", "merge_pull_request", {
                **self._owner_repo(item), "pull_number": item.pr_number, "merge_method": "squash",
                "commit_title": f"{item.key}: {item.summary} (#{item.pr_number})"[:200],
            })
        except PipelineError as exc:
            text = str(exc).lower()
            if "not mergeable" in text or "conflict" in text:
                self._resolve_conflicts(item, str(exc))
                return
            raise
        self._finish(item, pr)

    def _resolve_conflicts(self, item: WorkItem, detail: str) -> None:
        if item.retries >= 2:
            self._block(item, f"PR #{item.pr_number} still conflicts with {self.base_branch} after 2 resolution attempts")
            return
        item.retries += 1
        item.stage, item.fix_kind = "dev", "conflict"
        self.store.save(item)
        item.dev_task = self._send("developer", "resolve_conflicts", item, (
            f"PR {item.pr_url} for Jira {item.key} has merge conflicts with {self.base_branch} ({detail[:200]}). "
            f"Merge {self.base_branch} into branch {item.branch}, resolve every conflict so both the existing code "
            f"and this ticket's changes keep working, run the tests in the sandbox, and push to {item.branch}. "
            f"Do not open a new PR, move the ticket or hand off: the pipeline re-tests and merges. "
            f"Finish with the files you resolved."
        ))
        self.store.save(item)
        self._notify(item, f"PR #{item.pr_number} conflicts with `{self.base_branch}` → developer resolving "
                           f"(attempt {item.retries}/2)")

    def _request_fixes(self, item: WorkItem, feedback: str, *, reason: str) -> None:
        if item.rounds >= self.max_rounds:
            self._block(item, f"{reason} after {item.rounds} fix rounds")
            return
        item.rounds += 1
        item.stage, item.retries, item.fix_kind = "dev", 0, "review"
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
            f"Keep the repository README and docs/ current with what you build (setup, usage, API). "
            f"Do not move the Jira ticket and do not hand off to qa or security: the factory pipeline "
            f"does that, reviews the PR and merges it. Finish with what you built and the PR URL. {extra}"
        ).strip())
        self.store.save(item)

    def _start_reviews(self, item: WorkItem) -> None:
        if self._conflicting(item):
            # GitHub runs no pull_request CI on a conflicting PR, so QA would never see a test result.
            self._resolve_conflicts(item, "GitHub reports merge conflicts, so CI cannot run on this PR")
            return
        item.stage, item.retries = "review", 0
        self.store.save(item)
        self._transition(item.key, "In Review")
        if item.rounds == 0:
            self._jira_comment(item.key, f"Pull request: {item.pr_url}")
        approved = item.approvals()
        reviewers = [r for r, _ in REVIEW_ROLES if r not in approved]
        if not reviewers:
            item.stage = "merge"
            self.store.save(item)
            return
        for role, attr in REVIEW_ROLES:
            if role in reviewers:
                setattr(item, attr, self._dispatch_review(item, role))
        self.store.save(item)
        names = " and ".join("QA" if r == "qa" else "security" for r in reviewers)
        kept = f" ({', '.join(sorted(approved))} approval kept)" if approved else ""
        self._notify(item, f"PR #{item.pr_number} {item.pr_url} → {names} review{kept}")

    def _dispatch_review(self, item: WorkItem, role: str, retry: bool = False) -> str:
        what = (
            "Check this ticket's acceptance criteria. Test evidence is the CI result on the PR "
            "(get_pull_request_status, context 'ci/tests'; it may take a few minutes after a push): failing CI is "
            "BLOCKING, quote the failing tests. You may also run tests in the sandbox (one sandbox_get_status call). "
            "Never approve on reading alone: if CI is still pending say so in the verdict, and if neither CI nor "
            "the sandbox could run the tests, answer REQUEST_CHANGES with 'tests not run'."
            if role == "qa"
            else "Review the diff (get_pull_request_files) for secrets, injection, broken authz and unsafe "
            "dependencies introduced by this PR."
        )
        previous = item.feedback_map().get(role, "")
        scope = (
            f"This is a RE-REVIEW after fixes. Check ONLY whether your earlier requested changes were addressed:\n"
            f"{previous[-1200:]}\nDo not raise new blocking issues unless the fix introduced them. "
            if previous else ""
        )
        again = "Your previous review ended without a verdict line. " if retry else ""
        return self._send(role, "verify_pr" if role == "qa" else "security_review", item, (
            f"{again}{scope}Review PR {item.pr_url} (repo {item.repo}, PR #{item.pr_number}, branch {item.branch}) "
            f"for Jira {item.key}: {item.summary}. {what} Post your findings on the PR with "
            f"create_pull_request_review (event COMMENT). Do not delegate and do not merge.\n\n"
            f"Verdict policy: REQUEST_CHANGES only for BLOCKING problems: failing tests, an acceptance criterion "
            f"of THIS ticket not met, or a critical/high security vulnerability this PR introduces (secret in code, "
            f"injection, auth bypass of an existing protection, RCE). Everything else (hardening, missing features "
            f"that other tickets cover, style, nice-to-have tests, medium/low findings) is NOT blocking: APPROVE and "
            f"list each as its own line 'FOLLOW_UP: <one-line task>' (max 3); the pipeline files them as Jira tasks.\n"
            f"End your final answer with exactly one line: 'VERDICT: APPROVE' or 'VERDICT: REQUEST_CHANGES' "
            f"followed by the blocking changes."
        ))

    def _send(self, role: str, action: str, item: WorkItem, prompt: str) -> str:
        status, resp = self._a2a(self._a2a_url(role), {
            "jsonrpc": "2.0", "id": f"pipeline-{item.key}-{role}", "method": "message/send",
            "params": {"contextId": f"jira-{item.key}", "action": action, "prompt": prompt,
                       "fromRole": "pipeline", "async": True,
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
        state, message = str(st.get("state") or ""), str(st.get("message") or "")
        if self._outage(state, message):
            return self._retry_later(role, task_id, message), message
        return state, message

    _OUTAGE_MARKERS = ("LiteLLM request failed", "LLM temporarily unavailable", "No deployments available")

    @classmethod
    def _outage(cls, state: str, message: str) -> bool:
        """The task failed because the model provider was down, not because of the work itself."""
        return state == "failed" and any(m in message for m in cls._OUTAGE_MARKERS)

    def _retry_later(self, role: str, task_id: str, message: str) -> str:
        """Outage failures do not count as outcomes: wait, then send the same task back to work.

        Returns the state callers should see: always "working", so every stage simply keeps waiting.
        """
        now = self._clock()
        due = self._outage_park.setdefault(task_id, now + self.outage_retry_seconds)
        if now < due:
            return "working"
        self._outage_park.pop(task_id, None)
        status, resp = self._a2a(self._a2a_url(role), {
            "jsonrpc": "2.0", "id": "pipeline-retry", "method": "tasks/retry",
            "params": {"id": task_id, "reason": "Model provider was unavailable; the pipeline retries this task."},
        }, 15)
        if status >= 400:
            print(f"Retry of {role} task {task_id} failed ({status}): {str(resp)[:200]}", file=sys.stderr)
        return "working"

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

    def _conflicting(self, item: WorkItem) -> bool:
        """True when the PR cannot merge cleanly into the base branch.

        The GitHub MCP returns a minimal PR without `mergeable`, so ask GitHub to update the branch: a clean
        PR gets the latest base (and a fresh CI run), a conflicting one answers with a conflict error.
        """
        if not item.pr_number:
            return False
        try:
            self._tool("github", "update_pull_request_branch", {**self._owner_repo(item), "pull_number": item.pr_number})
        except PipelineError as exc:
            return "conflict" in str(exc).lower()
        return False

    def _checks(self, item: WorkItem) -> tuple[str, str]:
        """CI state of the PR head: success, pending, failure or missing (nothing reported)."""
        st = self._tool("github", "get_pull_request_status", {**self._owner_repo(item), "pull_number": item.pr_number})
        statuses = st.get("statuses") if isinstance(st, dict) else None
        if not isinstance(st, dict) or not st.get("total_count"):
            return ("missing" if self.require_ci else "success"), ""
        failing = [x for x in statuses or [] if str(x.get("state")) in ("failure", "error")]
        detail = "; ".join(f"{x.get('context')}: {x.get('description') or x.get('state')} ({x.get('target_url') or ''})"
                           for x in failing)[:800]
        state = str(st.get("state") or "pending")
        return ("failure" if state == "error" else state), detail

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

    def _notify(self, item: WorkItem, text: str, state: str | None = None, channel: str | None = None) -> None:
        if self.notifier is None:
            return
        base = {"id": f"pipeline-{item.key}", "contextId": f"jira-{item.key}", "channel": channel or self.channel,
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
            if role in item.approvals():
                marks.append(f"{label} ✅")
                continue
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
            if w.stage == "dev" and w.fix_kind == "conflict":
                stage = "🔧 resolving merge conflicts"
            elif w.stage == "dev":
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
        inits = [i for i in self.store.list_initiatives() if i.stage != "done"]
        if inits:
            labels = {"research": "🔎 research (Research Analyst)", "prd": "📝 PRD (Product Manager)", "prd_review": "✋ PRD approval",
                      "adr": "🏗️ ADR (CTO)", "adr_review": "✋ ADR approval + threat model (Security)",
                      "breakdown": "🧩 tickets (PM Orchestrator)", "building": "🛠️ building",
                      "docs": "📚 technical docs (CTO)",
                      "acceptance": "🔎 acceptance (Product Manager)", "blocked": "⛔ blocked"}
            lines += ["", "**Epics**", "", "| Epic | Stage | Docs |", "|---|---|---|"]
            for i in inits:
                docs = " · ".join(f"[{n}]({u})" for n, u in (("Research", i.research_url), ("PRD", i.prd_url),
                                  ("ADR", i.adr_url), ("Docs", i.docs_url)) if u.startswith("http"))
                note = f" — {i.note[:80]}" if i.stage == "blocked" else ""
                lines.append(f"| **{i.key}** {i.summary[:50]} | {labels.get(i.stage, i.stage)}{note} | {docs} |")
        lines += ["", f"**Up next:** {up_next}"]
        if blocked:
            lines.append("**Blocked (needs you):** " + "; ".join(f"**{w.key}**: {w.note[:120]}" for w in blocked))
        if done:
            lines.append("**Recently merged:** " + ", ".join(
                f"[{w.key} #{w.pr_number}]({w.pr_url})" if w.pr_url else w.key for w in done))
        lines += ["", "_Flow: Epic → research (Research Analyst) → PRD (Product Manager) → your approval → ADR (CTO) + threat model (Security) → "
                      "your approval → tickets (PM Orchestrator) → Developer → QA + Security review → auto-merge → "
                      "technical docs (CTO) → acceptance + release notes (Product Manager) → Epic done_"]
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

    UNBLOCK_EPIC_STAGES = ("prd_review", "adr_review", "building")

    def unblock(self, key: str, stage: str = "") -> dict[str, Any]:
        """A human sends a blocked ticket or epic back into the pipeline with fresh round counters.

        Work item with a PR: full re-review (kept approvals stay; conflicts go to the developer first).
        Work item without a PR: back to the developer. Epic: restart a review stage (inferred from the
        block reason, or given as `stage`).
        """
        if not self._tick_lock.acquire(timeout=120):
            raise PipelineError("pipeline is busy; try again")
        try:
            item = self.store.get(key)
            if item is not None:
                if item.stage != "blocked":
                    raise PipelineError(f"{key} is not blocked (stage {item.stage})")
                reason = item.note
                item.rounds, item.retries, item.note, item.fix_kind = 0, 0, "", ""
                item.feedback = "{}"
                self.store.save(item)
                if item.pr_number:
                    self._start_reviews(item)
                else:
                    self._dispatch_dev(item, None)
                self._notify(item, f"unblocked by a human (was: {reason[:150]}) → {item.stage}")
                return {"key": key, "stage": item.stage}
            ini = self.store.get_initiative(key)
            if ini is None:
                raise PipelineError(f"{key} is not in the pipeline")
            if ini.stage != "blocked":
                raise PipelineError(f"{key} is not blocked (stage {ini.stage})")
            target = stage or ("adr_review" if "ADR" in ini.note else "prd_review" if "PRD" in ini.note else "")
            if target not in self.UNBLOCK_EPIC_STAGES:
                raise PipelineError(f"say which stage to restart {key} at: one of {', '.join(self.UNBLOCK_EPIC_STAGES)}")
            reason = ini.note
            ini.stage, ini.rounds, ini.retries, ini.note, ini.task_a, ini.task_b = target, 0, 0, "", "", ""
            self.store.save_initiative(ini)
            if target == "prd_review":
                self._start_prd_review(ini)
            elif target == "adr_review":
                self._start_adr_review(ini)
            self._epic_notify(ini, f"unblocked by a human (was: {reason[:150]}) → {target}")
            return {"key": key, "stage": target}
        finally:
            self._tick_lock.release()

    def snapshot(self) -> list[dict[str, Any]]:
        return [vars(i) for i in self.store.list()]
