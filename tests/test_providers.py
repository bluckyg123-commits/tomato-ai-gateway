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
    GROQ_API_KEY="test-key",
    GEMINI_BASE_URL="http://gemini",
    GEMINI_API_KEY="test-key",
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
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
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
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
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


def test_a_second_model_on_one_vendor_inherits_that_vendor_s_key(monkeypatch):
    """One key, two model entries, and the vendor count stays one."""
    monkeypatch.setenv("GEMINI_API_KEY", "the-one-key")
    monkeypatch.setenv("GEMINI_STRONG_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
    monkeypatch.setenv("GEMINI_STRONG_MODEL", "gemini-3.6-flash")
    monkeypatch.delenv("GEMINI_STRONG_API_KEY", raising=False)
    loaded = pv.load()
    assert loaded["gemini_strong"]["api_key"] == "the-one-key"
    assert loaded["gemini_strong"]["model"] == "gemini-3.6-flash"
    assert pv.vendor("gemini_strong") == "gemini"      # one vendor, two models
    assert pv.vendor("groq") == "groq"
    assert pv.vendor("openrouter") == "openrouter"     # an unrelated name is its own vendor


def test_an_explicit_key_on_the_second_entry_still_wins(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "the-one-key")
    monkeypatch.setenv("GEMINI_STRONG_BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("GEMINI_STRONG_MODEL", "m")
    monkeypatch.setenv("GEMINI_STRONG_API_KEY", "a-different-key")
    assert pv.load()["gemini_strong"]["api_key"] == "a-different-key"


def test_the_weights_keep_the_policies_apart(monkeypatch):
    """cheapest and fastest land on a lite model, best_quality on the strong one."""
    for key, value in {"GEMINI_PRICE": "0.03", "GEMINI_LATENCY": "1", "GEMINI_QUALITY": "1",
                       "GEMINI_STRONG_PRICE": "0.07", "GEMINI_STRONG_LATENCY": "3",
                       "GEMINI_STRONG_QUALITY": "3",
                       "GEMINI_STRONG_BASE_URL": "https://example.test/v1",
                       "GEMINI_STRONG_MODEL": "gemini-3.6-flash"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(pv, "PROVIDERS", pv.load())

    def pair(policy):
        order = pv.order("auto", policy)
        return [n for n in order if n.startswith("gemini")]

    assert pair("cheapest") == ["gemini", "gemini_strong"]
    assert pair("fastest") == ["gemini", "gemini_strong"]
    assert pair("best_quality") == ["gemini_strong", "gemini"]
