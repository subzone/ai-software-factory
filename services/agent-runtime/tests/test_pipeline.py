"""Ticket pipeline tests against a simulated Jira, GitHub and agent runtimes."""

from __future__ import annotations

import json
import unittest
from typing import Any

from ai_factory.workflow import Initiative, PipelineStore, TicketPipeline

REPO = "subzone/decision-intelligence"


class World:
    """Fake Jira + GitHub (via MCP) and agent runtimes (via A2A)."""

    def __init__(self) -> None:
        self.issues: dict[str, dict[str, Any]] = {}
        self.prs: list[dict[str, Any]] = []
        self.tasks: dict[str, dict[str, Any]] = {}
        self.sent: list[dict[str, Any]] = []
        self.comments: list[tuple[str, str]] = []
        self.merged: list[int] = []
        self.updates: list[int] = []
        self.created: list[dict[str, Any]] = []
        self.checks: dict[str, Any] = {"state": "success", "total_count": 1,
                                       "statuses": [{"context": "ci/tests", "state": "success"}]}
        self.branches_with_commits: set[str] = set()
        self.events: list[dict[str, Any]] = []
        self.retried: list[str] = []

    def add_issue(self, key: str, status: str = "To Do", description: str = "", parent: str = "KAN-6") -> None:
        self.issues[key] = {"key": key, "summary": f"Build {key}", "status": {"name": status},
                            "description": description, "parent": {"key": parent}, "issue_type": "Task"}

    def add_epic(self, key: str, labels: list[str] | None = None) -> None:
        self.issues[key] = {"key": key, "summary": f"Epic {key}", "status": {"name": "To Do"},
                            "description": "", "labels": labels or [], "issue_type": "Epic", "parent": None}

    # --- MCP
    def mcp(self, url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
        name = payload["params"]["name"]
        args = payload["params"]["arguments"]
        out: Any
        if name == "jira_search":
            jql = args["jql"]
            if "issuetype = Epic" in jql:
                out = {"issues": [i for i in self.issues.values()
                                  if i.get("issue_type") == "Epic" and i["status"]["name"] != "Done"]}
            elif jql.startswith("key in ("):
                keys = [k.strip() for k in jql[len("key in ("):].split(")")[0].split(",")]
                out = {"issues": [self.issues[k] for k in keys if k in self.issues]}
            elif jql.startswith("parent = "):
                epic = jql.split()[2]
                out = {"issues": [i for i in self.issues.values() if (i.get("parent") or {}).get("key") == epic]}
            else:
                wanted = [x.strip().strip('"') for x in jql.split("status in (")[1].split(")")[0].split(",")]
                out = {"issues": [i for i in self.issues.values() if i["status"]["name"] in wanted
                                  and i.get("issue_type") != "Epic" and i.get("parent")]}
        elif name == "jira_get_transitions":
            out = [{"id": str(n), "name": s} for n, s in enumerate(["To Do", "In Progress", "In Review", "Done"])]
        elif name == "jira_transition_issue":
            names = ["To Do", "In Progress", "In Review", "Done"]
            self.issues[args["issue_key"]]["status"]["name"] = names[int(args["transition_id"])]
            out = {"message": "ok"}
        elif name == "jira_add_comment":
            self.comments.append((args["issue_key"], args["body"]))
            out = {"id": "c1"}
        elif name == "list_pull_requests":
            out = self.prs
        elif name == "create_pull_request":
            if args["head"] not in self.branches_with_commits:
                return 200, {"result": {"isError": True, "content": [{"type": "text", "text": "No commits between main and head"}]}}
            pr = {"number": len(self.prs) + 1, "title": args["title"], "state": "open", "merged_at": None,
                  "head": {"ref": args["head"]}, "html_url": f"https://github.com/{REPO}/pull/{len(self.prs) + 1}",
                  "mergeable": True}
            self.prs.append(pr)
            out = pr
        elif name == "get_pull_request":
            out = next(p for p in self.prs if p["number"] == args["pull_number"])
        elif name == "get_pull_request_status":
            out = self.checks
        elif name == "update_pull_request_branch":
            pr = next(p for p in self.prs if p["number"] == args["pull_number"])
            self.updates.append(pr["number"])
            if pr.get("conflict"):
                return 200, {"result": {"isError": True, "content": [{"type": "text", "text": "merge conflict between base and head"}]}}
            if not pr.get("behind"):
                return 200, {"result": {"isError": True, "content": [{"type": "text", "text": "There are no new commits on the base branch."}]}}
            pr["behind"] = False
            out = {"message": "Updating pull request branch."}
        elif name == "jira_get_issue":
            out = self.issues.get(args["issue_key"], {})
        elif name == "jira_create_issue":
            key = f"KAN-{900 + len(self.created)}"
            self.created.append({"key": key, **args})
            out = {"issue": {"key": key}}
        elif name == "merge_pull_request":
            pr = next(p for p in self.prs if p["number"] == args["pull_number"])
            pr.update(state="closed", merged_at="2026-12-19T10:00:00Z", merged=True)
            self.merged.append(pr["number"])
            out = {"merged": True}
        else:
            raise AssertionError(f"unexpected tool {name}")
        return 200, {"result": {"content": [{"type": "text", "text": json.dumps(out)}]}}

    # --- A2A
    def a2a(self, url: str, payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
        method, params = payload["method"], payload["params"]
        role = url.rstrip("/").split("/")[-2]
        if method == "message/send":
            tid = f"{role}-{len(self.sent) + 1}"
            self.tasks[tid] = {"role": role, "state": "working", "message": "", "contextId": params["contextId"],
                               "summary": params["prompt"][:200]}
            self.sent.append({"role": role, "action": params["action"], "prompt": params["prompt"], "id": tid,
                              "from": params.get("fromRole")})
            return 200, {"result": {"id": tid, "status": {"state": "working"}}}
        if method == "tasks/get":
            t = self.tasks.get(params["id"])
            if t is None:
                return 404, {"error": {"code": -32004}}
            return 200, {"result": {"id": params["id"], "status": {"state": t["state"], "message": t["message"]},
                                    "metadata": {"hitl": t.get("hitl", {})}}}
        if method == "tasks/cancel":
            self.tasks[params["id"]]["state"] = "canceled"
            return 200, {"result": {}}
        if method == "tasks/retry":
            self.retried.append(params["id"])
            self.tasks[params["id"]].update(state="working", message="retrying")
            return 200, {"result": {}}
        raise AssertionError(method)

    def get(self, url: str, timeout: int) -> tuple[int, dict[str, Any]]:
        tasks = [{"id": tid, **t} for tid, t in self.tasks.items() if t["state"] == "working" and t["role"] == "developer"]
        return 200, {"tasks": tasks}

    def last(self, role: str, action: str | None = None) -> dict[str, Any]:
        for s in reversed(self.sent):
            if s["role"] == role and (action is None or s["action"] == action):
                return s
        raise AssertionError(f"nothing sent to {role} {action}")

    def human(self, role: str, action: str, decision: str, feedback: str = "") -> None:
        t = self.tasks[self.last(role, action)["id"]]
        state = {"approve": "completed", "reject": "canceled", "request_changes": "completed"}[decision]
        t.update(state=state, message="ok", hitl={"decision": decision, "feedback": feedback})

    def finish(self, role: str, message: str, state: str = "completed") -> None:
        for s in reversed(self.sent):
            if s["role"] == role and self.tasks[s["id"]]["state"] == "working":
                self.tasks[s["id"]].update(state=state, message=message)
                return
        raise AssertionError(f"no working {role} task")


class TicketPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.w = World()
        self.store = PipelineStore(":memory:")

    def pipeline(self, **kw: Any) -> TicketPipeline:
        defaults: dict[str, Any] = dict(
            store=self.store, mcp_endpoints={"github": "http://gh", "atlassian": "http://jira"},
            mcp_transport=self.w.mcp, a2a_transport=self.w.a2a, http_get=self.w.get,
            peer_urls={"developer": "http://eng", "qa": "http://eng", "security": "http://eng"},
            default_base_url="http://exec", notifier=self.w.events.append, default_repo=REPO,
            auto_merge=True, auto_merge_repos=frozenset({REPO}), exclude_keys=frozenset({"KAN-1"}),
            min_ready=0,
        )
        defaults.update(kw)
        return TicketPipeline(**defaults)

    def test_full_flow_from_todo_to_merged_and_done(self) -> None:
        self.w.add_issue("KAN-10")
        self.w.add_issue("KAN-1")  # excluded starter task
        p = self.pipeline()

        p.tick()
        self.assertEqual(self.w.issues["KAN-10"]["status"]["name"], "In Progress")
        self.assertEqual([s["role"] for s in self.w.sent], ["developer"])
        self.assertIn("feat/kan-10", self.w.sent[0]["prompt"])
        self.assertEqual(self.w.issues["KAN-1"]["status"]["name"], "To Do")

        p.tick()  # developer still working: nothing new
        self.assertEqual(len(self.w.sent), 1)

        # Developer finished but forgot the PR: the pipeline opens it.
        self.w.branches_with_commits.add("feat/kan-10")
        self.w.finish("developer", "Implemented the endpoint.")
        p.tick()
        self.assertEqual(len(self.w.prs), 1)
        self.assertEqual(self.w.issues["KAN-10"]["status"]["name"], "In Review")
        self.assertEqual(sorted(s["role"] for s in self.w.sent[1:]), ["qa", "security"])
        self.assertIn(("KAN-10", f"Pull request: https://github.com/{REPO}/pull/1"), self.w.comments)

        self.w.finish("qa", "Tests pass.\nVERDICT: APPROVE")
        p.tick()
        self.assertEqual(self.w.merged, [])  # security still reviewing
        self.w.finish("security", "No findings.\nVERDICT: APPROVE")
        p.tick()
        self.assertEqual(self.w.merged, [1])
        self.assertEqual(self.w.issues["KAN-10"]["status"]["name"], "Done")
        self.assertEqual(self.store.get("KAN-10").stage, "done")  # type: ignore[union-attr]
        done_posts = [e for e in self.w.events if e.get("event") == "status"]
        self.assertEqual(done_posts[-1]["status"]["state"], "completed")
        self.assertIn("merged PR #1", done_posts[-1]["status"]["message"])

    def test_requested_changes_go_back_to_developer_then_merge(self) -> None:
        self.w.add_issue("KAN-11")
        p = self.pipeline()
        p.tick()
        self.w.branches_with_commits.add("feat/kan-11")
        self.w.finish("developer", "done")
        p.tick()
        self.w.finish("qa", "test_export fails\nVERDICT: REQUEST_CHANGES fix test_export")
        self.w.finish("security", "VERDICT: APPROVE")
        p.tick()
        fix = self.w.sent[-1]
        self.assertEqual((fix["role"], fix["action"]), ("developer", "fix_review"))
        self.assertIn("test_export fails", fix["prompt"])
        self.assertEqual(self.w.issues["KAN-11"]["status"]["name"], "In Progress")
        self.assertEqual(self.store.get("KAN-11").rounds, 1)  # type: ignore[union-attr]

        self.w.finish("developer", "fixed")
        p.tick()  # existing PR found -> re-review, no second PR
        self.assertEqual(len(self.w.prs), 1)
        self.assertEqual(self.w.sent[-1]["role"], "qa")  # security approval stands
        self.assertIn("RE-REVIEW", self.w.sent[-1]["prompt"])
        self.assertIn("test_export fails", self.w.sent[-1]["prompt"])
        self.w.finish("qa", "VERDICT: APPROVE\nFOLLOW_UP: add pagination tests")
        p.tick()
        self.assertEqual(self.w.merged, [1])
        self.assertEqual(len(self.w.created), 1)
        self.assertIn("add pagination tests", self.w.created[0]["summary"])

    def test_wip_limit_and_adoption_without_duplicates(self) -> None:
        self.w.add_issue("KAN-14", status="In Progress")
        self.w.add_issue("KAN-8", status="In Review")
        self.w.add_issue("KAN-20")
        self.w.prs.append({"number": 1, "title": "Analytics dashboard (KAN-8)", "state": "open", "merged_at": None,
                           "head": {"ref": "feat/kan-8-analytics-dashboard"}, "html_url": f"https://github.com/{REPO}/pull/1"})
        # A developer is already on KAN-14 (dispatched by the old heartbeat).
        self.w.tasks["old-dev"] = {"role": "developer", "state": "working", "message": "", "contextId": "heartbeat-x",
                                   "summary": "Implement Jira KAN-14: GitHub ingestion"}
        p = self.pipeline(wip_limit=2)
        p.tick()
        kan8 = self.store.get("KAN-8")
        assert kan8 is not None
        self.assertEqual((kan8.stage, kan8.pr_number, kan8.branch), ("review", 1, "feat/kan-8-analytics-dashboard"))
        self.assertEqual(self.store.get("KAN-14").dev_task, "old-dev")  # type: ignore[union-attr]
        self.assertEqual(sorted(s["role"] for s in self.w.sent), ["qa", "security"])  # no developer dispatch
        self.assertIsNone(self.store.get("KAN-20"))  # WIP full (2 active)

    def test_no_verdict_is_reasked_and_unlisted_repo_is_not_merged(self) -> None:
        self.w.add_issue("KAN-30", description="Target repository: subzone/other-service")
        p = self.pipeline()
        p.tick()
        self.assertEqual(self.store.get("KAN-30").repo, "subzone/other-service")  # type: ignore[union-attr]
        self.w.branches_with_commits.add("feat/kan-30")
        self.w.finish("developer", "done")
        p.tick()
        self.w.finish("qa", "Looks fine to me.")  # no verdict line
        self.w.finish("security", "VERDICT: APPROVE")
        p.tick()
        self.assertEqual(self.w.sent[-1]["role"], "qa")
        self.assertIn("without a verdict", self.w.sent[-1]["prompt"])
        self.w.finish("qa", "VERDICT: APPROVE")
        p.tick()
        item = self.store.get("KAN-30")
        assert item is not None
        self.assertEqual(item.stage, "blocked")
        self.assertIn("auto-merge is not enabled", item.note)
        self.assertEqual(self.w.merged, [])

    def test_developer_without_commits_retries_once_then_blocks(self) -> None:
        self.w.add_issue("KAN-40")
        p = self.pipeline()
        p.tick()
        self.w.finish("developer", "Turn limit reached", state="input-required")
        p.tick()
        self.assertEqual(self.w.sent[-1]["role"], "developer")
        self.assertEqual(self.store.get("KAN-40").retries, 1)  # type: ignore[union-attr]
        self.w.finish("developer", "failed again", state="failed")
        p.tick()
        self.assertEqual(self.store.get("KAN-40").stage, "blocked")  # type: ignore[union-attr]
        self.assertTrue(any("needs a human" in c for _, c in self.w.comments))

    def test_dev_slots_reviews_run_in_parallel_and_grooming_when_backlog_low(self) -> None:
        for n in range(60, 66):
            self.w.add_issue(f"KAN-{n}")
        boards: list[tuple[str, str]] = []
        clock = [10_000.0]
        # Grooming is the fallback when epic planning (which creates tickets itself) is off.
        p = self.pipeline(wip_limit=6, dev_slots=2, min_ready=2, board_fn=lambda c, m: boards.append((c, m)),
                          clock=lambda: clock[0], planning=False)
        p.tick()
        self.assertEqual([s["role"] for s in self.w.sent], ["developer", "developer"])  # 2 dev slots
        # KAN-60 reaches review: its slot frees up, so the next ticket starts while QA/security work.
        self.w.branches_with_commits.update({"feat/kan-60", "feat/kan-61"})
        self.w.finish("developer", "done")
        p.tick()
        roles = [s["role"] for s in self.w.sent]
        self.assertEqual(roles.count("developer"), 3)
        self.assertIn("qa", roles)
        self.assertNotIn("pm-orchestrator", roles)  # 3 tickets still ready
        # Board shows tickets, slots and what is next.
        channel, board = boards[-1]
        self.assertEqual(channel, "factory-board")
        self.assertIn("developer slots 2/2", board)
        self.assertIn("KAN-60", board)
        self.assertIn("Up next:", board)
        # Drain the backlog below min_ready: the PM is asked to groom, once per interval.
        for n in range(63, 66):
            self.w.issues[f"KAN-{n}"]["status"]["name"] = "Done"
        p.tick()
        p.tick()
        self.assertEqual([s["role"] for s in self.w.sent].count("pm-orchestrator"), 1)  # once, not every tick
        groom = [t for t in self.w.tasks.values() if t["role"] == "pm-orchestrator"]
        self.assertEqual(len(groom), 1)
        self.assertIn("Backlog grooming", groom[0]["summary"])

    def test_epic_flow_prd_adr_breakdown_build_acceptance(self) -> None:
        self.w.add_epic("KAN-5")
        p = self.pipeline()
        p.tick()
        self.assertEqual(self.store.get_initiative("KAN-5").stage, "research")  # type: ignore[union-attr]
        self.assertEqual(self.w.last("research-analyst")["action"], "research_epic")
        self.assertIn("web_search", self.w.last("research-analyst")["prompt"])
        self.w.finish("research-analyst", "Published.\nPAGE_URL: https://x.atlassian.net/wiki/spaces/F/pages/55/Research")
        p.tick()
        self.assertEqual(self.store.get_initiative("KAN-5").stage, "prd")  # type: ignore[union-attr]
        self.assertEqual(self.w.last("product-manager")["action"], "write_prd")
        self.assertIn("pages/55/Research", self.w.last("product-manager")["prompt"])
        self.assertIn(("KAN-5", "Product research: https://x.atlassian.net/wiki/spaces/F/pages/55/Research"),
                      self.w.comments)

        self.w.finish("product-manager", "Done.\nPAGE_URL: https://x.atlassian.net/wiki/spaces/F/pages/123/PRD")
        p.tick()
        ini = self.store.get_initiative("KAN-5")
        assert ini is not None
        self.assertEqual((ini.stage, ini.prd_url), ("prd_review", "https://x.atlassian.net/wiki/spaces/F/pages/123/PRD"))
        self.assertEqual(self.w.last("ceo")["action"], "approve_prd")  # human gate card
        self.assertIn(("KAN-5", f"PRD: {ini.prd_url}"), self.w.comments)

        p.tick()  # waiting for the human: nothing changes
        self.assertEqual(self.store.get_initiative("KAN-5").stage, "prd_review")  # type: ignore[union-attr]
        self.w.human("ceo", "approve_prd", "approve")
        p.tick()
        self.assertEqual(self.w.last("cto")["action"], "write_adr")
        self.w.finish("cto", "PAGE_URL: https://x.atlassian.net/wiki/spaces/F/pages/456/ADR")
        p.tick()
        self.assertEqual(self.store.get_initiative("KAN-5").stage, "adr_review")  # type: ignore[union-attr]
        self.assertEqual(self.w.last("security")["action"], "threat_model_adr")
        self.assertEqual(self.w.last("cto")["action"], "approve_adr")

        self.w.finish("security", "No blockers.\nVERDICT: APPROVE")
        p.tick()  # security done, human approval still pending
        self.assertEqual(self.store.get_initiative("KAN-5").stage, "adr_review")  # type: ignore[union-attr]
        self.w.human("cto", "approve_adr", "approve")
        p.tick()
        self.assertEqual(self.w.last("pm-orchestrator")["action"], "breakdown_epic")

        self.w.add_issue("KAN-70", parent="KAN-5")  # the PM creates a ticket
        self.w.finish("pm-orchestrator", "Created KAN-70")
        p.tick()
        self.assertEqual(self.store.get_initiative("KAN-5").stage, "building")  # type: ignore[union-attr]
        self.assertEqual(self.w.issues["KAN-5"]["status"]["name"], "In Progress")
        p.tick()  # the ticket pipeline picks KAN-70 up
        self.assertEqual(self.w.last("developer")["action"], "implement_task")
        self.assertIn("KAN-70", self.w.last("developer")["prompt"])

        self.w.issues["KAN-70"]["status"]["name"] = "Done"
        p.tick()
        self.assertEqual(self.w.last("cto")["action"], "write_docs")
        self.assertEqual(self.store.get_initiative("KAN-5").stage, "docs")  # type: ignore[union-attr]
        self.w.finish("cto", "Published. **PAGE_URL:** https://x.atlassian.net/wiki/spaces/F/pages/789/Docs")
        p.tick()
        self.assertEqual(self.store.get_initiative("KAN-5").docs_url,  # type: ignore[union-attr]
                         "https://x.atlassian.net/wiki/spaces/F/pages/789/Docs")
        self.assertEqual(self.w.last("product-manager")["action"], "accept_epic")
        self.assertIn("Release Notes", self.w.last("product-manager")["prompt"])
        self.w.finish("product-manager", "PAGE_URL: https://x.atlassian.net/wiki/spaces/F/pages/999\nVERDICT: APPROVE")
        p.tick()
        self.assertEqual(self.store.get_initiative("KAN-5").stage, "done")  # type: ignore[union-attr]
        self.assertEqual(self.w.issues["KAN-5"]["status"]["name"], "Done")
        shipped = [e for e in self.w.events if e.get("event") == "status" and "shipped" in e["status"]["message"]]
        self.assertEqual(shipped[0]["channel"], "product-and-adr")
        self.assertIn("[Release notes](https://x.atlassian.net/wiki/spaces/F/pages/999)", shipped[0]["status"]["message"])
        # Pipeline tasks are marked so agents get no delegate tool.
        self.assertTrue(all(s.get("from") in (None, "pipeline") for s in self.w.sent))

    def test_existing_epic_adopted_at_building_and_rejected_prd_blocks(self) -> None:
        self.w.add_epic("KAN-6", labels=["prd-622593", "adr-001"])
        self.w.add_issue("KAN-7", parent="KAN-6")
        self.w.add_epic("KAN-9")
        p = self.pipeline(research=False)
        p.tick()
        self.assertEqual(self.store.get_initiative("KAN-6").stage, "building")  # type: ignore[union-attr]
        self.w.finish("product-manager", "PAGE_URL: https://x.atlassian.net/wiki/spaces/F/pages/9")
        p.tick()
        self.w.human("ceo", "approve_prd", "reject", feedback="Not on the roadmap")
        p.tick()
        ini = self.store.get_initiative("KAN-9")
        assert ini is not None
        self.assertEqual(ini.stage, "blocked")
        self.assertIn("Not on the roadmap", ini.note)
        board = p.render_board()
        self.assertIn("**Epics**", board)
        self.assertIn("⛔ blocked", board)

    def test_branch_updated_then_conflicts_resolved_before_merge(self) -> None:
        self.w.add_issue("KAN-90")
        p = self.pipeline()
        p.tick()
        self.w.branches_with_commits.add("feat/kan-90")
        self.w.finish("developer", "done")
        p.tick()
        self.w.prs[0]["behind"] = True
        self.w.finish("qa", "VERDICT: APPROVE")
        self.w.finish("security", "VERDICT: APPROVE")
        p.tick()  # behind main -> branch updated, merge waits one check
        self.assertEqual(self.w.merged, [])
        self.w.prs[0]["conflict"] = True  # main moved again and now conflicts
        p.tick()
        fix = self.w.sent[-1]
        self.assertEqual((fix["role"], fix["action"]), ("developer", "resolve_conflicts"))
        self.assertEqual(self.store.get("KAN-90").fix_kind, "conflict")  # type: ignore[union-attr]
        self.w.prs[0]["conflict"] = False
        self.w.finish("developer", "resolved")
        p.tick()
        self.assertEqual(self.w.sent[-1]["role"], "qa")  # only QA re-tests after a conflict fix
        self.w.finish("qa", "VERDICT: APPROVE")
        p.tick()
        self.assertEqual(self.w.merged, [1])

    def test_failed_research_does_not_stall_the_epic(self) -> None:
        self.w.add_epic("KAN-30")
        p = self.pipeline()
        p.tick()
        self.w.finish("research-analyst", "search engines were unavailable")
        p.tick()  # one retry
        self.assertEqual(self.w.last("research-analyst")["action"], "research_epic")
        self.w.finish("research-analyst", "still nothing")
        p.tick()
        self.assertEqual(self.store.get_initiative("KAN-30").stage, "prd")  # type: ignore[union-attr]
        self.assertNotIn("product research", self.w.last("product-manager")["prompt"])

    def test_ticket_closed_in_jira_is_dropped_and_agents_stopped(self) -> None:
        self.w.add_issue("KAN-80")
        p = self.pipeline()
        p.tick()
        dev = self.w.last("developer")["id"]
        self.w.issues["KAN-80"]["status"]["name"] = "Done"  # closed by a human as duplicate
        p.tick()
        self.assertEqual(self.store.get("KAN-80").stage, "dropped")  # type: ignore[union-attr]
        self.assertEqual(self.w.tasks[dev]["state"], "canceled")

    def test_page_links_from_markdown_or_bare_page_id(self) -> None:
        p = self.pipeline(confluence_url="https://acme.atlassian.net/wiki", confluence_space="FACTORY")
        self.assertEqual(p._page_url("**PAGE_URL:** https://acme.atlassian.net/wiki/spaces/F/pages/1"),
                         "https://acme.atlassian.net/wiki/spaces/F/pages/1")
        self.assertEqual(p._page_url("created in Confluence (page ID `1507330`)"),
                         "https://acme.atlassian.net/wiki/spaces/FACTORY/pages/1507330")
        self.assertEqual(p._page_url("PAGE_URL: **"), "")

    def test_failing_checks_send_fixes(self) -> None:
        self.w.add_issue("KAN-50")
        p = self.pipeline()
        p.tick()
        self.w.branches_with_commits.add("feat/kan-50")
        self.w.finish("developer", "done")
        p.tick()
        self.w.checks = {"state": "failure", "total_count": 1, "statuses": [
            {"context": "ci/tests", "state": "failure", "description": "5 tests failed",
             "target_url": "https://github.com/x/actions/runs/1"}]}
        self.w.finish("qa", "VERDICT: APPROVE")
        self.w.finish("security", "VERDICT: APPROVE")
        p.tick()
        self.assertEqual(self.w.merged, [])
        self.assertEqual(self.w.sent[-1]["action"], "fix_review")
        self.assertIn("CI is failing", self.w.sent[-1]["prompt"])
        self.assertIn("ci/tests: 5 tests failed (https://github.com/x/actions/runs/1)", self.w.sent[-1]["prompt"])

    def test_no_ci_result_waits_then_blocks(self) -> None:
        clock = [1_000.0]
        self.w.add_issue("KAN-51")
        p = self.pipeline(clock=lambda: clock[0], ci_wait_seconds=600)
        p.tick()
        self.w.branches_with_commits.add("feat/kan-51")
        self.w.finish("developer", "done")
        p.tick()
        self.w.checks = {"state": "pending", "total_count": 0}  # repo reports no CI status
        self.w.finish("qa", "VERDICT: APPROVE")
        self.w.finish("security", "VERDICT: APPROVE")
        p.tick()
        self.assertEqual((self.store.get("KAN-51").stage, self.w.merged), ("merge", []))  # type: ignore[union-attr]
        clock[0] += 601
        p.tick()
        item = self.store.get("KAN-51")
        assert item is not None
        self.assertEqual(item.stage, "blocked")
        self.assertIn("no CI result", item.note)
        self.assertEqual(self.w.merged, [])


    def test_conflicting_pr_goes_to_developer_before_review(self) -> None:
        self.w.add_issue("KAN-91")
        self.w.prs.append({"number": 1, "title": "KAN-91", "state": "open", "merged_at": None,
                           "head": {"ref": "feat/kan-91"}, "html_url": f"https://github.com/{REPO}/pull/1",
                           "conflict": True})
        p = self.pipeline()
        p.tick()
        self.w.finish("developer", "done")
        p.tick()  # PR found but conflicting: CI cannot run, so no review yet
        self.assertEqual(self.w.sent[-1]["action"], "resolve_conflicts")
        self.assertFalse([s for s in self.w.sent if s["role"] in ("qa", "security")])
        self.w.prs[0]["conflict"] = False
        self.w.finish("developer", "resolved")
        p.tick()
        self.assertEqual({s["role"] for s in self.w.sent[-2:]}, {"qa", "security"})

    def test_unblock_work_item_reviews_again_with_fresh_counters(self) -> None:
        self.w.add_issue("KAN-92")
        p = self.pipeline()
        p.tick()
        self.w.branches_with_commits.add("feat/kan-92")
        self.w.finish("developer", "done")
        p.tick()
        self.w.finish("security", "VERDICT: APPROVE")
        for _ in range(3):  # QA never gives a verdict -> re-asked twice, then blocked
            self.w.finish("qa", "I need more information", state="input-required")
            p.tick()
        item = self.store.get("KAN-92")
        assert item is not None
        self.assertEqual(item.stage, "blocked")
        with self.assertRaises(Exception):
            p.unblock("KAN-404")
        self.assertEqual(p.unblock("KAN-92"), {"key": "KAN-92", "stage": "review"})
        item = self.store.get("KAN-92")
        assert item is not None
        self.assertEqual((item.retries, item.rounds, item.note), (0, 0, ""))
        fresh = self.w.sent[-2:]
        self.assertEqual({s["role"] for s in fresh}, {"qa", "security"})
        self.assertFalse(any("RE-REVIEW" in s["prompt"] for s in fresh))
        with self.assertRaises(Exception):
            p.unblock("KAN-92")  # no longer blocked

    def test_unblock_epic_restarts_the_review_named_in_the_block(self) -> None:
        self.w.add_epic("KAN-95")
        p = self.pipeline()
        self.store.save_initiative(Initiative(key="KAN-95", summary="Epic", stage="blocked", rounds=2,
                                              note="ADR changes requested after 2 revisions",
                                              prd_url="https://wiki/prd", adr_url="https://wiki/adr"))
        self.assertEqual(p.unblock("KAN-95")["stage"], "adr_review")
        ini = self.store.get_initiative("KAN-95")
        assert ini is not None
        self.assertEqual((ini.stage, ini.rounds), ("adr_review", 0))
        self.assertEqual(self.w.last("security")["action"], "threat_model_adr")

    def test_model_outage_failures_are_retried_not_counted(self) -> None:
        clock = [1_000.0]
        self.w.add_issue("KAN-93")
        p = self.pipeline(clock=lambda: clock[0], outage_retry_seconds=600)
        p.tick()
        outage = "Giving up after 10 attempts: LiteLLM request failed for tier 'tier-coder': HTTP 429"
        self.w.finish("developer", outage, state="failed")
        p.tick()
        item = self.store.get("KAN-93")
        assert item is not None
        self.assertEqual((item.stage, item.retries, self.w.retried), ("dev", 0, []))  # waits, counts nothing
        clock[0] += 601
        p.tick()
        self.assertEqual(self.w.retried, [item.dev_task])  # same task sent back to work
        self.w.branches_with_commits.add("feat/kan-93")
        self.w.finish("developer", "done")
        p.tick()
        self.assertEqual({s["role"] for s in self.w.sent[-2:]}, {"qa", "security"})
        self.w.finish("security", outage.replace("tier-coder", "tier-architect"), state="failed")
        self.w.finish("qa", "VERDICT: APPROVE")
        p.tick()
        item = self.store.get("KAN-93")
        assert item is not None
        self.assertEqual((item.stage, item.retries), ("review", 0))  # a failed review is not "no verdict"

if __name__ == "__main__":
    unittest.main()
