"""Read-only observability MCP server for Prometheus, Alertmanager, Loki, and ArgoCD."""

from .app import MCPObservabilityRouter
from .client import MAX_LOG_BYTES, MAX_SERIES, ObservabilityClient

__all__ = [
    "MAX_LOG_BYTES",
    "MAX_SERIES",
    "MCPObservabilityRouter",
    "ObservabilityClient",
]
