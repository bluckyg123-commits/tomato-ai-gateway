"""Store tests against a real Postgres and a real Redis.

Skipped unless the environment points at them:

    TEST_PG_DSN=postgresql://postgres@127.0.0.1:55432/postgres \
    TEST_REDIS_URL=redis://127.0.0.1:6399/0 \
    python -m pytest

What matters here is the thing the in-memory store cannot prove: two workers
sharing one budget still admit only what the budget can pay for.
"""
import asyncio
import json
import os
import time
import uuid

import httpx
import pytest

PG = os.getenv("TEST_PG_DSN")
REDIS = os.getenv("TEST_REDIS_URL")

from app import providers as pv  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import SCHEMA, PostgresStore  # noqa: E402

needs_pg = pytest.mark.skipif(not PG, reason="TEST_PG_DSN not set")
needs_redis = pytest.mark.skipif(not (PG and REDIS), reason="TEST_PG_DSN and TEST_REDIS_URL not set")


def cfg(**kw) -> dict:
    return {"rpm": 60, "budget_inr": 1.5, "token_budget": None, "blocked_topics": [], "policy": "cheapest", **kw}


async def two_workers(redis: bool = True):
    a = PostgresStore(PG, REDIS if redis else None, price_per_1k=1.0)
    b = PostgresStore(PG, REDIS if redis else None, price_per_1k=1.0)
    await a.start()
    await b.start()
    return a, b


@needs_pg
def test_admission_is_atomic_across_workers():
    async def run():
        a, b = await two_workers(redis=False)
        key = uuid.uuid4().hex
        await a.put_team(key, cfg())
        try:
            # Two separate pools, as two uvicorn workers would be.
            results = await asyncio.gather(*[
                (a if i % 2 else b).admit(key, 1035, 1.035) for i in range(8)
            ])
            admitted = [res for res, _ in results if res is not None]
            refusals = [why for res, why in results if res is None]
            assert len(admitted) == 1
            assert refusals == ["budget_exceeded"] * 7
            await a.settle(admitted[0], tokens=900, price_per_1k=0.5)
            stats = await a.stats(key)
            assert stats["spent_inr"] == pytest.approx(0.45)
            assert stats["reserved_inr"] == 0 and stats["reserved_tokens"] == 0
        finally:
            await a.close()
            await b.close()

    asyncio.run(run())


@needs_pg
def test_expired_reservation_stops_holding_budget():
    async def run():
        a, b = await two_workers(redis=False)
        key = uuid.uuid4().hex
        await a.put_team(key, cfg())
        try:
            res, _ = await a.admit(key, 1035, 1.035)
            assert res is not None
            # Pretend the worker holding it died before settling.
            await a.pool.execute("UPDATE reservations SET expires_at = now() - interval '1 second' WHERE key_hash = $1", key)
            res2, why = await b.admit(key, 1035, 1.035)
            assert res2 is not None and why is None
            await a.settle(res, 0)
            await b.settle(res2, 0)
            assert (await b.stats(key))["reserved_inr"] == 0
        finally:
            await a.close()
            await b.close()

    asyncio.run(run())


@needs_pg
def test_token_budget_is_enforced_in_postgres():
    async def run():
        a, b = await two_workers(redis=False)
        key = uuid.uuid4().hex
        await a.put_team(key, cfg(budget_inr=100.0, token_budget=1200))
        try:
            res, _ = await a.admit(key, 1035, 1.035)
            assert res is not None
            await a.settle(res, tokens=900, price_per_1k=0.5)
            res2, why = await b.admit(key, 1035, 1.035)
            assert res2 is None and why == "token_budget_exceeded"
        finally:
            await a.close()
            await b.close()

    asyncio.run(run())


@needs_redis
def test_rate_limit_is_shared_through_redis():
    async def run():
        a, b = await two_workers()
        key = uuid.uuid4().hex
        await a.put_team(key, cfg(rpm=2, budget_inr=1000.0))
        try:
            first = await a.admit(key, 10, 0.01)
            second = await b.admit(key, 10, 0.01)
            third = await a.admit(key, 10, 0.01)
            assert first[0] is not None and second[0] is not None
            assert third == (None, "rate_limit_exceeded")
            for res, _ in (first, second):
                await a.settle(res, 0)
            await a.redis.delete(f"tomato:rpm:{key}")
            fourth = await a.admit(key, 10, 0.01)
            assert fourth[0] is not None
            await a.settle(fourth[0], 0)
        finally:
            await a.close()
            await b.close()

    asyncio.run(run())


