"""Retry policy for live graph task execution.

Adds an opt-in per-task retry loop that classifies worker failures as
*transient* (worth another attempt) or *permanent* (fail immediately).
Classification is deliberately explicit: workers signal transient
failures by raising :class:`TransientError`; every other exception is
permanent unless the policy provides a custom ``classify`` callable.

Retries are journalled as ``task_retry_scheduled`` events and are
cancellation-safe: a scheduled retry never executes after the node is
marked ``CANCELLED`` in the store, and a late attempt cannot leak a
successful outcome onto a cancelled node.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal


Classification = Literal["transient", "permanent"]


class TransientError(Exception):
    """Worker signal: this failure may resolve on retry (timeout, 5xx, connection reset)."""


class PermanentError(Exception):
    """Worker signal: this failure will not resolve on retry (4xx, contract violation)."""


@dataclass(frozen=True)
class RetryPolicy:
    """Retry rule attached opt-in to a :class:`TaskSpec`.

    ``max_attempts == 1`` disables retries (single attempt, current default
    behavior).  ``backoff_ms`` is a per-retry sleep in milliseconds; the
    sequence is indexed by ``attempt - 1`` and the last value is reused if
    the sequence is shorter than needed.  ``classify`` optionally overrides
    the default classifier for arbitrary exception types.
    """

    max_attempts: int = 3
    backoff_ms: tuple[int, ...] = (50, 100, 200)
    classify: Callable[[BaseException], Classification] | None = None

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if not self.backoff_ms:
            raise ValueError("backoff_ms must not be empty")
        if any(value < 0 for value in self.backoff_ms):
            raise ValueError("backoff_ms values must be non-negative")

    def backoff_for(self, attempt: int) -> int:
        """Milliseconds to sleep between ``attempt`` and ``attempt + 1``.

        ``attempt`` is 1-based (the attempt that just failed).
        """
        if attempt < 1:
            raise ValueError("attempt must be >= 1")
        index = min(attempt - 1, len(self.backoff_ms) - 1)
        return self.backoff_ms[index]


def classify_exception(exc: BaseException, policy: RetryPolicy | None) -> Classification:
    """Return ``'transient'`` or ``'permanent'`` for ``exc`` under ``policy``.

    Precedence, highest first:

    1. An explicit :class:`PermanentError` is always permanent, so a worker
       can veto retry even when the policy would otherwise classify as
       transient.
    2. A policy-supplied ``classify`` callable, if present.
    3. A :class:`TransientError` is transient by default.
    4. Anything else is permanent.  This preserves current behavior for
       unmodified skills: raising a built-in exception stays terminal.
    """
    if isinstance(exc, PermanentError):
        return "permanent"
    if policy is not None and policy.classify is not None:
        return policy.classify(exc)
    if isinstance(exc, TransientError):
        return "transient"
    return "permanent"
