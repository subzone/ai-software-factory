"""OpenAI-compatible LiteLLM client with free-tier rate-limit retries and Langfuse metadata."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable


class LLMError(RuntimeError):
    """Raised when LiteLLM fails after retries."""


class LLMTransientError(LLMError):
    """Rate limit, timeout or 5xx that outlasted the in-call retries: worth retrying later."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


# Marker for tool arguments that were not valid JSON (usually cut off at the output limit).
TRUNCATED_ARGS = "__unparsed_arguments__"
RETRYABLE_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})
# Some providers answer an outage of one model with a 400 (NVIDIA: "DEGRADED function cannot be
# invoked"). That is not the caller's fault: retry later like a 503.
PROVIDER_UNAVAILABLE_RE = re.compile(r"DEGRADED|cannot be invoked|temporarily unavailable|overloaded", re.I)


def _retryable(status: int, text: str) -> bool:
    return status in RETRYABLE_STATUSES or (status == 400 and bool(PROVIDER_UNAVAILABLE_RE.search(text)))


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class LLMResponse:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)


TransportFn = Callable[[str, dict[str, str], dict[str, Any], int], tuple[int, dict[str, Any]]]


def _urllib_post_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: int,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body) if body else {}
        except json.JSONDecodeError:
            parsed = {"error": body}
        if not isinstance(parsed, dict):
            parsed = {"error": parsed}
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        if retry_after:
            parsed["_retry_after"] = retry_after
        return exc.code, parsed
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 504, {"error": str(exc)}


class RateGate:
    """Paces model calls from this runtime: at most `rpm` request starts per minute and
    `concurrency` calls in flight. The free NVIDIA tier answers bursts with 429s, which LiteLLM
    turns into minutes of retries and fallbacks and the agent into a timeout."""

    def __init__(self, rpm: int = 0, concurrency: int = 0,
                 clock: Callable[[], float] = time.monotonic,
                 sleep_fn: Callable[[float], None] = time.sleep) -> None:
        self.interval = 60.0 / rpm if rpm > 0 else 0.0
        self._slots = threading.BoundedSemaphore(concurrency) if concurrency > 0 else None
        self._lock = threading.Lock()
        self._next = 0.0
        self._clock = clock
        self._sleep = sleep_fn

    def __enter__(self) -> "RateGate":
        if self._slots is not None:
            self._slots.acquire()
        if self.interval:
            with self._lock:
                now = self._clock()
                start = max(now, self._next)
                self._next = start + self.interval
            if start > now:
                self._sleep(start - now)
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._slots is not None:
            self._slots.release()


class LiteLLMClient:
    """Calls LiteLLM Proxy (/v1/chat/completions) using logical model tiers."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        timeout: int = 120,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
        max_backoff_seconds: float = 60.0,
        transport: TransportFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_tokens: int = 0,
        rate_gate: RateGate | None = None,
    ) -> None:
        self.rate_gate = rate_gate or RateGate()
        # 0 = provider default. NVIDIA NIM defaults are small enough to cut long tool arguments.
        self.max_tokens = max_tokens
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self._transport = transport or _urllib_post_json
        self._sleep = sleep_fn

    def chat_completion(
        self,
        *,
        model_tier: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        trace_id: str | None = None,
        role: str | None = None,
    ) -> LLMResponse:
        url = f"{self.base_url}/v1/chat/completions"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload: dict[str, Any] = {
            "model": model_tier,
            "messages": messages,
            "temperature": 0.2,
        }
        if self.max_tokens > 0:
            payload["max_tokens"] = self.max_tokens
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if trace_id or role:
            payload["metadata"] = {
                "trace_id": trace_id or "",
                "tags": [t for t in ("ai-software-factory", role or "", model_tier) if t],
            }

        last_err = ""
        last_status = 0
        retry_after: float | None = None
        for attempt in range(self.max_retries + 1):
            with self.rate_gate:
                status, body = self._transport(url, headers, payload, self.timeout)
            if 200 <= status < 300:
                return self._parse_response(body)
            last_status = status
            retry_after = self._retry_after(body)
            last_err = f"HTTP {status}: {self._error_text(body)}"
            if _retryable(status, last_err) and attempt < self.max_retries:
                delay = retry_after if retry_after is not None else self.backoff_seconds * (2**attempt)
                self._sleep(min(self.max_backoff_seconds, delay))
                continue
            break
        message = f"LiteLLM request failed for tier '{model_tier}': {last_err}"
        if _retryable(last_status, last_err):
            raise LLMTransientError(message, retry_after=retry_after)
        raise LLMError(message)

    @staticmethod
    def _retry_after(body: Any) -> float | None:
        if not isinstance(body, dict):
            return None
        raw = body.get("_retry_after")
        try:
            value = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None
        return value if value is not None and value >= 0 else None

    @staticmethod
    def _error_text(body: Any, limit: int = 600) -> str:
        if isinstance(body, dict):
            body = {k: v for k, v in body.items() if k != "_retry_after"}
        text = body if isinstance(body, str) else json.dumps(body, default=str)
        return text if len(text) <= limit else text[:limit] + "..."

    @staticmethod
    def _parse_response(body: dict[str, Any]) -> LLMResponse:
        choices = body.get("choices") or []
        if not choices:
            raise LLMError(f"LiteLLM response missing choices: {body}")
        msg = choices[0].get("message") or {}
        content = str(msg.get("content") or "")
        parsed_calls: list[ToolCall] = []
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    args = {TRUNCATED_ARGS: raw_args[-200:]}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}
            parsed_calls.append(
                ToolCall(
                    id=str(tc.get("id") or f"call_{idx}"),
                    name=str(fn.get("name") or ""),
                    arguments=args,
                )
            )
        return LLMResponse(
            content=content,
            tool_calls=tuple(parsed_calls),
            model=str(body.get("model") or ""),
            usage=dict(body.get("usage") or {}),
        )
