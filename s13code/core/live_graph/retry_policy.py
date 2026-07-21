"""Retry policy and transient vs. permanent error classification for live graphs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


DEFAULT_TRANSIENT_ERRORS = (
    "TransientError",
    "RateLimitError",
    "TimeoutError",
    "ConnectionError",
    "HTTP503Error",
    "HTTP502Error",
    "HTTP429Error",
    "ServiceUnavailable",
    "ResourceExhausted",
)

DEFAULT_PERMANENT_ERRORS = (
    "PermissionError",
    "ValidationError",
    "NotFoundError",
    "FileNotFoundError",
    "AuthError",
    "InvalidArgument",
)


@dataclass(frozen=True)
class RetryPolicy:
    """Configures retry behavior for tasks in the live graph."""

    max_retries: int = 3
    transient_errors: tuple[str, ...] = DEFAULT_TRANSIENT_ERRORS
    permanent_errors: tuple[str, ...] = DEFAULT_PERMANENT_ERRORS

    def is_transient(self, error_str: str) -> bool:
        """Determines if an error string/type is transient according to policy."""
        error_name = error_str.split(":")[0].strip()
        if any(perm in error_name or perm in error_str for perm in self.permanent_errors):
            return False
        if any(trans in error_name or trans in error_str for trans in self.transient_errors):
            return True
        # Default heuristics: if error mentions rate limit, timeout, or 503/429
        lower_err = error_str.lower()
        if any(kw in lower_err for kw in ("timeout", "rate limit", "503", "429", "temporarily", "try again")):
            return True
        return False