@needs_redis
def test_traces_land_in_the_stream():
    async def run():
        a, _ = await two_workers()
        try:
            stream = "tomato:traces"
            await a.redis.delete(stream)
            await a.trace({"id": "abc", "team": "deadbeef", "provider": "groq", "tokens": 10, "inr": 0.005})
            length = await a.redis.xlen(stream)
            assert length == 1
            entry = await a.redis.xrange(stream)
            assert entry[0][1]["provider"] == "groq"
        finally:
            await a.close()

    asyncio.run(run())


# --- the endpoint path on Postgres, with a stub provider ------------------

STATE = {"tokens": 900}


class Stub(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        body = json.loads(request.content or b"{}")
        if body.get("stream"):
            chunks = ["data: " + json.dumps({"choices": [{"delta": {"content": "Hi"}}]}) + "\n\n",
                      "data: " + json.dumps({"choices": [], "usage": {"total_tokens": STATE["tokens"]}}) + "\n\n"]
            return httpx.Response(200, stream=_Stream(chunks), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [], "usage": {"total_tokens": STATE["tokens"]}})


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk.encode()


@needs_pg
def test_endpoint_path_on_postgres(monkeypatch):
    os.environ.update(EVAL_HOOKS="true", GROQ_BASE_URL="http://groq", GEMINI_BASE_URL="http://gemini",
                      GROQ_MODEL="a", GEMINI_MODEL="b", GROQ_PRICE="0.5", GEMINI_PRICE="1")
    pv.PROVIDERS.update({n: {**pv.PROVIDERS[n], "base_url": f"http://{n}", "model": n[0]} for n in ("groq", "gemini")})
    monkeypatch.setattr(pv, "client", httpx.AsyncClient(transport=Stub()))
    monkeypatch.setenv("REDIS_URL", REDIS)
    pv.breakers = pv.MemoryBreakers()
    # Breaker state lives in Redis with a 5 minute TTL, so a test that shares a
    # live Redis inherits whatever the last run left open. Start from clean.
    async def clear_breakers():
        from redis.asyncio import from_url

        client = from_url(REDIS, decode_responses=True)
        for key in await client.keys("tomato:breaker:*"):
            await client.delete(key)
        await client.aclose()

    asyncio.run(clear_breakers())

    from fastapi.testclient import TestClient

    store = PostgresStore(PG, REDIS if REDIS else None, price_per_1k=1.0)
    # One portal for every request: an asyncpg pool is bound to the loop it was
    # created on, and a fresh portal per request would put it on several.
    with TestClient(create_app(store)) as client:
        run_endpoints(client)
        # the first request should have switched the breakers to Redis
        assert isinstance(pv.breakers, pv.RedisBreakers)
    # lifespan closed the pool on the way out


def run_endpoints(client):
    tight = client.post("/api/eval/team", json={"budget_inr": 1.2}).json()["api_key"]
    auth = {"Authorization": f"Bearer {tight}"}
    first = client.post("/v1/chat/completions", headers=auth,
                        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert first.status_code == 200
    assert first.headers["x-tomato-provider"] == "groq"
    # 0.45 INR spent, and the next request needs a 1.035 INR reservation.
    second = client.post("/v1/chat/completions", headers=auth,
                         json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert second.status_code == 429 and second.json()["error"]["code"] == "budget_exceeded"

    loose = client.post("/api/eval/team", json={"budget_inr": 10.0}).json()["api_key"]
    streamed = client.post("/v1/chat/completions",
                           headers={"Authorization": f"Bearer {loose}", "X-Tomato-Chaos": "fail-provider=groq"},
                           json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]})
    assert streamed.status_code == 200
    assert streamed.headers["x-tomato-provider"] == "gemini"
    assert "Hi" in streamed.text


