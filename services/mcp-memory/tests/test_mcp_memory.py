from __future__ import annotations

import json
import unittest
from typing import Any

from mcp_memory.app import MCPMemoryRouter
from mcp_memory.store import MemoryBackend


class MCPMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sqlite_backend = MemoryBackend(weaviate_url="", db_path=":memory:")
        self.router = MCPMemoryRouter(self.sqlite_backend)

    def tearDown(self) -> None:
        self.sqlite_backend.close()

    def test_sqlite_store_search_list_and_kind_validation(self) -> None:
        _, stored = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "memory_store",
                        "arguments": {
                            "kind": "adr",
                            "title": "ADR-0001 Istio mTLS",
                            "summary": "Enforce strict mTLS across ai-factory namespace",
                            "source_url": "https://confluence/FACTORY/ADR-0001",
                            "author_role": "cto",
                            "tags": ["istio", "security"],
                        },
                    },
                }
            ).encode(),
        )
        self.assertFalse(stored["result"]["isError"])
        self.assertEqual(stored["result"]["structuredContent"]["backend"], "sqlite")

        _, searched = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "memory_search", "arguments": {"query": "mTLS", "kind": "adr"}},
                }
            ).encode(),
        )
        self.assertEqual(searched["result"]["structuredContent"]["count"], 1)

        _, recent = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "memory_list_recent", "arguments": {"limit": 5}},
                }
            ).encode(),
        )
        self.assertEqual(recent["result"]["structuredContent"]["count"], 1)

        # Invalid kind returns MCP error result
        _, bad = self.router.handle(
            "POST",
            "/mcp",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "memory_store",
                        "arguments": {"kind": "gossip", "title": "bad", "summary": "bad"},
                    },
                }
            ).encode(),
        )
        self.assertTrue(bad["result"]["isError"])

    def test_weaviate_primary_integration_when_reachable(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_http(
            method: str,
            url: str,
            headers: dict[str, str],
            payload: dict[str, Any] | None,
            timeout: int,
        ) -> tuple[int, Any]:
            calls.append((method, url))
            if url.endswith("/v1/objects"):
                return 200, {"id": payload["id"]}  # type: ignore[index]
            if url.endswith("/v1/graphql"):
                return 200, {
                    "data": {
                        "Get": {
                            "FactoryMemory": [
                                {"kind": "prd", "title": "PRD-01 Auth", "summary": "OAuth2"}
                            ]
                        }
                    }
                }
            return 404, {}

        weav_backend = MemoryBackend(
            weaviate_url="http://weaviate:8080",
            db_path=":memory:",
            transport=fake_http,
        )
        try:
            out = weav_backend.store(kind="prd", title="PRD-01 Auth", summary="OAuth2")
            self.assertEqual(out["backend"], "weaviate")
            found = weav_backend.search(query="OAuth2", kind="prd")
            self.assertEqual(found["backend"], "weaviate")
            self.assertEqual(found["count"], 1)
        finally:
            weav_backend.close()


if __name__ == "__main__":
    unittest.main()
