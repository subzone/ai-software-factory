"""Role registry and A2A Agent Card builder with least-privilege validation."""

from __future__ import annotations

import pathlib
from typing import Any

from .models import AgentCard, AgentSkill, HITLGateType, RoleConfig

FORBIDDEN_UNFILTERED_PERMISSIONS = frozenset({"merge_pr", "cluster_write", "kubectl_apply"})

GATED_ACTIONS: dict[str, HITLGateType] = {
    "publish_prd": HITLGateType.PRD_APPROVAL,
    "prd_approval": HITLGateType.PRD_APPROVAL,
    "approve_prd": HITLGateType.PRD_APPROVAL,
    "publish_adr": HITLGateType.ADR_APPROVAL,
    "adr_approval": HITLGateType.ADR_APPROVAL,
    "approve_adr": HITLGateType.ADR_APPROVAL,
    "merge_pr": HITLGateType.PR_MERGE,
    "pr_merge": HITLGateType.PR_MERGE,
    "factory_self_update": HITLGateType.FACTORY_SELF_UPDATE,
    "update_factory_gitops": HITLGateType.FACTORY_SELF_UPDATE,
    "budget_override": HITLGateType.BUDGET_OVERRIDE,
    "strategic_pivot": HITLGateType.STRATEGIC_PIVOT,
}


class SecurityPolicyError(ValueError):
    """Raised when a role specification violates factory least-privilege rules."""


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if val.isdigit():
        return int(val)
    return val


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Minimal indentation-based YAML subset parser for roles.yaml when PyYAML is absent."""
    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        lines.append((indent, stripped))

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(lines):
            return {}, idx
        if lines[idx][1].startswith("- "):
            items: list[Any] = []
            list_indent = lines[idx][0]
            while idx < len(lines) and lines[idx][0] == list_indent and lines[idx][1].startswith("- "):
                items.append(_parse_scalar(lines[idx][1][2:]))
                idx += 1
            return items, idx

        mapping: dict[str, Any] = {}
        map_indent = lines[idx][0]
        while idx < len(lines):
            indent, content = lines[idx]
            if indent < min_indent or indent < map_indent:
                break
            if indent > map_indent:
                break
            if content.startswith("- "):
                break
            key, sep, rest = content.partition(":")
            if not sep:
                raise ValueError(f"Invalid YAML line: {content}")
            key = key.strip()
            rest = rest.strip()
            idx += 1
            if rest:
                mapping[key] = _parse_scalar(rest)
            elif idx < len(lines) and (
                lines[idx][0] > indent
                or (lines[idx][0] == indent and lines[idx][1].startswith("- "))
            ):
                child, idx = parse_block(idx, lines[idx][0])
                mapping[key] = child
            else:
                mapping[key] = {}
        return mapping, idx

    parsed, _ = parse_block(0, 0)
    assert isinstance(parsed, dict)
    return parsed


def load_yaml_file(path: str | pathlib.Path) -> dict[str, Any]:
    text = pathlib.Path(path).read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        return _parse_simple_yaml(text)


class RoleRegistry:
    """Loads, validates, and filters AI Software Factory roles and A2A Agent Cards."""

    def __init__(self, roles: dict[str, RoleConfig]) -> None:
        self._roles = roles

    @classmethod
    def from_yaml(
        cls,
        path: str | pathlib.Path,
        active_roles: list[str] | None = None,
    ) -> "RoleRegistry":
        raw = load_yaml_file(path)
        role_map = raw.get("roles", {})
        if not isinstance(role_map, dict):
            raise ValueError("roles.yaml must define a top-level 'roles' mapping")

        parsed: dict[str, RoleConfig] = {}
        selected = {r.strip() for r in active_roles if r.strip()} if active_roles else None

        for role_id, cfg in role_map.items():
            if selected is not None and role_id not in selected:
                continue
            allowed_mcps = tuple(cfg.get("allowed_mcps", []))
            hitl_gates = tuple(cfg.get("hitl_gates", []))
            cls._validate_least_privilege(role_id, allowed_mcps, hitl_gates)
            tools = {str(srv): tuple(str(t) for t in (names or [])) for srv, names in (cfg.get("tools") or {}).items()}
            unknown = set(tools) - set(allowed_mcps)
            if unknown:
                raise ValueError(f"Role '{role_id}' lists tools for MCP servers it may not use: {sorted(unknown)}")
            parsed[role_id] = RoleConfig(
                role=role_id,
                display_name=str(cfg["display_name"]),
                department=str(cfg["department"]),
                model_tier=str(cfg["model_tier"]),
                mattermost_channel=str(cfg["mattermost_channel"]),
                max_turns=int(cfg.get("max_turns", 12)),
                allowed_mcps=allowed_mcps,
                hitl_gates=hitl_gates,
                a2a_peers=tuple(cfg.get("a2a_peers", [])),
                skills=tuple(cfg.get("skills", [])),
                tools=tools,
            )

        if selected is not None:
            missing = selected - set(parsed.keys())
            if missing:
                raise KeyError(f"Unknown roles requested in FACTORY_ROLES: {sorted(missing)}")

        return cls(parsed)

    @staticmethod
    def _validate_least_privilege(
        role_id: str,
        allowed_mcps: tuple[str, ...],
        hitl_gates: tuple[str, ...],
    ) -> None:
        forbidden = set(allowed_mcps) & FORBIDDEN_UNFILTERED_PERMISSIONS
        if forbidden:
            raise SecurityPolicyError(
                f"Role '{role_id}' may not grant unfiltered permissions: {sorted(forbidden)}"
            )
        if ("github" in allowed_mcps or "kubernetes" in allowed_mcps) and not hitl_gates:
            raise SecurityPolicyError(
                f"Role '{role_id}' has code/cluster MCP access without any HITL gate"
            )

    @property
    def role_ids(self) -> list[str]:
        return list(self._roles.keys())

    def get(self, role_id: str) -> RoleConfig | None:
        return self._roles.get(role_id)

    def build_agent_card(self, role_id: str, base_url: str) -> AgentCard:
        cfg = self._roles.get(role_id)
        if cfg is None:
            raise KeyError(f"Role '{role_id}' is not active in this runtime")

        clean_base = base_url.rstrip("/")
        skills = tuple(
            AgentSkill(
                id=skill_id,
                name=skill_id.replace("-", " ").title(),
                description=f"{cfg.display_name} capability: {skill_id}",
                tags=(cfg.department, cfg.model_tier),
            )
            for skill_id in cfg.skills
        )
        return AgentCard(
            name=cfg.display_name,
            description=(
                f"{cfg.display_name} ({cfg.department}) routed via {cfg.model_tier}; "
                f"reports in #{cfg.mattermost_channel}."
            ),
            url=f"{clean_base}/agents/{role_id}/a2a",
            version="0.1.0",
            protocol_version="0.2.5",
            capabilities={
                "streaming": False,
                "pushNotifications": False,
                "stateTransitionHistory": True,
            },
            default_input_modes=("text/plain", "application/json"),
            default_output_modes=("text/plain", "application/json"),
            skills=skills,
            metadata={
                "role": cfg.role,
                "department": cfg.department,
                "model_tier": cfg.model_tier,
                "allowed_mcps": list(cfg.allowed_mcps),
                "hitl_gates": list(cfg.hitl_gates),
                "a2a_peers": list(cfg.a2a_peers),
                "max_turns": cfg.max_turns,
                "mattermost_channel": cfg.mattermost_channel,
            },
        )
