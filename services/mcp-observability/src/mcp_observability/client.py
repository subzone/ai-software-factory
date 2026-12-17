"""Read-only HTTP clients for Prometheus, Alertmanager, Loki, and ArgoCD."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

MAX_LOG_BYTES = 16384
MAX_SERIES = 50

GetTransportFn = Callable[[str, dict[str, str], int], tuple[int, Any]]


def _urllib_get(url: str, headers: dict[str, str], timeout: int) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {"error": body}


def truncate_log_lines(lines: list[str], max_bytes: int = MAX_LOG_BYTES) -> tuple[str, bool]:
    joined = "\n".join(lines)
    encoded = joined.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return joined, False
    marker = "\n...[truncated to 16KB limit]..."
    keep = max_bytes - len(marker.encode("utf-8"))
    return encoded[-keep:].decode("utf-8", errors="ignore") + marker, True


class ObservabilityClient:
    """Strictly read-only telemetry client (GET only) with context-window protections."""

    def __init__(
        self,
        *,
        prometheus_url: str,
        alertmanager_url: str,
        loki_url: str,
        argocd_url: str,
        argocd_token: str = "",
        transport: GetTransportFn | None = None,
        timeout: int = 15,
    ) -> None:
        self.prometheus_url = prometheus_url.rstrip("/")
        self.alertmanager_url = alertmanager_url.rstrip("/")
        self.loki_url = loki_url.rstrip("/")
        self.argocd_url = argocd_url.rstrip("/")
        self.argocd_token = argocd_token
        self._transport = transport or _urllib_get
        self._timeout = timeout

    def _get(self, url: str, headers: dict[str, str] | None = None) -> Any:
        hdrs = {"Accept": "application/json", **(headers or {})}
        status, body = self._transport(url, hdrs, self._timeout)
        if status >= 400:
            raise RuntimeError(f"GET {url} failed ({status}): {body}")
        return body

    def prom_query(self, query: str, time_ts: str | None = None) -> dict[str, Any]:
        params: dict[str, str] = {"query": query}
        if time_ts:
            params["time"] = time_ts
        url = f"{self.prometheus_url}/api/v1/query?{urllib.parse.urlencode(params)}"
        body = self._get(url)
        data = body.get("data") or {}
        results = list(data.get("result") or [])
        truncated = len(results) > MAX_SERIES
        return {
            "status": body.get("status", "success"),
            "resultType": data.get("resultType", "vector"),
            "series_count": min(len(results), MAX_SERIES),
            "truncated": truncated,
            "result": results[:MAX_SERIES],
        }

    def prom_query_range(
        self,
        query: str,
        start: str,
        end: str,
        step: str = "60s",
    ) -> dict[str, Any]:
        params = {"query": query, "start": start, "end": end, "step": step}
        url = f"{self.prometheus_url}/api/v1/query_range?{urllib.parse.urlencode(params)}"
        body = self._get(url)
        data = body.get("data") or {}
        results = list(data.get("result") or [])
        truncated = len(results) > MAX_SERIES
        return {
            "status": body.get("status", "success"),
            "resultType": data.get("resultType", "matrix"),
            "series_count": min(len(results), MAX_SERIES),
            "truncated": truncated,
            "result": results[:MAX_SERIES],
        }

    def alertmanager_list_alerts(
        self,
        *,
        severity: str | None = None,
        namespace: str | None = None,
        alertname: str | None = None,
        active_only: bool = True,
    ) -> dict[str, Any]:
        params = {"active": "true"} if active_only else {}
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        url = f"{self.alertmanager_url}/api/v2/alerts{qs}"
        raw_alerts = self._get(url)
        if not isinstance(raw_alerts, list):
            raw_alerts = []

        summaries: list[dict[str, Any]] = []
        for item in raw_alerts:
            labels = item.get("labels") or {}
            annotations = item.get("annotations") or {}
            state = str((item.get("status") or {}).get("state") or "active")
            if active_only and state != "active":
                continue
            if severity and labels.get("severity") != severity:
                continue
            if namespace and labels.get("namespace") != namespace:
                continue
            if alertname and labels.get("alertname") != alertname:
                continue
            summaries.append(
                {
                    "fingerprint": item.get("fingerprint", ""),
                    "alertname": labels.get("alertname", ""),
                    "severity": labels.get("severity", ""),
                    "namespace": labels.get("namespace", ""),
                    "pod": labels.get("pod", ""),
                    "state": state,
                    "summary": annotations.get("summary") or annotations.get("description") or "",
                    "startsAt": item.get("startsAt", ""),
                }
            )
        return {"count": len(summaries), "alerts": summaries}

    def loki_query_logs(
        self,
        query: str,
        limit: int = 100,
        since_minutes: int = 30,
    ) -> dict[str, Any]:
        end_ns = int(time.time() * 1_000_000_000)
        start_ns = end_ns - (max(1, int(since_minutes)) * 60 * 1_000_000_000)
        params = {
            "query": query,
            "limit": str(max(1, min(int(limit), 500))),
            "start": str(start_ns),
            "end": str(end_ns),
        }
        url = f"{self.loki_url}/loki/api/v1/query_range?{urllib.parse.urlencode(params)}"
        body = self._get(url)
        streams = (body.get("data") or {}).get("result") or []

        lines: list[str] = []
        for stream in streams:
            labels = stream.get("stream") or {}
            pod = labels.get("pod") or labels.get("app") or ""
            for ts, line in stream.get("values") or []:
                prefix = f"[{pod}] " if pod else ""
                lines.append(f"{ts} {prefix}{line}")

        text, truncated = truncate_log_lines(lines)
        return {
            "line_count": len(lines),
            "truncated": truncated,
            "logs": text,
        }

    def argocd_list_apps(
        self,
        *,
        health_status: str | None = None,
        sync_status: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.argocd_token}"} if self.argocd_token else {}
        url = f"{self.argocd_url}/api/v1/applications"
        body = self._get(url, headers=headers)
        items = body.get("items") or []
        apps: list[dict[str, Any]] = []
        for app in items:
            meta = app.get("metadata") or {}
            status = app.get("status") or {}
            health = str((status.get("health") or {}).get("status") or "Unknown")
            sync = status.get("sync") or {}
            sync_st = str(sync.get("status") or "Unknown")
            if health_status and health != health_status:
                continue
            if sync_status and sync_st != sync_status:
                continue
            apps.append(
                {
                    "name": meta.get("name", ""),
                    "namespace": ((app.get("spec") or {}).get("destination") or {}).get("namespace", ""),
                    "sync_status": sync_st,
                    "health_status": health,
                    "revision": sync.get("revision", ""),
                }
            )
        return {"count": len(apps), "applications": apps}

    def argocd_get_app(self, name: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.argocd_token}"} if self.argocd_token else {}
        url = f"{self.argocd_url}/api/v1/applications/{urllib.parse.quote(name)}"
        app = self._get(url, headers=headers)
        status = app.get("status") or {}
        resources = status.get("resources") or []
        unhealthy_resources = [
            {
                "kind": r.get("kind", ""),
                "name": r.get("name", ""),
                "namespace": r.get("namespace", ""),
                "status": r.get("status", ""),
                "health": (r.get("health") or {}).get("status", ""),
                "message": (r.get("health") or {}).get("message", ""),
            }
            for r in resources
            if r.get("status") not in {None, "Synced"}
            or ((r.get("health") or {}).get("status") not in {None, "Healthy"})
        ]
        return {
            "name": (app.get("metadata") or {}).get("name", name),
            "sync_status": (status.get("sync") or {}).get("status", "Unknown"),
            "health_status": (status.get("health") or {}).get("status", "Unknown"),
            "operation_phase": ((status.get("operationState") or {}).get("phase") or ""),
            "conditions": status.get("conditions") or [],
            "degraded_or_out_of_sync_resources": unhealthy_resources,
        }
