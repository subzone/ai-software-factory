"""Ephemeral Argo Workflow & Kubernetes Job sandbox builder and runner."""

from __future__ import annotations

import json
import os
import pathlib
import re
import ssl
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable

MAX_LOG_BYTES = 16384
MAX_DEADLINE_SECONDS = 1800
SAFE_BRANCH_RE = re.compile(r"^(ai|feat|fix|chore|qa)/[a-zA-Z0-9._/-]+$")

KubeTransportFn = Callable[
    [str, str, dict[str, Any] | None, dict[str, str], int], tuple[int, Any]
]


class SandboxSecurityError(ValueError):
    """Raised when a sandbox request violates branch, namespace, or resource guardrails."""


def validate_branch_name(branch: str) -> str:
    clean = branch.strip()
    if clean in {"main", "master"}:
        raise SandboxSecurityError(
            f"Branch '{clean}' is protected; sandboxes may only target ai/*, feat/*, fix/*, chore/*, or qa/*."
        )
    if not SAFE_BRANCH_RE.match(clean):
        raise SandboxSecurityError(
            f"Invalid branch '{clean}'. Must match ^(ai|feat|fix|chore|qa)/[a-zA-Z0-9._/-]+$"
        )
    return clean


def _cap_deadline(seconds: int | None) -> int:
    val = int(seconds if seconds is not None else 600)
    if val <= 0 or val > MAX_DEADLINE_SECONDS:
        raise SandboxSecurityError(
            f"activeDeadlineSeconds={val} must be between 1 and {MAX_DEADLINE_SECONDS}"
        )
    return val


def _base_security_context() -> dict[str, Any]:
    return {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
    }


def _base_resources() -> dict[str, Any]:
    return {
        "requests": {"cpu": "100m", "memory": "128Mi"},
        "limits": {"cpu": "1000m", "memory": "1Gi"},
    }


def build_argo_workflow_manifest(
    *,
    name: str,
    namespace: str,
    repo_url: str,
    branch: str,
    command: list[str],
    image: str = "python:3.12-slim",
    deadline_seconds: int = 600,
    ttl_seconds: int = 600,
) -> dict[str, Any]:
    safe_branch = validate_branch_name(branch)
    capped_deadline = _cap_deadline(deadline_seconds)
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Workflow",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {
                "app.kubernetes.io/part-of": "ai-software-factory",
                "ai-factory/sandbox": "true",
            },
        },
        "spec": {
            "entrypoint": "run-sandbox",
            "activeDeadlineSeconds": capped_deadline,
            "ttlStrategy": {
                "secondsAfterCompletion": ttl_seconds,
                "secondsAfterSuccess": ttl_seconds,
                "secondsAfterFailure": ttl_seconds,
            },
            "podMetadata": {
                "annotations": {"sidecar.istio.io/inject": "false"},
            },
            "templates": [
                {
                    "name": "run-sandbox",
                    "container": {
                        "image": image,
                        "command": command,
                        "env": [
                            {"name": "SANDBOX_REPO_URL", "value": repo_url},
                            {"name": "SANDBOX_BRANCH", "value": safe_branch},
                        ],
                        "securityContext": _base_security_context(),
                        "resources": _base_resources(),
                    },
                }
            ],
        },
    }


def build_k8s_job_manifest(
    *,
    name: str,
    namespace: str,
    repo_url: str,
    branch: str,
    command: list[str],
    image: str = "python:3.12-slim",
    deadline_seconds: int = 600,
    ttl_seconds: int = 600,
) -> dict[str, Any]:
    safe_branch = validate_branch_name(branch)
    capped_deadline = _cap_deadline(deadline_seconds)
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {
                "app.kubernetes.io/part-of": "ai-software-factory",
                "ai-factory/sandbox": "true",
            },
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": capped_deadline,
            "ttlSecondsAfterFinished": ttl_seconds,
            "template": {
                "metadata": {
                    "annotations": {"sidecar.istio.io/inject": "false"},
                },
                "spec": {
                    "restartPolicy": "Never",
                    "containers": [
                        {
                            "name": "sandbox",
                            "image": image,
                            "command": command,
                            "env": [
                                {"name": "SANDBOX_REPO_URL", "value": repo_url},
                                {"name": "SANDBOX_BRANCH", "value": safe_branch},
                            ],
                            "securityContext": _base_security_context(),
                            "resources": _base_resources(),
                        }
                    ],
                },
            },
        },
    }


