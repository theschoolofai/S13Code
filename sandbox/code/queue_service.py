"""A small in-memory task queue used by the semantic-indexing fixtures.

This module intentionally has several short, independent top-level
definitions so the code-aware chunker has real function/class boundaries
to find, instead of the arbitrary word-count cuts a prose chunker would use.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field


class QueueFullError(Exception):
    """Raised by enqueue when the queue has already reached max_size."""


@dataclass
class TaskQueue:
    """A bounded first-in-first-out queue of pending task names."""

    max_size: int = 100
    _items: deque = field(default_factory=deque)

    def enqueue(self, task_name: str) -> None:
        """Add a task to the back of the queue.

        Raises QueueFullError if the queue has already reached max_size.
        """
        if len(self._items) >= self.max_size:
            raise QueueFullError(f"queue is full at {self.max_size} items")
        self._items.append(task_name)

    def dequeue(self) -> str | None:
        """Remove and return the task at the front of the queue, or None if empty."""
        if not self._items:
            return None
        return self._items.popleft()

    def peek(self) -> str | None:
        """Return the task at the front of the queue without removing it."""
        return self._items[0] if self._items else None

    def size(self) -> int:
        """Return how many tasks are currently waiting in the queue."""
        return len(self._items)


def drain_queue(queue: TaskQueue) -> list[str]:
    """Remove and return every task currently in the queue, front to back."""
    drained: list[str] = []
    while (task := queue.dequeue()) is not None:
        drained.append(task)
    return drained
