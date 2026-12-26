"""GET /healthz: says whether the deploy is configured and reachable, and never
prints a value that would matter if it leaked."""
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
)

from fastapi.testclient import TestClient  # noqa: E402

from app import providers as pv  # noqa: E402
from app.main import create_app, safe_error  # noqa: E402
from app.store import MemoryStore  # noqa: E402

PG = os.getenv("TEST_PG_DSN")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("ADMIN_KEY", raising=False)
    monkeypatch.delenv("SEMANTIC_CACHE", raising=False)
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())
    return TestClient(create_app(MemoryStore(1.0)))


def test_with_nothing_configured_it_is_up_and_says_so(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["postgres"] == {"configured": False}
    assert body["redis"] == {"configured": False}
    assert body["traces"] == "memory"
    assert body["admin_key"] == {"set": False}
    assert body["embed_model"] == "gemini-embedding-2"


def test_a_configured_but_unreachable_postgres_is_a_503_that_explains_itself(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:hunter2@127.0.0.1:1/db")
    r = TestClient(create_app()).get("/healthz")
    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False
    assert body["problems"] == ["postgres"]
    assert body["postgres"]["configured"] is True
    assert body["postgres"]["reachable"] is False
    assert body["postgres"]["error"]
    # the password, the URL and the address are all scrubbed
    assert "hunter2" not in r.text
    assert "postgresql://" not in r.text
    assert "127.0.0.1" not in r.text


def test_the_key_and_the_cache_flags_are_reported(monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", "abc123")
    monkeypatch.setenv("SEMANTIC_CACHE", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key")
    r = TestClient(create_app(MemoryStore(1.0))).get("/healthz")
    body = r.json()
    assert body["admin_key"] == {"set": True}
    assert body["semantic_cache"] == {"configured": True}
    assert "abc123" not in r.text and "not-a-real-key" not in r.text


def test_safe_error_keeps_the_type_and_drops_the_credentials():
    message = safe_error(RuntimeError("cannot connect to postgresql://u:p@db.example.com:5432/x from 10.0.0.7"))
    assert message.startswith("RuntimeError:")
    assert "u:p@" not in message and "db.example.com" not in message and "10.0.0.7" not in message


@pytest.mark.skipif(not PG, reason="TEST_PG_DSN not set")
def test_a_reachable_postgres_is_reported_and_traces_switch_to_it(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", PG)
    monkeypatch.delenv("REDIS_URL", raising=False)
    r = TestClient(create_app()).get("/healthz")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["postgres"] == {"configured": True, "reachable": True}
    assert body["traces"] == "postgres"
