"""A tiny LRU-style cache used by the semantic-indexing fixtures.

`expensive_hash` below is decorated with `functools.lru_cache`; it exists
to prove a decorator stays attached to the top-level function it decorates
when the chunker splits this file, instead of being orphaned as a trailing
one-line fragment of whatever chunk came before it.
"""
from __future__ import annotations

import functools


class CacheMissError(Exception):
    """Raised by get when the requested key is not present in the cache."""


class LRUCache:
    """A small cache that evicts the least-recently-used entry when full."""

    def __init__(self, max_entries: int = 128) -> None:
        self.max_entries = max_entries
        self._store: dict[str, object] = {}
        self._order: list[str] = []

    def get(self, key: str) -> object:
        """Return the cached value stored under `key`, or raise CacheMissError."""
        if key not in self._store:
            raise CacheMissError(f"no cached value for {key!r}")
        self._order.remove(key)
        self._order.append(key)
        return self._store[key]

    def set(self, key: str, value: object) -> None:
        """Store `value` under `key`, evicting the oldest entry first if full."""
        if key not in self._store and len(self._store) >= self.max_entries:
            self.evict_oldest()
        self._store[key] = value
        if key in self._order:
            self._order.remove(key)
        self._order.append(key)

    def evict_oldest(self) -> None:
        """Remove the least-recently-used entry from the cache, if any."""
        if self._order:
            oldest = self._order.pop(0)
            self._store.pop(oldest, None)


@functools.lru_cache(maxsize=32)
def expensive_hash(value: str) -> int:
    """Compute and memoize a cheap hash for `value` using Python's builtin hash."""
    return hash(value)


def cache_stats(cache: LRUCache) -> dict[str, int]:
    """Return a small summary of how many entries the given cache currently holds."""
    return {"entries": len(cache._store), "max_entries": cache.max_entries}