def truncate_logs(raw: str, max_bytes: int = MAX_LOG_BYTES) -> str:
    encoded = raw.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return raw
    marker = "\n...[truncated to 16KB limit]..."
    keep = max_bytes - len(marker.encode("utf-8"))
    return encoded[-keep:].decode("utf-8", errors="ignore") + marker


class KubernetesSandboxRunner:
    """Submits, polls, fetches logs, and cleans up sandboxes in ai-factory-sandboxes."""

    def __init__(
        self,
        *,
        namespace: str = "ai-factory-sandboxes",
        mode: str = "argo-workflow",
        default_image: str = "python:3.12-slim",
        ttl_seconds: int = 600,
        kube_api_url: str | None = None,
        token: str | None = None,
        ca_cert_path: str | None = None,
        transport: KubeTransportFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._sleep = sleep_fn
        self.namespace = namespace
        self.mode = mode
        self.default_image = default_image
        self.ttl_seconds = ttl_seconds
        self.kube_api_url = (
            kube_api_url
            or f"https://{os.environ.get('KUBERNETES_SERVICE_HOST', 'kubernetes.default.svc')}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"
        ).rstrip("/")
        self._token = token
        self._ca_cert_path = ca_cert_path or "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
        self._transport = transport or self._urllib_kube

    def _read_token(self) -> str:
        if self._token is not None:
            return self._token
        token_file = pathlib.Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
        if token_file.exists():
            return token_file.read_text(encoding="utf-8").strip()
        return ""

    def _urllib_kube(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
        headers: dict[str, str],
        timeout: int,
    ) -> tuple[int, Any]:
        url = f"{self.kube_api_url}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        ctx = None
        if pathlib.Path(self._ca_cert_path).exists():
            ctx = ssl.create_default_context(cafile=self._ca_cert_path)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if resp.headers.get("Content-Type", "").startswith("application/json"):
                    return resp.status, json.loads(raw) if raw else {}
                try:
                    return resp.status, json.loads(raw) if raw.strip().startswith("{") else raw
                except json.JSONDecodeError:
                    return resp.status, raw
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            return exc.code, {"error": body}

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        tok = self._read_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return headers

    def _assert_namespace(self, namespace: str | None) -> str:
        ns = namespace or self.namespace
        if ns != self.namespace:
            raise SandboxSecurityError(
                f"Sandboxes may only run in '{self.namespace}', got '{ns}'."
            )
        return ns

    def submit(
        self,
        *,
        repo_url: str,
        branch: str,
        command: list[str] | str,
        image: str | None = None,
        namespace: str | None = None,
        deadline_seconds: int = 600,
        mode: str | None = None,
    ) -> dict[str, Any]:
        ns = self._assert_namespace(namespace)
        cmd = ["sh", "-lc", command] if isinstance(command, str) else list(command)
        run_id = f"sbx-{uuid.uuid4().hex[:10]}"
        chosen_mode = mode or self.mode
        chosen_image = image or self.default_image

        if chosen_mode == "k8s-job":
            manifest = build_k8s_job_manifest(
                name=run_id,
                namespace=ns,
                repo_url=repo_url,
                branch=branch,
                command=cmd,
                image=chosen_image,
                deadline_seconds=deadline_seconds,
                ttl_seconds=self.ttl_seconds,
            )
            api_path = f"/apis/batch/v1/namespaces/{ns}/jobs"
        else:
            manifest = build_argo_workflow_manifest(
                name=run_id,
                namespace=ns,
                repo_url=repo_url,
                branch=branch,
                command=cmd,
                image=chosen_image,
                deadline_seconds=deadline_seconds,
                ttl_seconds=self.ttl_seconds,
            )
            api_path = f"/apis/argoproj.io/v1alpha1/namespaces/{ns}/workflows"

        status, body = self._transport("POST", api_path, manifest, self._headers(), 15)
        if status >= 400:
            raise RuntimeError(f"Sandbox submission failed ({status}): {body}")
        return {
            "run_id": run_id,
            "namespace": ns,
            "mode": chosen_mode,
            "branch": branch,
            "manifest": manifest,
        }

    FINISHED_PHASES = ("Succeeded", "Failed", "Error")

    def _status_once(self, run_id: str, chosen_mode: str) -> dict[str, Any]:
        if chosen_mode == "k8s-job":
            api_path = f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{run_id}"
        else:
            api_path = f"/apis/argoproj.io/v1alpha1/namespaces/{self.namespace}/workflows/{run_id}"
        code, body = self._transport("GET", api_path, None, self._headers(), 15)
        if code >= 400:
            raise RuntimeError(f"Sandbox status lookup failed ({code}): {body}")
        return body.get("status") or {} if isinstance(body, dict) else {}

    def status(
        self, *, run_id: str, mode: str | None = None, wait_seconds: float = 0
    ) -> dict[str, Any]:
        """Phase of a run. Waits up to wait_seconds for it to finish; a finished run
        includes the tail of its output, so the caller sees why tests failed."""
        chosen_mode = mode or self.mode
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        while True:
            st = self._status_once(run_id, chosen_mode)
            phase = st.get("phase") or (
                "Succeeded" if st.get("succeeded") else ("Failed" if st.get("failed") else "Running")
            )
            if phase in self.FINISHED_PHASES or time.monotonic() >= deadline:
                break
            self._sleep(min(5.0, max(0.0, deadline - time.monotonic())))
        out: dict[str, Any] = {
            "run_id": run_id,
            "namespace": self.namespace,
            "phase": phase,
            "finished": phase in self.FINISHED_PHASES,
            "message": st.get("message"),
        }
        if out["finished"]:
            try:
                out["logs_tail"] = self.logs(run_id=run_id, mode=chosen_mode, tail_lines=120)["logs"]
            except RuntimeError as exc:
                out["logs_tail"] = f"(logs unavailable: {exc})"
        else:
            out["hint"] = "Still running; call sandbox_get_status again (it waits up to 25s)."
        keys = ("phase", "message", "startedAt", "finishedAt", "progress", "succeeded", "failed")
        out["raw_status"] = {k: st.get(k) for k in keys if st.get(k) is not None}
        return out

    def logs(
        self,
        *,
        run_id: str,
        pod_name: str | None = None,
        mode: str | None = None,
        tail_lines: int = 300,
    ) -> dict[str, Any]:
        chosen_mode = mode or self.mode
        # Argo workflow pods run "wait" + "main"; job pods run "sandbox". The log API
        # needs a container name when a pod has more than one.
        container = "sandbox" if chosen_mode == "k8s-job" else "main"
        target_pod = pod_name or run_id
        if not pod_name:
            selector = (
                f"job-name%3D{run_id}"
                if chosen_mode == "k8s-job"
                else f"workflows.argoproj.io/workflow%3D{run_id}"
            )
            code, pod_list = self._transport(
                "GET",
                f"/api/v1/namespaces/{self.namespace}/pods?labelSelector={selector}",
                None,
                self._headers(),
                15,
            )
            if code < 400 and isinstance(pod_list, dict):
                items = pod_list.get("items") or []
                if items:
                    target_pod = str(items[0]["metadata"]["name"])
                    spec = items[0].get("spec") or {}
                    names = [c.get("name") for c in spec.get("containers") or []]
                    if names and container not in names:
                        container = str(names[-1])
        code, raw = self._transport(
            "GET",
            f"/api/v1/namespaces/{self.namespace}/pods/{target_pod}/log"
            f"?container={container}&tailLines={max(1, int(tail_lines))}",
            None,
            self._headers(),
            15,
        )
        if code == 404:
            raise RuntimeError(
                f"Sandbox pod for '{run_id}' no longer exists (cleaned up after "
                f"{self.ttl_seconds}s); start a new sandbox run to see output."
            )
        if code >= 400:
            raise RuntimeError(f"Sandbox log fetch failed ({code}): {raw}")
        text = raw if isinstance(raw, str) else json.dumps(raw)
        return {"run_id": run_id, "pod": target_pod, "container": container, "logs": truncate_logs(text)}

    def cleanup(self, *, run_id: str, mode: str | None = None) -> dict[str, Any]:
        chosen_mode = mode or self.mode
        if chosen_mode == "k8s-job":
            api_path = f"/apis/batch/v1/namespaces/{self.namespace}/jobs/{run_id}"
        else:
            api_path = f"/apis/argoproj.io/v1alpha1/namespaces/{self.namespace}/workflows/{run_id}"
        code, body = self._transport("DELETE", api_path, None, self._headers(), 15)
        if code >= 400 and code != 404:
            raise RuntimeError(f"Sandbox cleanup failed ({code}): {body}")
        return {"run_id": run_id, "namespace": self.namespace, "deleted": True}
