"""Cache rules, the TTL, and the pgvector backend.

The rules matter more than the hit rate: what may be replayed, what must never
be shared between teams or between embedding models, and what must expire.
"""
import asyncio
import os
import time

import pytest

from app.cache import MemoryCache, PgCache, cache_text, cacheable, model_key, settings

PG = os.getenv("TEST_PG_DSN")


def test_what_may_be_cached():
    assert cacheable({"messages": []})
    assert not cacheable({"messages": [], "stream": True})
    assert not cacheable({"messages": [], "tools": [{"type": "function"}]})
    assert not cacheable({"messages": [], "tool_choice": "auto"})
    assert not cacheable({"messages": [], "temperature": 0.9})
    assert cacheable({"messages": [], "temperature": 0.1})
    assert not cacheable({"messages": []}, {"choices": []})  # nothing to replay
    assert cacheable({"messages": []}, {"choices": [{"message": {"content": "x"}}]})


def test_the_key_names_everything_that_changes_a_hit():
    assert cache_text([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]) == "user: hi\nassistant: yo"
    assert model_key({"model": "m", "temperature": 0}, "embed-a") != model_key({"model": "m", "temperature": 0}, "embed-b")
    assert model_key({"model": "m"}, "embed-a") != model_key({"model": "n"}, "embed-a")


def test_settings_come_from_the_environment(monkeypatch):
    monkeypatch.delenv("CACHE_MAX_DISTANCE", raising=False)
    monkeypatch.delenv("CACHE_TTL_SECONDS", raising=False)
    assert settings() == (0.08, 3600)
    monkeypatch.setenv("CACHE_MAX_DISTANCE", "0.2")
    monkeypatch.setenv("CACHE_TTL_SECONDS", "60")
    assert settings() == (0.2, 60)
    monkeypatch.setenv("CACHE_MAX_DISTANCE", "not a number")
    monkeypatch.setenv("CACHE_TTL_SECONDS", "-5")
    assert settings() == (0.08, 1)  # a bad value falls back, a silly one is clamped


def test_memory_cache_scope_and_threshold():
    async def run():
        cache = MemoryCache(max_distance=0.1, ttl_seconds=60)
        await cache.store("team1", "key", [1, 0, 0, 0], {"answer": 1})
        assert await cache.lookup("team1", "key", [1, 0, 0, 0]) == {"answer": 1}
        assert await cache.lookup("team1", "key", [0.99, 0.01, 0, 0]) == {"answer": 1}
        assert await cache.lookup("team1", "key", [0, 1, 0, 0]) is None
        assert await cache.lookup("team2", "key", [1, 0, 0, 0]) is None
        assert await cache.lookup("team1", "other", [1, 0, 0, 0]) is None

    asyncio.run(run())


def test_memory_cache_entries_expire():
    async def run():
        cache = MemoryCache(ttl_seconds=60)
        await cache.store("team1", "key", [1, 0, 0, 0], {"answer": 1})
        assert await cache.lookup("team1", "key", [1, 0, 0, 0]) is not None
        # backdate the entry past its TTL, as if an hour had passed
        cache._rows[("team1", "key")][0] = ([1, 0, 0, 0], {"answer": 1}, time.time() - 1)
        assert await cache.lookup("team1", "key", [1, 0, 0, 0]) is None

    asyncio.run(run())


@pytest.mark.skipif(not PG, reason="TEST_PG_DSN not set")
def test_pgvector_cache_and_ttl():
    async def run():
        import asyncpg

        pool = await asyncpg.create_pool(PG, min_size=1, max_size=2)
        try:
            await pool.execute("DROP TABLE IF EXISTS cache_entries")
            cache = PgCache(pool, dim=4, max_distance=0.1, ttl_seconds=60)
            await cache.start()
            await cache.store("t1", "key", [1, 0, 0, 0], {"answer": 1})
            assert await cache.lookup("t1", "key", [0.99, 0.01, 0, 0]) == {"answer": 1}
            assert await cache.lookup("t1", "key", [0, 1, 0, 0]) is None
            assert await cache.lookup("t2", "key", [1, 0, 0, 0]) is None      # per team
            assert await cache.lookup("t1", "other", [1, 0, 0, 0]) is None    # per model key
            await cache.store("t1", "key", [1, 0, 0], {"answer": 9})          # wrong width
            assert await cache.lookup("t1", "key", [1, 0, 0]) is None
            # the row is there but past its expiry, so it must not be served
            await pool.execute("UPDATE cache_entries SET expires_at = now() - interval '1 second'")
            assert await cache.lookup("t1", "key", [1, 0, 0, 0]) is None
            row = await pool.fetchrow("SELECT expires_at > now() AS live FROM cache_entries LIMIT 1")
            assert row["live"] is False
        finally:
            await pool.close()

    asyncio.run(run())
