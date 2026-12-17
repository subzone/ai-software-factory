#!/usr/bin/env python3
"""Idempotent bootstrapper for Jira project (FACT) and Confluence space (FACTORY)."""

from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol


class HttpError(RuntimeError):
    """Raised on unexpected non-404 HTTP errors from Atlassian REST APIs."""

    def __init__(self, status: int, url: str, body: str = "") -> None:
        super().__init__(f"HTTP {status} for {url}: {body}")
        self.status = status
        self.url = url
        self.body = body


class AtlassianTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Execute an HTTP request relative to Atlassian base URL."""


class UrllibAtlassianTransport:
    """Zero-dependency stdlib HTTP client for Atlassian Cloud REST APIs."""

    def __init__(self, base_url: str, email: str, api_token: str, timeout: int = 20) -> None:
        self.base_url = base_url.rstrip("/")
        token = base64.b64encode(f"{email}:{api_token}".encode("utf-8")).decode("ascii")
        self._headers = {
            "Authorization": f"Basic {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        self._timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 404:
                return 404, {"error": body}
            raise HttpError(exc.code, url, body) from exc


@dataclass(frozen=True)
class PageSpec:
    title: str
    body_html: str
    children: tuple["PageSpec", ...] = ()


@dataclass
class BootstrapReport:
    dry_run: bool
    actions: list[str] = field(default_factory=list)

    def record(self, action: str) -> None:
        self.actions.append(action)


DEFAULT_CONFLUENCE_TREE: tuple[PageSpec, ...] = (
    PageSpec(
        title="Executive & Roadmap",
        body_html="<p>CEO roadmap priorities, quarterly goals, and strategic decisions.</p>",
    ),
    PageSpec(
        title="Product Requirements (PRDs)",
        body_html="<p>Approved and draft Product Requirements Documents.</p>",
        children=(
            PageSpec(
                title="PRD Template",
                body_html=(
                    "<h2>Problem Statement</h2><p>...</p>"
                    "<h2>Goals &amp; Non-Goals</h2><p>...</p>"
                    "<h2>Acceptance Criteria</h2><ul><li>...</li></ul>"
                ),
            ),
        ),
    ),
    PageSpec(
        title="Architecture Decisions (ADRs)",
        body_html="<p>Architecture Decision Records authored by CTO and approved by Human.</p>",
        children=(
            PageSpec(
                title="ADR-0001: AI Software Factory Architecture",
                body_html=(
                    "<h2>Status</h2><p>Proposed</p>"
                    "<h2>Context</h2><p>Local k3s cluster orchestrated via ArgoCD App-of-Apps, "
                    "A2A protocol for agent delegation, MCP servers for tools, and Mattermost for HITL.</p>"
                    "<h2>Decision</h2><p>Reuse shared cluster services (LiteLLM, Langfuse, Mattermost, "
                    "Prometheus/Loki, NATS) and enforce human merge/approval gates.</p>"
                ),
            ),
        ),
    ),
    PageSpec(
        title="SRE Runbooks & Postmortems",
        body_html="<p>Operational runbooks and blameless incident postmortems.</p>",
        children=(
            PageSpec(
                title="Runbook Template",
                body_html="<h2>Symptoms</h2><p>...</p><h2>Triage Queries</h2><p>...</p><h2>Mitigation</h2><p>...</p>",
            ),
            PageSpec(
                title="Postmortem Template",
                body_html="<h2>Incident Summary</h2><p>...</p><h2>Root Cause</h2><p>...</p><h2>Action Items</h2><p>...</p>",
            ),
        ),
    ),
    PageSpec(
        title="FinOps & LLM Quota Reports",
        body_html="<p>CFO reports tracking free-tier LLM quota utilization and Infracost estimates.</p>",
    ),
)


class AtlassianBootstrapper:
    """Idempotently provisions Jira project and Confluence space hierarchy."""

    def __init__(self, transport: AtlassianTransport | None, dry_run: bool = True) -> None:
        self.transport = transport
        self.dry_run = dry_run

    def run(
        self,
        project_key: str = "FACT",
        project_name: str = "AI Software Factory",
        space_key: str = "FACTORY",
        space_name: str = "AI Software Factory",
        tree: tuple[PageSpec, ...] = DEFAULT_CONFLUENCE_TREE,
    ) -> BootstrapReport:
        report = BootstrapReport(dry_run=self.dry_run)
        self._ensure_jira_project(project_key, project_name, report)
        self._ensure_confluence_space(space_key, space_name, report)
        for page in tree:
            self._ensure_page_tree(space_key, page, parent_id=None, report=report)
        return report

    def _ensure_jira_project(self, key: str, name: str, report: BootstrapReport) -> None:
        if self.dry_run and self.transport is None:
            report.record(f"DRY-RUN: ensure Jira project {key} ({name})")
            return
        assert self.transport is not None
        status, _ = self.transport.request("GET", f"/rest/api/3/project/{urllib.parse.quote(key)}")
        if status == 200:
            report.record(f"EXISTS: Jira project {key}")
            return
        if self.dry_run:
            report.record(f"DRY-RUN: create Jira project {key} ({name})")
            return
        _, myself = self.transport.request("GET", "/rest/api/3/myself")
        payload: dict[str, Any] = {
            "key": key,
            "name": name,
            "projectTypeKey": "software",
            "projectTemplateKey": "com.pyxis.greenhopper.jira:gh-simplified-agility-kanban",
            "description": "AI Software Factory delivery board managed by PM & Crew.",
        }
        if "accountId" in myself:
            payload["leadAccountId"] = myself["accountId"]
        self.transport.request("POST", "/rest/api/3/project", payload)
        report.record(f"CREATED: Jira project {key}")

    def _ensure_confluence_space(self, key: str, name: str, report: BootstrapReport) -> None:
        if self.dry_run and self.transport is None:
            report.record(f"DRY-RUN: ensure Confluence space {key} ({name})")
            return
        assert self.transport is not None
        status, _ = self.transport.request("GET", f"/wiki/rest/api/space/{urllib.parse.quote(key)}")
        if status == 200:
            report.record(f"EXISTS: Confluence space {key}")
            return
        if self.dry_run:
            report.record(f"DRY-RUN: create Confluence space {key} ({name})")
            return
        self.transport.request(
            "POST",
            "/wiki/rest/api/space",
            {
                "key": key,
                "name": name,
                "description": {
                    "plain": {
                        "value": "AI Software Factory PRDs, ADRs, Runbooks, and FinOps reports.",
                        "representation": "plain",
                    }
                },
            },
        )
        report.record(f"CREATED: Confluence space {key}")

    def _find_page_id(self, space_key: str, title: str) -> str | None:
        if self.transport is None:
            return None
        query = urllib.parse.urlencode({"spaceKey": space_key, "title": title})
        status, data = self.transport.request("GET", f"/wiki/rest/api/content?{query}")
        if status != 200:
            return None
        results = data.get("results", [])
        return str(results[0]["id"]) if results else None

    def _ensure_page_tree(
        self,
        space_key: str,
        page: PageSpec,
        parent_id: str | None,
        report: BootstrapReport,
    ) -> None:
        if self.dry_run and self.transport is None:
            prefix = f"{parent_id}/" if parent_id else ""
            report.record(f"DRY-RUN: ensure Confluence page [{space_key}] {prefix}{page.title}")
            for child in page.children:
                self._ensure_page_tree(space_key, child, parent_id=page.title, report=report)
            return

        page_id = self._find_page_id(space_key, page.title)
        if page_id is not None:
            report.record(f"EXISTS: Confluence page [{space_key}] {page.title} (id={page_id})")
        elif self.dry_run:
            report.record(f"DRY-RUN: create Confluence page [{space_key}] {page.title}")
            page_id = f"dry-run:{page.title}"
        else:
            assert self.transport is not None
            payload: dict[str, Any] = {
                "type": "page",
                "title": page.title,
                "space": {"key": space_key},
                "body": {
                    "storage": {
                        "value": page.body_html,
                        "representation": "storage",
                    }
                },
            }
            if parent_id and not parent_id.startswith("dry-run:"):
                payload["ancestors"] = [{"id": parent_id}]
            _, created = self.transport.request("POST", "/wiki/rest/api/content", payload)
            page_id = str(created.get("id", ""))
            report.record(f"CREATED: Confluence page [{space_key}] {page.title} (id={page_id})")

        for child in page.children:
            self._ensure_page_tree(space_key, child, parent_id=page_id, report=report)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bootstrap Jira project and Confluence space for AI Software Factory."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print planned actions without mutating Atlassian (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Apply missing Jira project, Confluence space, and template pages.",
    )
    parser.add_argument("--project-key", default="FACT")
    parser.add_argument("--project-name", default="AI Software Factory")
    parser.add_argument("--space-key", default="FACTORY")
    parser.add_argument("--space-name", default="AI Software Factory")
    return parser


def load_dotenv(dotenv_path: pathlib.Path | None = None) -> None:
    """Populate os.environ from a .env file without overriding existing env vars."""
    candidates = (
        [dotenv_path]
        if dotenv_path is not None
        else [
            pathlib.Path.cwd() / ".env",
            pathlib.Path(__file__).resolve().parents[2] / ".env",
        ]
    )
    for path in candidates:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            clean_key = key.strip()
            clean_val = value.strip().strip('"').strip("'")
            if clean_key:
                os.environ.setdefault(clean_key, clean_val)
        return


def main(
    argv: list[str] | None = None,
    transport_factory: Callable[[str, str, str], AtlassianTransport] = UrllibAtlassianTransport,
    *,
    load_env: bool = True,
    dotenv_path: pathlib.Path | None = None,
) -> int:
    if load_env:
        load_dotenv(dotenv_path)

    args = build_parser().parse_args(argv)
    dry_run = not args.apply

    base_url = os.environ.get("ATLASSIAN_BASE_URL", "").strip()
    email = os.environ.get("ATLASSIAN_EMAIL", "").strip()
    api_token = os.environ.get("ATLASSIAN_API_TOKEN", "").strip()

    transport: AtlassianTransport | None = None
    if base_url and email and api_token:
        transport = transport_factory(base_url, email, api_token)
    elif not dry_run:
        print(
            "ERROR: ATLASSIAN_BASE_URL, ATLASSIAN_EMAIL, and ATLASSIAN_API_TOKEN are required with --apply.",
            file=sys.stderr,
        )
        return 2

    report = AtlassianBootstrapper(transport=transport, dry_run=dry_run).run(
        project_key=args.project_key,
        project_name=args.project_name,
        space_key=args.space_key,
        space_name=args.space_name,
    )
    for line in report.actions:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
