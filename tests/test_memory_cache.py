import asyncio

from app.cache import MemoryCache
from app import worker


def test_memory_cache_ttl_and_pipeline():
    async def run():
        cache = MemoryCache()
        await cache.set("a", 1.5, ex=60)
        pipe = cache.pipeline()
        pipe.set("b", "2", ex=60)
        await pipe.execute()
        assert await cache.mget(["a", "b", "missing"]) == ["1.5", "2", None]
        assert await cache.exists("a") == 1
        assert await cache.delete("a") == 1
        assert await cache.get("a") is None
        assert await cache.set("nx", "1", nx=True) is True
        assert await cache.set("nx", "2", nx=True) is False
    asyncio.run(run())


def test_kill_check_cached_and_fails_open():
    class FakeRedis:
        def __init__(self):
            self.calls = 0
        async def exists(self, key):
            self.calls += 1
            raise ConnectionError("redis blip")
    async def run():
        worker._kill_cache = (float('-inf'), False)
        redis = FakeRedis()
        assert await worker._killed(redis) is False
        assert await worker._killed(redis) is False
        assert redis.calls == 1  # second read served from in-memory cache
    asyncio.run(run())
