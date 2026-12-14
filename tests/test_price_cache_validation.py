import asyncio
from unittest.mock import AsyncMock

from app.prices import PriceService


class FakePipeline:
    def set(self, *args, **kwargs):
        return self

    async def execute(self):
        return []


class FakeRedis:
    def __init__(self):
        self.calls = 0

    async def mget(self, keys):
        self.calls += 1
        if self.calls == 1:
            return ["nan", "not-a-number", "-1"]
        return ["inf", "0", None]

    async def exists(self, key):
        return 1

    async def get(self, key):
        return None

    def pipeline(self):
        return FakePipeline()



def test_prices_ignores_corrupt_fresh_and_stale_redis_values():
    async def scenario():
        service = PriceService(None, http=None)
        for cid, value in [("btc", "nan"), ("eth", "not-a-number"), ("sol", "-1")]:
            await service.cache.set(f"cg:px:{cid}", value)
        for cid, value in [("btc", "inf"), ("eth", "0")]:
            await service.cache.set(f"cg:px:stale:{cid}", value)
        await service.cache.set("cg:rate_limited", "1")
        service._paprika_tickers = AsyncMock(return_value=[])
        result = await service.prices(["btc", "eth", "sol"], allow_stale=True)
        assert result == {}

    asyncio.run(scenario())



def test_resolve_discards_malformed_cached_symbol_lookup_and_refetches():
    async def scenario():
        class Redis:
            def __init__(self):
                self.value = "{broken"
                self.deleted = []
            async def get(self, key):
                return self.value
            async def delete(self, key):
                self.deleted.append(key)
                self.value = None
            async def set(self, key, value, **kwargs):
                self.value = value

        service = PriceService(None, http=None)
        await service.cache.set("cg:sym:xbt", "{broken")
        service._get = AsyncMock(return_value={"coins": [{"id": "bitcoin", "symbol": "btc", "name": "Bitcoin"}]})
        coin = await service.resolve("xbt")
        assert coin is None
        assert await service.cache.get("cg:sym:xbt") == ""

    asyncio.run(scenario())


def test_gas_gwei_discards_invalid_cached_value_and_validates_rpc_quote(monkeypatch):
    async def scenario():
        class Redis:
            def __init__(self):
                self.value = "nan"
                self.deleted = []
                self.saved = None
            async def get(self, key):
                return self.value
            async def delete(self, key):
                self.deleted.append(key)
                self.value = None
            async def set(self, key, value, **kwargs):
                self.saved = value

        class Response:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return None
            def raise_for_status(self):
                return None
            async def json(self):
                return {"result": "0x3b9aca00"}

        class Http:
            def post(self, *args, **kwargs):
                return Response()

        service = PriceService(None, http=Http())
        await service.cache.set("gas:gwei", "nan")
        result = await service.gas_gwei()
        assert result == 1.0
        assert await service.cache.get("gas:gwei") == "1.0"

    asyncio.run(scenario())



def test_cached_market_rows_reject_non_finite_and_incomplete_quotes():
    from app.prices import _valid_coin_list

    valid = [{"price_usd": 1.25, "change_24h": -2.0, "symbol": "ABC", "name": "Example"}]
    assert _valid_coin_list(valid, minimum=1)
    assert not _valid_coin_list(
        [{"price_usd": float("nan"), "change_24h": 1, "symbol": "ABC", "name": "Example"}],
        minimum=1,
    )
    assert not _valid_coin_list(
        [{"price_usd": 1, "change_24h": float("inf"), "symbol": "ABC", "name": "Example"}],
        minimum=1,
    )
    assert not _valid_coin_list(
        [{"price_usd": 1, "change_24h": 1, "symbol": "", "name": "Example"}],
        minimum=1,
    )
