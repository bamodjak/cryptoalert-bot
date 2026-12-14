"""In-process TTL cache replacing Redis for ephemeral data.

Price/market caches, rate-limit flags and similar short-lived values do not
need cross-instance persistence on this single-instance host, and every Redis
command counts against the managed Redis monthly quota. Values are stored as
strings to mirror the previous Redis behaviour.
"""
import time


class _Pipeline:
    def __init__(self, cache: "MemoryCache"):
        self._cache = cache
        self._ops: list[tuple[str, object, int | None]] = []

    def set(self, key: str, value: object, ex: int | None = None) -> "_Pipeline":
        self._ops.append((key, value, ex))
        return self

    async def execute(self) -> list[bool]:
        results = []
        for key, value, ex in self._ops:
            results.append(await self._cache.set(key, value, ex=ex))
        self._ops.clear()
        return results


class MemoryCache:
    """Minimal async Redis-like interface: get/set/delete/mget/exists/pipeline."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float | None]] = {}

    def _purge(self, key: str) -> None:
        item = self._data.get(key)
        if item is not None and item[1] is not None and item[1] <= time.monotonic():
            del self._data[key]

    async def get(self, key: str) -> str | None:
        self._purge(key)
        item = self._data.get(key)
        return item[0] if item else None

    async def set(self, key: str, value: object, ex: int | None = None, nx: bool = False) -> bool:
        self._purge(key)
        if nx and key in self._data:
            return False
        expires = time.monotonic() + ex if ex else None
        self._data[key] = (str(value), expires)
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            self._purge(key)
            if self._data.pop(key, None) is not None:
                removed += 1
        return removed

    async def mget(self, keys: list[str]) -> list[str | None]:
        return [await self.get(key) for key in keys]

    async def exists(self, key: str) -> int:
        self._purge(key)
        return 1 if key in self._data else 0

    def pipeline(self) -> _Pipeline:
        return _Pipeline(self)
