"""ADMIN_KEY: the eval surface is either protected or deliberately open.

The rule from the brief: when ADMIN_KEY is set, /api/eval requires it and
returns 401 without it. When it is unset, today's behaviour stays, so the tests
and a local run still work.
"""
import os

import httpx
import pytest

# The provider table is built at import time from these, so they must be set
# before app.providers is imported, exactly as test_app.py does it.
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

from fastapi.testclient import TestClient  # noqa: E402

from app import providers as pv  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import MemoryStore  # noqa: E402

KEY = "demo-key-for-tests"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("EVAL_HOOKS", "true")
    monkeypatch.delenv("REDIS_URL", raising=False)
    for price, name in enumerate(pv.PROVIDERS, 1):
        for field, value in {"base_url": f"http://{name}", "model": name, "price": float(price)}.items():
            monkeypatch.setitem(pv.PROVIDERS[name], field, value)
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())
    monkeypatch.setattr(pv, "client", httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}],
                                                 "usage": {"total_tokens": 5}}))))
    return TestClient(create_app(MemoryStore(1.0)))


def test_without_a_key_everything_is_open(client, monkeypatch):
    monkeypatch.delenv("ADMIN_KEY", raising=False)
    assert client.get("/api/eval/traces/summary").status_code == 200
    assert client.get("/api/eval/providers").status_code == 200
    assert client.post("/api/eval/team", json={"budget_inr": 10}).status_code == 200


def test_a_stranger_can_look_but_not_touch(client, monkeypatch):
    """Read-only visibility for a visitor; every write stays behind the key."""
    monkeypatch.setenv("ADMIN_KEY", KEY)
    for path in ("/api/eval/dashboard", "/api/eval/traces/summary", "/api/eval/providers"):
        r = client.get(path)
        assert r.status_code == 200, path
    # everything that creates, runs or changes something is still refused
    for method, path, body in (
        ("post", "/api/eval/team", {"budget_inr": 10}),
        ("post", "/api/eval/prompts", {"name": "p", "version": 1}),
        ("post", "/api/eval/prompts/p/evals", {"versions": [1]}),
        ("post", "/api/eval/prompts/p/promote", {"version": 1}),
    ):
        r = getattr(client, method)(path, json=body)
        assert r.status_code == 401, path
        assert r.json()["error"]["code"] == "admin_key_required"
    # a team's own prompts are not public either: that is private data, not a
    # view of how the gateway is behaving
    assert client.get("/api/eval/prompts").status_code == 401


def test_the_exemption_is_by_method_and_path_not_a_prefix(client, monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", KEY)
    # the public path, wrong method
    assert client.post("/api/eval/dashboard").status_code == 401
    # a path that merely starts with a public one
    assert client.get("/api/eval/traces/summary/extra").status_code == 401


def test_a_wrong_key_is_refused_and_the_right_one_is_not(client, monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", KEY)
    assert client.post("/api/eval/team", json={"budget_inr": 10},
                       headers={"X-Admin-Key": "nope"}).status_code == 401
    assert client.post("/api/eval/team", json={"budget_inr": 10},
                       headers={"X-Admin-Key": KEY}).status_code == 200
    # a browser navigation cannot send a header, so the page may pass it in the query
    assert client.post(f"/api/eval/team?admin_key={KEY}", json={"budget_inr": 10}).status_code == 200
    assert client.post("/api/eval/team?admin_key=wrong", json={"budget_inr": 10}).status_code == 401


def test_the_chat_endpoint_is_not_gated(client, monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", KEY)
    key = client.post("/api/eval/team", json={"budget_inr": 10},
                      headers={"X-Admin-Key": KEY}).json()["api_key"]
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                    json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200


def test_the_key_is_compared_exactly(client, monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", KEY)
    for wrong in (KEY + " ", KEY.upper(), KEY[:-1]):
        assert client.post("/api/eval/team", json={"budget_inr": 10},
                           headers={"X-Admin-Key": wrong}).status_code == 401, wrong
