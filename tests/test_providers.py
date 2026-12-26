"""The provider table is configuration, not a hardcoded pair.

Adding a provider means setting NAME_BASE_URL, NAME_API_KEY and NAME_MODEL. The
two built-ins stay, so nothing about the existing deploy changes.
"""
import os

import httpx
import pytest

os.environ.update(
    EVAL_HOOKS="true",
    GROQ_BASE_URL="http://groq",
    GEMINI_BASE_URL="http://gemini",
    GROQ_MODEL="a",
    GEMINI_MODEL="b",
    GROQ_PRICE="0.5",
    GEMINI_PRICE="1",
    GROQ_LATENCY="1",
    GEMINI_LATENCY="2",
    GROQ_QUALITY="1",
    GEMINI_QUALITY="2",
)

from app import providers as pv  # noqa: E402


def test_the_builtins_are_always_present():
    names = pv.provider_names()
    assert names[:2] == ("groq", "gemini")
    loaded = pv.load()
    assert set(pv.BUILTIN) <= set(loaded)
    assert loaded["groq"]["model"] == "a"


def test_a_third_provider_is_added_by_configuration(monkeypatch):
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "not-a-real-key")
    monkeypatch.setenv("OPENROUTER_MODEL", "openrouter/free")
    assert "openrouter" in pv.provider_names()
    loaded = pv.load()
    assert loaded["openrouter"] == {"base_url": "https://openrouter.ai/api/v1",
                                    "api_key": "not-a-real-key",
                                    "model": "openrouter/free",
                                    "price": 1.0, "latency": 1.0, "quality": 1.0}
    assert set(pv.BUILTIN) <= set(loaded)          # the built-ins did not disappear


def test_a_configured_provider_joins_routing_and_the_fallback_order(monkeypatch):
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("OPENROUTER_MODEL", "openrouter/free")
    monkeypatch.setenv("OPENROUTER_PRICE", "0.01")
    monkeypatch.setattr(pv, "PROVIDERS", pv.load())
    assert "openrouter" in pv.usable()
    assert pv.order("auto", "cheapest")[0] == "openrouter"     # it is the cheapest now
    assert set(pv.order("auto", "fastest")) == {"groq", "gemini", "openrouter"}
    assert pv.max_price() == 1.0                               # gemini is still the priciest


def test_a_half_configured_name_does_not_become_a_provider(monkeypatch):
    monkeypatch.setenv("HALFBAKED_BASE_URL", "https://example.test/v1")
    assert "halfbaked" not in pv.provider_names()
    monkeypatch.setenv("EMBED_MODEL", "gemini-embedding-2")     # a real variable, not a provider
    assert "embed" not in pv.provider_names()


def test_an_added_provider_is_routed_like_any_other(monkeypatch):
    """End to end: groq fails, the config-added provider serves the request."""
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://openrouter.test/v1")
    monkeypatch.setenv("OPENROUTER_MODEL", "openrouter/free")
    monkeypatch.setattr(pv, "PROVIDERS", pv.load())
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())

    class Stub(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if request.url.host in ("groq", "gemini"):
                return httpx.Response(500, json={"error": {"message": "down"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "from openrouter"}}],
                                            "usage": {"total_tokens": 5}})

    monkeypatch.setattr(pv, "client", httpx.AsyncClient(transport=Stub()))

    import asyncio

    attempt = asyncio.run(pv.call({"messages": [{"role": "user", "content": "hi"}]}, "cheapest"))
    assert attempt.name == "openrouter"
    assert attempt.payload["choices"][0]["message"]["content"] == "from openrouter"
    assert set(attempt.fallbacks) == {"groq", "gemini"}
