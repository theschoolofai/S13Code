"""A retry policy that distinguishes transient from permanent task failure.

An outcome earns the next piece of graph -- a ``task_failed`` outcome is no
exception. A transient failure (a dropped connection, a timed-out request)
justifies one more attempt at the same work. A permanent failure (a bad
input, an unknown skill, a rejected path) does not, and must not be retried
forever just because it is convenient to keep trying.
"""

from __future__ import annotations

from typing import Literal

from .core import Event, GraphPatch, GraphSnapshot, TaskSpec

TRANSIENT_ERROR_TYPES = frozenset({
    "TimeoutError",
    "ConnectTimeout",
    "ReadTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "ConnectError",
    "ConnectionError",
    "RemoteProtocolError",
    "NetworkError",
})


def classify_failure(payload: dict) -> Literal["transient", "permanent"]:
    """Classify a ``task_failed`` payload from its recorded error string.

    ``LiveGraphExecutor._execute`` records worker exceptions as
    ``f"{type(exc).__name__}: {exc}"``. Only a small allowlist of known
    transient exception type names is treated as retryable; anything else
    (including the executor's own ``"unknown skill: ..."`` message) is
    permanent, so an unrecognised failure never silently retries forever.
    """
    error = str(payload.get("error", ""))
    error_type = error.split(":", 1)[0].strip()
    return "transient" if error_type in TRANSIENT_ERROR_TYPES else "permanent"


def build_retry_patch(graph: GraphSnapshot, event: Event, *, max_retries: int) -> GraphPatch | None:
    """Return a patch that retries a transiently failed node, or ``None``.

    ``None`` means: this failure is permanent, or the retry budget for this
    root task is exhausted. Either way the caller should fall through to its
    normal terminal-failure handling.

    The attempt counter is read from the failed node's own stored metadata,
    never from the failure ``payload`` -- a worker's error dict carries no
    retry bookkeeping, so trusting it would make the retry cap unenforceable
    (see the adversarial test in ``tests/test_retry.py``).
    """
    if event.node_id is None:
        return None
    node = graph.nodes.get(event.node_id)
    if node is None:
        return None
    if classify_failure(event.payload) == "permanent":
        return None

    metadata = node["metadata"]
    root_id = metadata.get("retry_of", event.node_id)
    attempt = metadata.get("attempt", 0) + 1
    if attempt > max_retries:
        return None

    retry_id = f"{root_id}__retry{attempt}"
    retry_task = TaskSpec(
        retry_id, node["skill"], node["input"],
        {**metadata, "retry_of": root_id, "attempt": attempt},
    )
    parents = tuple(parent for parent, child in graph.edges if child == event.node_id)
    return GraphPatch(
        add=(retry_task,),
        connect=tuple((parent, retry_id) for parent in parents),
        reason=f"transient failure on {event.node_id}; retrying attempt {attempt}/{max_retries}",
    )
