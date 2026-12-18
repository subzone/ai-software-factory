"""Security scanners (secrets, SAST, Trivy) and FinOps auditors (Infracost, LiteLLM quotas)."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

MAX_FINDINGS = 50
DEFAULT_BUDGET_THRESHOLD_USD = 25.0

CmdRunnerFn = Callable[[list[str]], tuple[int, str, str]]
HttpGetFn = Callable[[str, dict[str, str], int], tuple[int, Any]]

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("aws-access-key", re.compile(r"AKIA[0-9A-Z]{16}"), "CRITICAL"),
    ("github-pat", re.compile(r"(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), "CRITICAL"),
    ("api-key-sk", re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "HIGH"),
    ("private-key-pem", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"), "CRITICAL"),
)


def redact_secret(value: str) -> str:
    clean = value.strip()
    if len(clean) <= 8:
        return "***REDACTED***"
    return f"{clean[:4]}...***REDACTED***...{clean[-2:]}"


def _default_cmd_runner(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)
    return proc.returncode, proc.stdout, proc.stderr


def _default_http_get(url: str, headers: dict[str, str], timeout: int) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {"error": body}


class SecurityFinOpsClient:
    """Runs AppSec scans and FinOps/quota checks with redacted, bounded outputs."""

    def __init__(
        self,
        *,
        prometheus_url: str = "http://prometheus-server.prometheus.svc.cluster.local:80",
        litellm_url: str = "http://litellm.ollama.svc.cluster.local:4000",
        litellm_api_key: str = "",
        default_budget_threshold_usd: float = DEFAULT_BUDGET_THRESHOLD_USD,
        cmd_runner: CmdRunnerFn | None = None,
        http_get: HttpGetFn | None = None,
        which_fn: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self.prometheus_url = prometheus_url.rstrip("/")
        self.litellm_url = litellm_url.rstrip("/")
        self.litellm_api_key = litellm_api_key
        self.default_budget_threshold_usd = default_budget_threshold_usd
        self._run = cmd_runner or _default_cmd_runner
        self._get = http_get or _default_http_get
        self._which = which_fn

    def security_scan_secrets(
        self,
        *,
        text: str = "",
        target_path: str = "",
    ) -> dict[str, Any]:
        findings: list[dict[str, Any]] = []
        if target_path and self._which("gitleaks"):
            code, stdout, _ = self._run(
                ["gitleaks", "detect", "--source", target_path, "--report-format", "json", "--report-path", "-"]
            )
            if stdout.strip().startswith("["):
                for item in json.loads(stdout)[:MAX_FINDINGS]:
                    findings.append(
                        {
                            "rule": str(item.get("RuleID") or "gitleaks"),
                            "file": str(item.get("File") or target_path),
                            "line": int(item.get("StartLine") or 0),
                            "severity": "CRITICAL",
                            "redacted_match": redact_secret(str(item.get("Secret") or "")),
                        }
                    )
            elif code not in {0, 1}:
                raise RuntimeError(f"gitleaks exited with code {code}")
            return {"count": len(findings), "blocked": len(findings) > 0, "findings": findings}

        sources: list[tuple[str, str]] = []
        if text:
            sources.append(("<inline>", text))
        if target_path:
            p = pathlib.Path(target_path)
            if p.is_file():
                sources.append((str(p), p.read_text(encoding="utf-8", errors="replace")))
            elif p.is_dir():
                for child in sorted(p.rglob("*")):
                    if child.is_file() and child.stat().st_size <= 512_000:
                        sources.append((str(child), child.read_text(encoding="utf-8", errors="replace")))

        for filename, content in sources:
            for line_no, line in enumerate(content.splitlines(), start=1):
                for rule, pattern, severity in SECRET_PATTERNS:
                    for match in pattern.finditer(line):
                        findings.append(
                            {
                                "rule": rule,
                                "file": filename,
                                "line": line_no,
                                "severity": severity,
                                "redacted_match": redact_secret(match.group(0)),
                            }
                        )
                        if len(findings) >= MAX_FINDINGS:
                            return {"count": len(findings), "blocked": True, "findings": findings}

        return {"count": len(findings), "blocked": len(findings) > 0, "findings": findings}

    def security_scan_sast(self, *, target_path: str) -> dict[str, Any]:
        code, stdout, stderr = self._run(["semgrep", "--json", "--quiet", target_path])
        if code not in {0, 1} and not stdout.strip():
            raise RuntimeError(f"semgrep failed ({code}): {stderr}")
        parsed = json.loads(stdout) if stdout.strip() else {}
        raw_results = list(parsed.get("results") or [])
        capped = raw_results[:MAX_FINDINGS]
        findings: list[dict[str, Any]] = []
        blocked = False
        for item in capped:
            sev = str(((item.get("extra") or {}).get("severity")) or "WARNING").upper()
            if sev in {"ERROR", "HIGH", "CRITICAL"}:
                blocked = True
            findings.append(
                {
                    "rule": str(item.get("check_id") or "semgrep"),
                    "file": str(item.get("path") or target_path),
                    "line": int(((item.get("start") or {}).get("line")) or 0),
                    "severity": sev,
                    "message": str(((item.get("extra") or {}).get("message")) or ""),
                }
            )
        return {
            "count": len(findings),
            "total_count": len(raw_results),
            "truncated": len(raw_results) > MAX_FINDINGS,
            "blocked": blocked,
            "findings": findings,
        }

    def security_scan_image(self, *, image: str) -> dict[str, Any]:
        code, stdout, stderr = self._run(
            ["trivy", "image", "--format", "json", "--severity", "HIGH,CRITICAL", image]
        )
        if code not in {0, 1} and not stdout.strip():
            raise RuntimeError(f"trivy failed ({code}): {stderr}")
        parsed = json.loads(stdout) if stdout.strip() else {}
        critical = 0
        high = 0
        top_cves: list[dict[str, str]] = []
        for res in parsed.get("Results") or []:
            for vuln in res.get("Vulnerabilities") or []:
                sev = str(vuln.get("Severity") or "").upper()
                if sev == "CRITICAL":
                    critical += 1
                elif sev == "HIGH":
                    high += 1
                if len(top_cves) < 15:
                    top_cves.append(
                        {
                            "id": str(vuln.get("VulnerabilityID") or ""),
                            "pkg": str(vuln.get("PkgName") or ""),
                            "severity": sev,
                            "fixed_version": str(vuln.get("FixedVersion") or ""),
                        }
                    )
        return {
            "image": image,
            "critical": critical,
            "high": high,
            "blocked": critical > 0,
            "top_cves": top_cves,
        }

    def finops_estimate_cost(
        self,
        *,
        target_path: str,
        threshold_usd: float | None = None,
    ) -> dict[str, Any]:
        limit = float(threshold_usd if threshold_usd is not None else self.default_budget_threshold_usd)
        code, stdout, stderr = self._run(
            ["infracost", "breakdown", "--format", "json", "--path", target_path]
        )
        if code != 0 and not stdout.strip():
            raise RuntimeError(f"infracost failed ({code}): {stderr}")
        parsed = json.loads(stdout) if stdout.strip() else {}
        monthly = float(parsed.get("totalMonthlyCost") or 0.0)
        diff = float(parsed.get("diffTotalMonthlyCost") or 0.0)
        return {
            "target_path": target_path,
            "monthly_cost_usd": round(monthly, 2),
            "diff_monthly_cost_usd": round(diff, 2),
            "threshold_usd": limit,
            "requires_budget_gate": diff > limit or monthly > limit,
        }

    def finops_llm_quota_report(self) -> dict[str, Any]:
        providers: dict[str, dict[str, Any]] = {}

        def _ensure(name: str) -> dict[str, Any]:
            if name not in providers:
                providers[name] = {
                    "provider": name,
                    "requests": 0.0,
                    "tokens": 0.0,
                    "rate_limit_429": 0.0,
                }
            return providers[name]

        queries = (
            (
                "requests",
                (
                    "sum by (model) (litellm_requests_metric_total)",
                    "sum by (custom_llm_provider) (litellm_requests_metric)",
                ),
            ),
            (
                "tokens",
                (
                    "sum by (model) (litellm_total_tokens_metric_total)",
                    "sum by (custom_llm_provider) (litellm_total_tokens_metric)",
                ),
            ),
            (
                "rate_limit_429",
                (
                    'sum by (model) (litellm_deployment_failure_responses_total{status_code="429"})',
                    'sum by (custom_llm_provider) (litellm_deployment_failure_responses{status_code="429"})',
                ),
            ),
        )
        for field_name, promql_candidates in queries:
            for promql in promql_candidates:
                url = f"{self.prometheus_url}/api/v1/query?{urllib.parse.urlencode({'query': promql})}"
                status, body = self._get(url, {"Accept": "application/json"}, 10)
                if status >= 400 or not isinstance(body, dict):
                    continue
                results = (body.get("data") or {}).get("result") or []
                if not results:
                    continue
                for item in results:
                    metric = item.get("metric") or {}
                    prov = str(metric.get("model") or metric.get("custom_llm_provider") or "unknown")
                    val = item.get("value") or [0, "0"]
                    try:
                        num = float(val[1])
                    except (IndexError, TypeError, ValueError):
                        num = 0.0
                    _ensure(prov)[field_name] = num
                break

        if not providers and self.litellm_url:
            headers = {"Accept": "application/json"}
            if self.litellm_api_key:
                headers["Authorization"] = f"Bearer {self.litellm_api_key}"
            status, body = self._get(f"{self.litellm_url}/health", headers, 10)
            if 200 <= status < 300 and isinstance(body, dict):
                for ep in body.get("healthy_endpoints") or []:
                    prov = str(ep.get("litellm_params", {}).get("custom_llm_provider") or ep.get("model") or "healthy")
                    _ensure(prov)

        provider_list = sorted(providers.values(), key=lambda x: x["provider"])
        throttled = [p["provider"] for p in provider_list if p["rate_limit_429"] > 0]
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "providers": provider_list,
            "throttled_providers": throttled,
            "summary": (
                f"{len(provider_list)} provider(s) tracked; throttled={throttled or ['none']}"
            ),
        }
