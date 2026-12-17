"""Mattermost <-> A2A bridge package."""

from .app import BridgeRouter, parse_human_command
from .client import MattermostClient, ThreadStore, build_hitl_attachments

__all__ = [
    "BridgeRouter",
    "MattermostClient",
    "ThreadStore",
    "build_hitl_attachments",
    "parse_human_command",
]
