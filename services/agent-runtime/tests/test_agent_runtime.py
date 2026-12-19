from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from ai_factory.app import FactoryRouter
from ai_factory.models import TaskState
from ai_factory.registry import RoleRegistry, SecurityPolicyError

ROLES_YAML = pathlib.Path(__file__).resolve().parents[1] / "roles.yaml"


class AgentRuntimeTests(unittest.TestCase):
    def test_loads_all_roles(self) -> None:
        registry = RoleRegistry.from_yaml(ROLES_YAML)
        expected = {
            "ceo",
            "cfo",
            "cto",
            "research-analyst",
            "product-manager",
            "pm-orchestrator",
            "developer",
            "qa",
            "security",
            "devops",
            "sre",
        }
        self.assertEqual(set(registry.role_ids), expected)

    def test_department_filtering_via_active_roles(self) -> None:
        registry = RoleRegistry.from_yaml(ROLES_YAML, active_roles=["devops", "sre"])
        self.assertEqual(set(registry.role_ids), {"devops", "sre"})
        self.assertIsNone(registry.get("ceo"))

    def test_agent_cards_conform_to_a2a_schema(self) -> None:
        registry = RoleRegistry.from_yaml(ROLES_YAML)
        for role_id in registry.role_ids:
            card = registry.build_agent_card(role_id, "http://ai-factory-test:8080").to_dict()
            self.assertIn("name", card)
            self.assertIn("description", card)
            self.assertEqual(card["url"], f"http://ai-factory-test:8080/agents/{role_id}/a2a")
            self.assertEqual(card["protocolVersion"], "0.2.5")
            self.assertTrue(len(card["skills"]) >= 1)
            self.assertIn("hitl_gates", card["metadata"])

    def test_least_privilege_rejects_unfiltered_merge_or_cluster_write(self) -> None:
        bad_yaml = """roles:
  rogue:
    display_name: Rogue
    department: engineering
    model_tier: tier-coder
    mattermost_channel: engineering
    allowed_mcps:
      - merge_pr
    hitl_gates:
      - pr_merge
"""
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
            handle.write(bad_yaml)
            tmp_path = handle.name
        try:
            with self.assertRaises(SecurityPolicyError):
                RoleRegistry.from_yaml(tmp_path)
        finally:
            pathlib.Path(tmp_path).unlink(missing_ok=True)

    def test_router_healthz_cards_and_hitl_gate_enforcement(self) -> None:
        registry = RoleRegistry.from_yaml(ROLES_YAML)
        router = FactoryRouter(registry=registry, base_url="http://localhost:8080")

        status, health = router.handle("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(len(health["active_roles"]), 11)

        status, card = router.handle("GET", "/agents/sre/.well-known/agent-card.json")
        self.assertEqual(status, 200)
        self.assertEqual(card["metadata"]["role"], "sre")

        # Non-gated task submits normally
        status, resp = router.handle(
            "POST",
            "/agents/developer/a2a",
            json.dumps({"jsonrpc": "2.0", "id": "1", "method": "message/send", "params": {"action": "implement_feature"}}).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(resp["result"]["status"]["state"], TaskState.SUBMITTED.value)
        self.assertFalse(resp["result"]["metadata"]["hitl"]["required"])

        # Gated operation pauses in input-required
        status, gated_resp = router.handle(
            "POST",
            "/agents/cto/a2a",
            json.dumps({"jsonrpc": "2.0", "id": "2", "method": "message/send", "params": {"action": "publish_adr"}}).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(gated_resp["result"]["status"]["state"], TaskState.INPUT_REQUIRED.value)
        self.assertTrue(gated_resp["result"]["metadata"]["hitl"]["required"])
        self.assertEqual(gated_resp["result"]["metadata"]["hitl"]["gate"], "adr_approval")

    def test_parses_helm_toyaml_unindented_lists(self) -> None:
        helm_yaml = """roles:
  ceo:
    a2a_peers:
    - cto
    - cfo
    allowed_mcps:
    - atlassian
    department: exec-product
    display_name: CEO Agent
    hitl_gates:
    - budget_override
    mattermost_channel: exec-decisions
    max_turns: 12
    model_tier: tier-architect
    skills:
    - roadmap-prioritization
"""
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
            handle.write(helm_yaml)
            tmp_path = handle.name
        try:
            registry = RoleRegistry.from_yaml(tmp_path)
            ceo = registry.get("ceo")
            self.assertIsNotNone(ceo)
            assert ceo is not None
            self.assertEqual(ceo.display_name, "CEO Agent")
            self.assertEqual(ceo.a2a_peers, ("cto", "cfo"))
            self.assertEqual(ceo.allowed_mcps, ("atlassian",))
        finally:
            pathlib.Path(tmp_path).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
