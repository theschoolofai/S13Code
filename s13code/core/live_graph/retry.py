"""Failure classification and the retry policy the live planner reasons with.

The live graph already treats a failure as an *outcome* the planner sees. What
it could not express was the difference between the two failures that matter:

* a **transient** one - the network blinked, a provider was briefly busy, a
  socket timed out - where the same work is worth attempting again, and
* a **permanent** one - the path escapes the sandbox, the document is missing,
  the skill does not exist - where attempting it again is at best wasted budget
  and at worst a repeated attempt at something the system already refused.

Policy lives here and in the planner. *Mechanism* lives in ``GraphStore``:
scheduling a retry creates a new node, so the failed attempt stays visible in
the journal and a future node still cannot exist before its inputs.

Classification order is deliberate and is the security-relevant part of this
module: **the exception type decides, and the message may only refine an
already-unknown verdict.** An attacker (or an unlucky filename) can put the
word "timeout" inside a ``PermissionError``; that must never buy a retry of a
refused sandbox escape. See ``tests/test_retry_policy_adversarial.py``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class FailureClass(StrEnum):
    TRANSIENT = "transient"
    PERMANENT = "permanent"


# Worker failures reach the planner as ``f"{type(exc).__name__}: {exc}"``, so
# classification is by type *name*. That keeps this module free of httpx,
# grpc and provider imports while still recognising their errors.
PERMANENT_TYPES = frozenset({
    # the sandbox and the local filesystem
    "PermissionError", "FileNotFoundError", "NotADirectoryError", "IsADirectoryError",
    "FileExistsError",
    # programming and contract errors: retrying cannot change the outcome
    "ValueError", "TypeError", "KeyError", "IndexError", "AttributeError",
    "NotImplementedError", "ZeroDivisionError", "AssertionError", "StopIteration",
    "JSONDecodeError", "UnicodeDecodeError", "UnicodeEncodeError", "RecursionError",
    # graph and protocol contracts
    "GraphMutationError", "ValidationError", "UnsupportedProtocolError",
    "InvalidURL", "UnsupportedProtocol", "LocalProtocolError",
    # authorisation: a second identical request is still unauthorised
    "PermissionDenied", "Unauthorized", "Forbidden",
})

TRANSIENT_TYPES = frozenset({
    # transport
    "TimeoutError", "ConnectionError", "ConnectionResetError", "ConnectionAbortedError",
    "ConnectionRefusedError", "BrokenPipeError", "socket.timeout", "OSError",
    # httpx / requests / urllib3
    "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout", "ConnectError",
    "ReadError", "WriteError", "NetworkError", "ProxyError", "RemoteProtocolError",
    "TransportError", "ProtocolError", "IncompleteRead", "ChunkedEncodingError",
    # gRPC and provider-side capacity
    "AioRpcError", "RpcError", "ProviderError", "ServiceUnavailable",
    "TooManyRequests", "RateLimitError", "OverloadedError", "APIConnectionError",
})

# Only consulted when the type is unknown to both sets above.
_TRANSIENT_HINT = re.compile(
    r"\b(timed?\s*out|timeout|temporarily unavailable|try again|connection (?:reset|refused|aborted)"
    r"|broken pipe|rate.?limit|too many requests|overloaded|service unavailable|bad gateway"
    r"|gateway time-?out|server error)\b",
    re.IGNORECASE,
)
_PERMANENT_HINT = re.compile(
    r"\b(not found|no such file|does not exist|unknown skill|escapes|forbidden|unauthorized"
    r"|permission denied|invalid|malformed|unsupported|not permitted)\b",
    re.IGNORECASE,
)
# Reads the status out of the shapes libraries actually produce, e.g. httpx's
# ``Server error '503 Service Unavailable' for url ...`` and ``HTTP 429``.
# The leading context is required: a bare three-digit run inside a URL path is
# not a status, which is what stops ``/503-service-unavailable`` in an attacker
# controlled URL from re-classifying a 404.
_HTTP_STATUS = re.compile(
    r"(?:status(?:\s*code)?\s*[:=]?\s*|\bHTTP[/ ]\S*?\s*|['\"(]"
    r"|\A[A-Za-z_][A-Za-z0-9_.]*:\s+)(\d{3})\b", re.IGNORECASE)

# 408 request timeout, 425 too early, 429 too many requests, plus 5xx.
_TRANSIENT_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504, 507, 509, 598, 599})


@dataclass(frozen=True)
class FailureVerdict:
    failure_class: FailureClass
    error_type: str
    basis: str

    @property
    def retryable(self) -> bool:
        return self.failure_class is FailureClass.TRANSIENT

    def as_payload(self) -> dict[str, str]:
        return {"failure_class": self.failure_class.value, "error_type": self.error_type, "basis": self.basis}


def _error_type(error: str) -> str:
    """Read the leading exception name out of ``"TypeName: message"``."""
    head = error.split(":", 1)[0].strip()
    return head if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", head or "") else ""


def classify_failure(error: str) -> FailureVerdict:
    """Decide whether a recorded failure payload is worth attempting again.

    The order below is the whole point. A known *permanent* type short-circuits
    before any message inspection, so a hostile or unlucky message cannot talk
    the graph into retrying work the system already refused. Message hints are
    the last resort, used only for types neither table recognises, and even
    then a permanent hint outranks a transient one.
    """
    error = (error or "").strip()
    if not error:
        return FailureVerdict(FailureClass.PERMANENT, "", "empty failure payload is not evidence of a retryable fault")

    error_type = _error_type(error)
    # Vendored exceptions arrive as `httpx.ConnectTimeout`; match the leaf name too.
    leaf = error_type.rsplit(".", 1)[-1] if error_type else ""

    if error_type in PERMANENT_TYPES or leaf in PERMANENT_TYPES:
        return FailureVerdict(FailureClass.PERMANENT, error_type, f"{leaf} is a permanent failure type")
    if error_type in TRANSIENT_TYPES or leaf in TRANSIENT_TYPES:
        # An HTTP transport error still carries a status; a 404 delivered by a
        # transport exception is permanent no matter which class wrapped it.
        status = _status_code(error)
        if status is not None and status not in _TRANSIENT_STATUS:
            return FailureVerdict(FailureClass.PERMANENT, error_type,
                                  f"{leaf} reported HTTP {status}, which will not change on retry")
        return FailureVerdict(FailureClass.TRANSIENT, error_type, f"{leaf} is a transport/capacity failure type")

    status = _status_code(error)
    if status is not None:
        transient = status in _TRANSIENT_STATUS
        return FailureVerdict(FailureClass.TRANSIENT if transient else FailureClass.PERMANENT, error_type,
                              f"HTTP {status} is {'retryable' if transient else 'terminal'}")

    if _PERMANENT_HINT.search(error):
        return FailureVerdict(FailureClass.PERMANENT, error_type, "message describes a terminal condition")
    if _TRANSIENT_HINT.search(error):
        return FailureVerdict(FailureClass.TRANSIENT, error_type, "message describes a temporary condition")
    # Unknown failures are permanent by default: a graph that retries anything
    # it does not understand is a graph that burns budget on real bugs.
    return FailureVerdict(FailureClass.PERMANENT, error_type, "unrecognised failure defaults to permanent")


def _status_code(error: str) -> int | None:
    match = _HTTP_STATUS.search(error)
    if not match:
        return None
    value = int(match.group(1))
    return value if 100 <= value < 600 else None


@dataclass(frozen=True)
class RetryRequest:
    """The planner's request to attempt one failed node again.

    ``delay_seconds`` is carried on the new node rather than slept here, so the
    wait is durable state a resumed process can still see.
    """

    node_id: str
    reason: str = ""
    delay_seconds: float = 0.0


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded exponential backoff. ``max_attempts`` counts the first try."""

    max_attempts: int = 3
    base_delay_seconds: float = 0.05
    max_delay_seconds: float = 2.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least one")
        if self.base_delay_seconds < 0 or self.max_delay_seconds < 0:
            raise ValueError("delays must not be negative")

    def may_retry(self, attempt: int) -> bool:
        return attempt < self.max_attempts

    def delay_for(self, attempt: int) -> float:
        return min(self.max_delay_seconds, self.base_delay_seconds * (2 ** max(0, attempt - 1)))


def retry_node_id(root_id: str, attempt: int) -> str:
    """Stable id for the next attempt.

    The root prefix is preserved on purpose: planners that group a frontier by
    prefix (``search_``, ``index_``) keep seeing the retry as part of it.
    """
    return f"{root_id}__retry{attempt}"
