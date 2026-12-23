"""What a failed attempt means: is it the track (switch) or the request (stop), and for how long is it closed?"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Failure(Exception):
    """One attempt that did not give a usable answer."""

    kind: str  # rate_limit, quota, server, timeout, network, retired, auth, context, bad_request, bad_answer
    detail: str
    status: int = 502
    closed_for: float = 0.0  # seconds this track stays red
    retry_after: float | None = None
    body: Any = field(default=None, repr=False)

    @property
    def switch(self) -> bool:
        """Can another track do better? Not when the request itself is wrong."""
        return self.kind != "bad_request"

    def __str__(self) -> str:
        return f"{self.kind}: {self.detail}"


QUOTA = re.compile(r"insufficient_quota|exceeded your current quota|credit balance|billing|per ?day|daily limit|\bRPD\b|\bTPD\b", re.I)
CONTEXT = re.compile(r"context[_ ]length|maximum context|too long|too many (input )?tokens|token count .*exceeds|"
                     r"request too large", re.I)
RETIRED = re.compile(r"model.*(not[_ ]found|does not exist|decommissioned|deprecated|no longer|not supported)|"
                     r"not_found_error", re.I | re.S)

# Google answers a wrong or expired key, and a country it does not serve, with 400 instead of 401 or 403
BAD_KEY = re.compile(r"API_KEY_(INVALID|EXPIRED)|api key (not valid|expired|not found)|invalid api key|location is not supported", re.I)

RATE_LIMIT_CLOSED, QUOTA_CLOSED, RETIRED_CLOSED, AUTH_CLOSED = 10.0, 1800.0, 600.0, 600.0


def _message(body: Any, raw: str) -> str:
    err = body.get("error") if isinstance(body, dict) else body[0].get("error") if (
        isinstance(body, list) and body and isinstance(body[0], dict)) else None
    if isinstance(err, dict):
        return str(err.get("message") or err)[:300]
    return str(err or raw)[:300].strip() or "no message"


def retry_after(headers: Any, raw: str) -> float | None:
    """Seconds from Retry-After, or from the RetryInfo in a Gemini error body."""
    value = headers.get("retry-after") if headers else None
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            pass  # the HTTP date form is not used by AI APIs
    if m := re.search(r'"retryDelay":\s*"([\d.]+)s"', raw):
        return float(m[1])
    if m := re.search(r"try again in (?:(\d+)h)?(?:(\d+)m)?([\d.]+)(ms|s)\b", raw):  # OpenAI and Groq
        return int(m[1] or 0) * 3600 + int(m[2] or 0) * 60 + float(m[3]) / (1000 if m[4] == "ms" else 1)
    return None


def from_response(status: int, headers: Any, raw: str) -> Failure:
    """Read an error reply of any provider."""
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    text, wait = _message(body, raw), retry_after(headers, raw)

    def fail(kind: str, closed: float = 0.0) -> Failure:
        return Failure(kind, text, status, closed, wait, body)

    if status == 429 or (status == 400 and "credit balance" in raw.lower()):
        if QUOTA.search(raw) and not (wait and wait < 120):  # a short wait means a per minute limit
            return fail("quota", wait or QUOTA_CLOSED)
        return fail("rate_limit", wait if wait is not None else RATE_LIMIT_CLOSED)
    if status in (401, 403) or (status == 400 and BAD_KEY.search(raw)):
        return fail("auth", AUTH_CLOSED)
    if status == 404 or (status == 400 and RETIRED.search(raw)):
        return fail("retired", RETIRED_CLOSED)
    if status == 413 or (status == 400 and CONTEXT.search(raw)):
        return fail("context")
    if status in (408, 409) or status >= 500:
        return fail("server")
    return fail("bad_request")
