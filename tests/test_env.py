"""Environment values are cleaned before anything uses them.

The failure this prevents is specific and was observed on a real deployment: a
provider key pasted into a hosting dashboard with a trailing newline. The value
is non-empty, so the provider counted as configured and `/healthz` called it
usable; then `httpx` refused to put the header on the wire, so every request
died inside this process and the caller got a 503 that blamed the provider.
"""
import httpx
import pytest

from app import env
from app import providers as pv


def test_read_trims_whitespace_and_newlines(monkeypatch):
    monkeypatch.setenv("SOME_KEY", "  abc123\n")
    assert env.read("SOME_KEY") == "abc123"


def test_read_removes_one_pair_of_surrounding_quotes(monkeypatch):
    monkeypatch.setenv("SOME_KEY", '"abc123"')
    assert env.read("SOME_KEY") == "abc123"
    monkeypatch.setenv("SOME_KEY", " 'abc123' ")
    assert env.read("SOME_KEY") == "abc123"
    # a quote inside the value is not decoration, so it stays
    monkeypatch.setenv("SOME_KEY", "ab'c")
    assert env.read("SOME_KEY") == "ab'c"


def test_a_value_that_is_only_whitespace_reads_as_empty(monkeypatch):
    monkeypatch.setenv("SOME_KEY", " \n\t ")
    assert env.read("SOME_KEY") == ""


def test_an_unset_variable_reads_as_empty(monkeypatch):
    monkeypatch.delenv("SOME_KEY", raising=False)
    assert env.read("SOME_KEY") == ""


def test_flag_accepts_the_usual_spellings(monkeypatch):
    for value in ("true", "TRUE", "1", "yes", " on "):
        monkeypatch.setenv("SOME_FLAG", value)
        assert env.flag("SOME_FLAG") is True
    for value in ("false", "0", "no", "", "  "):
        monkeypatch.setenv("SOME_FLAG", value)
        assert env.flag("SOME_FLAG") is False


def test_provider_variables_are_cleaned_when_the_table_is_built(monkeypatch):
    monkeypatch.setenv("GROQ_BASE_URL", " https://api.groq.com/openai/v1\n")
    monkeypatch.setenv("GROQ_API_KEY", '"gsk-example"\n')
    monkeypatch.setenv("GROQ_MODEL", " openai/gpt-oss-120b ")
    table = pv.load(("groq",))
    assert table["groq"]["base_url"] == "https://api.groq.com/openai/v1"
    assert table["groq"]["api_key"] == "gsk-example"
    assert table["groq"]["model"] == "openai/gpt-oss-120b"


def test_a_key_with_a_newline_no_longer_breaks_the_request(monkeypatch):
    """The header that reaches the wire is the clean value, so the call happens."""
    monkeypatch.setenv("GEMINI_BASE_URL", "https://gemini.test/v1")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key\n")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-x")
    monkeypatch.setattr(pv, "PROVIDERS", pv.load(("gemini",)))

    seen = {}

    class Stub(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            seen["auth"] = request.headers.get("authorization")
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                             "usage": {"total_tokens": 3}})

    monkeypatch.setattr(pv, "client", httpx.AsyncClient(transport=Stub()))
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())

    import asyncio

    attempt = asyncio.run(pv.call({"messages": [{"role": "user", "content": "hi"}]}, "cheapest"))
    assert attempt.name == "gemini"
    assert seen["auth"] == "Bearer test-key"


def test_a_real_endpoint_with_no_key_is_not_usable(monkeypatch):
    """A provider with no key answers 401 to everything: it must not be routed to."""
    monkeypatch.setenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-x")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(pv, "PROVIDERS", pv.load(("gemini",)))
    assert pv.usable() == []
    assert pv.configured("gemini") is False


def test_a_local_stub_needs_no_key(monkeypatch):
    """The tests and a no-keys demo run against a stub, which is exempt."""
    monkeypatch.setenv("GEMINI_BASE_URL", "http://127.0.0.1:9001/v1")
    monkeypatch.setenv("GEMINI_MODEL", "stub-model")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(pv, "PROVIDERS", pv.load(("gemini",)))
    assert pv.configured("gemini") is True


def test_a_blank_base_url_is_not_configuration(monkeypatch):
    monkeypatch.setenv("GEMINI_BASE_URL", "   \n")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-x")
    monkeypatch.setattr(pv, "PROVIDERS", pv.load(("gemini",)))
    assert pv.configured("gemini") is False


def test_a_total_failure_says_which_provider_said_what(monkeypatch):
    """The 503 carries names and statuses, never a key or a body.

    This is the difference between "ask the user to re-paste everything" and
    "the Gemini key is rejected, the Groq key is rejected".
    """
    monkeypatch.setenv("GROQ_BASE_URL", "https://groq.test/v1")
    monkeypatch.setenv("GROQ_API_KEY", "k")
    monkeypatch.setenv("GROQ_MODEL", "g")
    monkeypatch.setenv("GEMINI_BASE_URL", "https://gemini.test/v1")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "m")
    monkeypatch.setenv("EVAL_HOOKS", "true")
    monkeypatch.setattr(pv, "PROVIDERS", pv.load(("groq", "gemini")))

    class Stub(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            code = 401 if request.url.host == "groq.test" else 403
            return httpx.Response(code, json={"error": {"message": "nope"}})

    monkeypatch.setattr(pv, "client", httpx.AsyncClient(transport=Stub()))
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())

    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.store import MemoryStore

    client = TestClient(create_app(MemoryStore(1.0)))
    team = client.post("/api/eval/team", json={"rpm": 60, "budget_inr": 100}).json()
    r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer " + team["api_key"]},
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "providers_unavailable"
    message = r.json()["error"]["message"]
    assert "groq 401" in message and "gemini 403" in message