@needs_redis
def test_breaker_state_is_shared_through_redis():
    async def run():
        from redis.asyncio import from_url

        from app.providers import RedisBreakers

        a = RedisBreakers(from_url(REDIS, decode_responses=True))
        b = RedisBreakers(from_url(REDIS, decode_responses=True))
        await a.redis.delete("tomato:breaker:groq")
        try:
            for _ in range(3):
                await a.record("groq", False)
            assert not await b.allow("groq")  # b sees a's failures
            await a.redis.hset("tomato:breaker:groq", "opened", time.time() - 31)
            assert await b.allow("groq")      # one probe after the window
            assert not await b.allow("groq")  # and only one
            await b.record("groq", True)
            assert await a.allow("groq")      # success closes it for everyone
        finally:
            await a.redis.aclose()
            await b.redis.aclose()

    asyncio.run(run())


def test_a_pooled_dsn_turns_off_the_statement_cache():
    """asyncpg plus a transaction-mode pooler needs the statement cache off.

    Neon's `-pooler` host, Supavisor and pgbouncer all multiplex one server
    session across clients, and asyncpg's prepared statements then collide:
    "prepared statement already exists", intermittently, under load.
    """
    from app.store import pool_kwargs

    assert pool_kwargs("postgresql://u:p@ep-cool-1-pooler.ap-southeast-1.aws.neon.tech/db") == {"statement_cache_size": 0}
    assert pool_kwargs("postgresql://u:p@db.example.com/db") == {}
    assert pool_kwargs("postgresql://u:p@db.example.com/db?sslmode=require") == {}


@pytest.mark.skipif(not PG, reason="TEST_PG_DSN not set")
def test_traces_land_in_postgres_when_there_is_no_redis():
    """Postgres-only is the free deploy: the dashboard must still work, and
    survive a restart."""
    import asyncpg

    async def run():
        pool = await asyncpg.create_pool(PG, min_size=1, max_size=2)
        try:
            await pool.execute("DROP TABLE IF EXISTS traces")
            store = PostgresStore(PG, None)      # no Redis at all
            store.pool = pool
            await pool.execute(SCHEMA)
            record = {"id": "t1", "ts": "2026-12-26T15:00:00+00:00", "team": "abcd1234",
                      "route": "/v1/chat/completions", "model": "auto", "provider": "groq",
                      "stream": False, "fallbacks": "", "cache": "miss", "synthetic": True,
                      "status": 200, "ms": 12.5, "tokens": 20, "inr": 0.01, "error": ""}
            await store.trace(record)
            rows = await store.recent_traces(10)
            assert len(rows) == 1
            assert rows[0]["provider"] == "groq"
            assert rows[0]["tokens"] == 20
            assert rows[0]["synthetic"] is True
            assert rows[0]["ts"].startswith("2026-12-26T15:00:00")
            # a fresh instance, as after a restart, reads the same trace
            again = PostgresStore(PG, None)
            again.pool = pool
            assert [r["id"] for r in await again.recent_traces(10)] == ["t1"]
            # newest last, oldest first
            await store.trace({**record, "id": "t2", "ts": "2026-12-26T15:01:00+00:00"})
            assert [r["id"] for r in await store.recent_traces(10)] == ["t1", "t2"]
        finally:
            await pool.close()

    asyncio.run(run())


@pytest.mark.skipif(not PG, reason="TEST_PG_DSN not set")
def test_the_dashboard_reads_postgres_traces():
    """The summary function has no idea where the traces came from."""
    import asyncpg

    from app.dashboard import summarise

    async def run():
        pool = await asyncpg.create_pool(PG, min_size=1, max_size=2)
        await pool.execute("DROP TABLE IF EXISTS traces")
        await pool.close()
        store = PostgresStore(PG, None)      # no Redis at all
        await store.start()
        try:
            for i, (provider, ms, tokens) in enumerate([("groq", 10.0, 5), ("gemini", 30.0, 7), ("groq", 20.0, 6)]):
                await store.trace({"id": f"d{i}", "ts": f"2026-12-26T15:0{i}:00+00:00", "team": "t1",
                                   "route": "/v1/chat/completions", "model": "auto", "provider": provider,
                                   "stream": False, "fallbacks": "", "cache": "miss", "synthetic": False,
                                   "status": 200, "ms": ms, "tokens": tokens, "inr": 0.0, "error": ""})
            return summarise(await store.recent_traces(100))
        finally:
            await store.close()

    summary = asyncio.run(run())
    assert summary["window"]["requests"] == 3
    assert {row["provider"] for row in summary["providers"]} == {"groq", "gemini"}
    assert summary["window"]["p50_ms"] == 20.0
    assert [row["provider"] for row in summary["recent"]] == ["groq", "gemini", "groq"]  # newest first
