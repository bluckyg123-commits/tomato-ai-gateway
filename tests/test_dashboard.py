"""M7 dashboard: the numbers it reports, and the page that shows them."""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.dashboard import percentile, summarise
from app.main import create_app
from app.store import MemoryStore


def trace(team="aa", status=200, ms=100.0, inr=0.01, tokens=10, error=""):
    return {"ts": datetime.now(timezone.utc).isoformat(), "team": team, "status": status,
            "ms": ms, "inr": inr, "tokens": tokens, "error": error, "provider": "groq"}


def test_percentile_is_nearest_rank():
    assert percentile([], 0.5) == 0.0
    assert percentile([10], 0.95) == 10
    values = [float(n) for n in range(1, 101)]  # 1..100
    assert percentile(values, 0.50) == 50
    assert percentile(values, 0.95) == 95


def test_summary_groups_by_team():
    traces = [trace("aa", ms=100), trace("aa", ms=300), trace("aa", status=503, ms=200, error="providers_unavailable"),
              trace("bb", ms=50, inr=0.02)]
    out = summarise(traces)
    assert out["window"]["requests"] == 4
    assert out["window"]["error_rate"] == 0.25
    teams = {row["team"]: row for row in out["teams"]}
    assert teams["aa"]["requests"] == 3 and teams["aa"]["errors"] == 1
    assert teams["aa"]["p50_ms"] == 200 and teams["aa"]["p95_ms"] == 300
    assert teams["bb"]["error_rate"] == 0.0
    assert out["window"]["spend_inr"] == pytest.approx(0.05)


def test_errors_count_from_the_error_field_too():
    out = summarise([trace(status=200, error="upstream_stream_error")])
    assert out["window"]["error_rate"] == 1.0


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("EVAL_HOOKS", "true")
    store = MemoryStore(1.0)
    return create_app(store), store


def test_summary_endpoint_reads_the_store(app):
    application, store = app

    async def seed():
        await store.trace(trace("aa", ms=120))
        await store.trace(trace("aa", status=500, ms=80, error="boom"))

    asyncio.run(seed())
    client = TestClient(application)
    body = client.get("/api/eval/traces/summary").json()
    assert body["window"]["requests"] == 2
    assert body["window"]["error_rate"] == 0.5
    assert body["teams"][0]["team"] == "aa"


def test_summary_window_drops_old_traces(app):
    application, store = app
    old = dict(trace("aa"), ts=(datetime.now(timezone.utc) - timedelta(hours=5)).isoformat())

    async def seed():
        await store.trace(old)
        await store.trace(trace("aa"))

    asyncio.run(seed())
    client = TestClient(application)
    assert client.get("/api/eval/traces/summary").json()["window"]["requests"] == 1
    assert client.get("/api/eval/traces/summary?minutes=600").json()["window"]["requests"] == 2


def test_the_page_is_served(app):
    application, _ = app
    r = TestClient(application).get("/api/eval/dashboard")
    assert r.status_code == 200
    assert "Tomato AI Gateway" in r.text
    assert "summary" in r.text  # the page fetches the endpoint next to it


def test_dashboard_is_off_without_the_eval_flag(monkeypatch):
    monkeypatch.delenv("EVAL_HOOKS", raising=False)
    client = TestClient(create_app(MemoryStore(1.0)))
    assert client.get("/api/eval/dashboard").status_code == 404
    assert client.get("/api/eval/traces/summary").status_code == 404
