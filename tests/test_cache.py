"""Cache rules, the TTL, and the pgvector backend.

The rules matter more than the hit rate: what may be replayed, what must never
be shared between teams or between embedding models, and what must expire.
"""
import asyncio
import os
import time

import pytest

from app.cache import MemoryCache, PgCache, cache_text, cacheable, model_key, schema_ok, settings, signature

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
        cache._rows[("team1", "key")][0] = ([1, 0, 0, 0], {"answer": 1}, time.time() - 1, [])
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


def test_the_embedder_asks_for_the_current_model_at_768():
    """gemini-embedding-2, 768 asked for explicitly. text-embedding-004 is shut down."""
    import json

    import httpx

    from app.cache import DEFAULT_DIM, DEFAULT_EMBED_MODEL, GeminiEmbedder

    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content or b"{}")
        seen["key"] = request.headers.get("x-goog-api-key")
        return httpx.Response(200, json={"embedding": {"values": [0.5] * 768}})

    async def run():
        embedder = GeminiEmbedder("k", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        vector = await embedder.embed("hello")
        assert len(vector) == 768

    asyncio.run(run())
    assert DEFAULT_EMBED_MODEL == "gemini-embedding-2"
    assert DEFAULT_DIM == 768
    assert seen["url"].endswith("/models/gemini-embedding-2:embedContent")
    assert seen["body"]["model"] == "models/gemini-embedding-2"
    assert seen["body"]["outputDimensionality"] == 768  # asked for, not inherited
    assert "taskType" not in seen["body"]               # embedding-2 rejects it
    assert seen["key"] == "k"


def test_a_vector_of_the_wrong_width_fails_loudly():
    """A silent width change would turn every lookup into a miss."""
    import httpx

    from app.cache import GeminiEmbedder

    def handler(request):
        return httpx.Response(200, json={"embedding": {"values": [0.5] * 3}})

    async def run():
        embedder = GeminiEmbedder("k", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        with pytest.raises(ValueError):
            await embedder.embed("hello")

    asyncio.run(run())


def test_embed_dim_comes_from_the_environment(monkeypatch):
    from app.cache import embed_dim

    monkeypatch.delenv("EMBED_DIM", raising=False)
    assert embed_dim() == 768
    monkeypatch.setenv("EMBED_DIM", "1536")
    assert embed_dim() == 1536
    monkeypatch.setenv("EMBED_DIM", "99999")   # outside embedding-2's documented range
    assert embed_dim() == 768
    monkeypatch.setenv("EMBED_DIM", "nope")
    assert embed_dim() == 768


def test_build_embedder_uses_the_env_model_and_dim(monkeypatch):
    from app.cache import build_embedder

    monkeypatch.setenv("SEMANTIC_CACHE", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.delenv("EMBED_MODEL", raising=False)
    monkeypatch.delenv("EMBED_DIM", raising=False)
    embedder = build_embedder()
    assert embedder.model == "gemini-embedding-2"
    assert embedder.dim == 768
    monkeypatch.delenv("SEMANTIC_CACHE")
    assert build_embedder() is None


def test_output_shape_is_part_of_the_key():
    """Different max_tokens, response_format or stop list means a different answer."""
    base = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    assert model_key(base, "e") == model_key({"messages": base["messages"], "model": "m"}, "e")
    assert model_key({**base, "max_tokens": 50}, "e") != model_key({**base, "max_tokens": 100}, "e")
    assert model_key({**base, "response_format": {"type": "json_object"}}, "e") != model_key(base, "e")
    assert model_key({**base, "stop": ["\n"]}, "e") != model_key(base, "e")
    assert model_key({**base, "temperature": 0}, "e") != model_key({**base, "temperature": 0.2}, "e")
    assert model_key({**base, "top_p": 0.5}, "e") != model_key(base, "e")


def test_a_hit_that_fails_the_requested_schema_is_a_miss():
    """A cached reply is only replayable if it still satisfies this request."""
    body = {"response_format": {"type": "json_schema",
                                "json_schema": {"name": "r", "schema": {"required": ["total"]}}}}
    good = {"choices": [{"message": {"content": '{"total": 12}'}}]}
    bad = {"choices": [{"message": {"content": '{"subtotal": 12}'}}]}
    prose = {"choices": [{"message": {"content": "about twelve"}}]}
    assert schema_ok(body, good)
    assert not schema_ok(body, bad)     # parses, but the required key is gone
    assert not schema_ok(body, prose)   # not JSON at all
    assert schema_ok({}, prose)         # nothing was asked for, so nothing to check

    async def run():
        cache = MemoryCache()
        validator = lambda payload: schema_ok(body, payload)
        await cache.store("t", "k", [1, 0, 0], bad, [])
        assert await cache.lookup("t", "k", [1, 0, 0], [], validator) is None
        await cache.store("t", "k", [1, 0, 0], good, [])
        assert await cache.lookup("t", "k", [1, 0, 0], [], validator) == good

    asyncio.run(run())


def test_prompts_that_differ_in_a_number_never_share_a_hit():
    """Near-identical prompts, different order numbers: a miss, every time."""
    a = cache_text([{"role": "user", "content": "where is order 8841"}])
    b = cache_text([{"role": "user", "content": "where is order 8842"}])
    assert signature(a) != signature(b)
    assert signature("order ORD-8841 for 2 units") == ["i:ORD-8841", "n:2", "n:8841"]
    assert signature("no digits here at all") == []

    async def run():
        cache = MemoryCache(max_distance=0.5)  # deliberately loose: similarity alone would hit
        payload = {"choices": [{"message": {"content": "it shipped"}}]}
        await cache.store("t", "k", [1, 0, 0], payload, signature(a))
        assert await cache.lookup("t", "k", [1, 0, 0], signature(a)) == payload
        assert await cache.lookup("t", "k", [1, 0, 0], signature(b)) is None

    asyncio.run(run())
