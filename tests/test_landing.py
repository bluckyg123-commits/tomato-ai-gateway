"""The first page a judge opens.

`GET /` used to answer 404, which is correct for an app with no root route and a
bad first impression for a submission. It now explains the service and its own
state, and it degrades honestly when nothing is configured.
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
    GROQ_MODEL="openai/gpt-oss-120b",
    GEMINI_MODEL="gemini-3.5-flash-lite",
    GROQ_PRICE="0.03",
    GEMINI_PRICE="0.03",
)

from fastapi.testclient import TestClient  # noqa: E402

from app import providers as pv  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import MemoryStore  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    for key in ("DATABASE_URL", "REDIS_URL", "ADMIN_KEY", "SEMANTIC_CACHE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())
    return TestClient(create_app(MemoryStore(1.0)))


def test_the_root_page_explains_the_service(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    body = r.text
    assert "Tomato AI Gateway" in body
    assert "healthy" in body
    # what is configured, read from the same state /healthz uses. The provider
    # table is built at import time, and pytest may import this module after
    # another one has already built it, so read the expectations from the table
    # rather than hardcoding a model id.
    for name, cfg in pv.PROVIDERS.items():
        if cfg.get("base_url"):
            assert name in body
            assert cfg["model"] in body
    # the three links a visitor needs
    assert 'href="/docs"' in body
    assert 'href="/api/eval/dashboard"' in body
    assert 'href="/healthz"' in body


def test_it_says_plainly_when_no_provider_is_configured(client, monkeypatch):
    monkeypatch.setattr(pv, "PROVIDERS", {"groq": {"base_url": "", "api_key": "", "model": "",
                                                   "price": 1.0, "latency": 1.0, "quality": 1.0},
                                          "gemini": {"base_url": "", "api_key": "", "model": "",
                                                     "price": 1.0, "latency": 1.0, "quality": 1.0}})
    r = client.get("/")
    assert r.status_code == 200
    assert "none configured" in r.text
    # it names the variables to set instead of describing the error a visitor
    # would get, and the badge does not claim health it cannot back up
    assert "GROQ_API_KEY" in r.text and "GEMINI_API_KEY" in r.text
    assert "degraded" in r.text
    assert "healthy" not in r.text


def test_it_stays_up_and_explains_a_broken_dependency(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:hunter2@127.0.0.1:1/db")
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())
    r = TestClient(create_app()).get("/")
    assert r.status_code == 200                 # the page still renders
    assert "degraded" in r.text                 # but it does not pretend to be healthy
    assert "unreachable" in r.text
    assert "hunter2" not in r.text              # and never leaks the DSN


def test_the_admin_key_is_reported_never_rendered(monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", "super-secret-admin-key")
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())
    r = TestClient(create_app(MemoryStore(1.0))).get("/")
    assert "set" in r.text
    assert "super-secret-admin-key" not in r.text
    # the dashboard is read-only and open, so the page says what the key is for
    assert "ADMIN_KEY" in r.text


def test_the_machine_readable_route_is_unchanged(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["providers"]["usable"] == ["groq", "gemini"]


def test_the_api_reference_is_served(client):
    docs = client.get("/docs")
    assert docs.status_code == 200
    spec = client.get("/openapi.json")
    assert spec.status_code == 200
    paths = spec.json()["paths"]
    assert "/v1/chat/completions" in paths
    assert "/healthz" in paths
    assert "/api/eval/team" in paths
    assert "/" in paths
