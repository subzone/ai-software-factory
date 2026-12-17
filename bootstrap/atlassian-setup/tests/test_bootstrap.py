from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from bootstrap_atlassian import AtlassianBootstrapper, DEFAULT_CONFLUENCE_TREE, main


class FakeAtlassianTransport:
    def __init__(self, existing_projects: set[str] | None = None, existing_spaces: set[str] | None = None, existing_pages: dict[str, str] | None = None) -> None:
        self.existing_projects = set(existing_projects or set())
        self.existing_spaces = set(existing_spaces or set())
        self.existing_pages = dict(existing_pages or {})
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self._next_id = 100

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append((method, path, payload))
        if method == "GET" and path.startswith("/rest/api/3/project/"):
            key = path.rsplit("/", 1)[-1]
            return (200, {"key": key}) if key in self.existing_projects else (404, {})
        if method == "GET" and path == "/rest/api/3/myself":
            return 200, {"accountId": "acc-123"}
        if method == "POST" and path == "/rest/api/3/project":
            assert payload is not None
            self.existing_projects.add(payload["key"])
            return 201, {"key": payload["key"]}
        if method == "GET" and path.startswith("/wiki/rest/api/space/"):
            key = path.rsplit("/", 1)[-1]
            return (200, {"key": key}) if key in self.existing_spaces else (404, {})
        if method == "POST" and path == "/wiki/rest/api/space":
            assert payload is not None
            self.existing_spaces.add(payload["key"])
            return 200, {"key": payload["key"]}
        if method == "GET" and path.startswith("/wiki/rest/api/content?"):
            from urllib.parse import parse_qs, urlparse

            title = parse_qs(urlparse(path).query).get("title", [""])[0]
            if title in self.existing_pages:
                return 200, {"results": [{"id": self.existing_pages[title], "title": title}]}
            return 200, {"results": []}
        if method == "POST" and path == "/wiki/rest/api/content":
            assert payload is not None
            self._next_id += 1
            pid = str(self._next_id)
            self.existing_pages[payload["title"]] = pid
            return 200, {"id": pid, "title": payload["title"]}
        raise AssertionError(f"Unhandled request: {method} {path}")


class BootstrapAtlassianTests(unittest.TestCase):
    def test_offline_dry_run_without_env_returns_plan(self) -> None:
        report = AtlassianBootstrapper(transport=None, dry_run=True).run()
        self.assertTrue(report.dry_run)
        self.assertTrue(any("FACT" in a for a in report.actions))
        self.assertTrue(any("FACTORY" in a for a in report.actions))
        self.assertTrue(any("PRD Template" in a for a in report.actions))
        self.assertTrue(any("ADR-0001" in a for a in report.actions))

    def test_apply_creates_missing_project_space_and_pages_then_is_idempotent(self) -> None:
        transport = FakeAtlassianTransport()
        first = AtlassianBootstrapper(transport=transport, dry_run=False).run()
        self.assertIn("CREATED: Jira project FACT", first.actions)
        self.assertIn("CREATED: Confluence space FACTORY", first.actions)
        created_pages = [a for a in first.actions if a.startswith("CREATED: Confluence page")]
        # 5 top-level + 4 children = 9 pages
        self.assertEqual(len(created_pages), 9)

        # Second run should create nothing
        transport.calls.clear()
        second = AtlassianBootstrapper(transport=transport, dry_run=False).run()
        self.assertFalse(any(a.startswith("CREATED:") for a in second.actions))
        self.assertFalse(any(m == "POST" for m, _, _ in transport.calls))
        self.assertIn("EXISTS: Jira project FACT", second.actions)
        self.assertIn("EXISTS: Confluence space FACTORY", second.actions)

    def test_apply_without_credentials_exits_nonzero(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            rc = main(["--apply"], load_env=False)
        self.assertEqual(rc, 2)

    def test_main_autoloads_dotenv_file(self) -> None:
        transport = FakeAtlassianTransport(existing_projects={"KAN"}, existing_spaces={"FACTORY"})
        seen: list[tuple[str, str, str]] = []

        def fake_factory(base_url: str, email: str, token: str) -> FakeAtlassianTransport:
            seen.append((base_url, email, token))
            return transport

        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = pathlib.Path(tmpdir) / ".env"
            env_file.write_text(
                "ATLASSIAN_BASE_URL=https://example.atlassian.net\n"
                "ATLASSIAN_EMAIL=bot@example.com\n"
                "ATLASSIAN_API_TOKEN=tok-123\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                rc = main(
                    ["--apply", "--project-key", "KAN", "--space-key", "FACTORY"],
                    transport_factory=fake_factory,
                    dotenv_path=env_file,
                )
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [("https://example.atlassian.net", "bot@example.com", "tok-123")])

    def test_default_tree_has_five_top_level_sections(self) -> None:
        self.assertEqual(len(DEFAULT_CONFLUENCE_TREE), 5)


if __name__ == "__main__":
    unittest.main()
