"""Core A2A and HITL data models."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class TaskState(StrEnum):
    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input-required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class HITLGateType(StrEnum):
    PRD_APPROVAL = "prd_approval"
    ADR_APPROVAL = "adr_approval"
    PR_MERGE = "pr_merge"
    FACTORY_SELF_UPDATE = "factory_self_update"
    BUDGET_OVERRIDE = "budget_override"
    STRATEGIC_PIVOT = "strategic_pivot"


@dataclass(frozen=True)
class AgentSkill:
    id: str
    name: str
    description: str
    tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class RoleConfig:
    role: str
    display_name: str
    department: str
    model_tier: str
    mattermost_channel: str
    max_turns: int
    allowed_mcps: tuple[str, ...] = ()
    hitl_gates: tuple[str, ...] = ()
    a2a_peers: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    # Optional per-server tool allowlist: {"github": ("get_file_contents", ...)}. A server named here
    # offers only these tools to the role; other servers use the global defaults.
    tools: dict[str, tuple[str, ...]] = field(default_factory=dict, hash=False, compare=False)


@dataclass(frozen=True)
class AgentCard:
    name: str
    description: str
    url: str
    version: str
    protocol_version: str
    capabilities: dict[str, bool]
    default_input_modes: tuple[str, ...]
    default_output_modes: tuple[str, ...]
    skills: tuple[AgentSkill, ...]
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["protocolVersion"] = payload.pop("protocol_version")
        payload["defaultInputModes"] = list(payload.pop("default_input_modes"))
        payload["defaultOutputModes"] = list(payload.pop("default_output_modes"))
        payload["skills"] = [skill.to_dict() for skill in self.skills]
        return payload
