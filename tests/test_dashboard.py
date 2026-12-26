"""M7 dashboard: the numbers it reports, and the page that shows them."""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.dashboard import percentile, summarise
from app.main import create_app
from app.store import MemoryStore


def trace(team="aa", status=200, ms=100.0, inr=0.01, tokens=10, error="", provider="groq",
          route="/v1/chat/completions", cache="miss", synthetic="False", fallbacks=""):
    return {"ts": datetime.now(timezone.utc).isoformat(), "team": team, "status": status,
            "ms": ms, "inr": inr, "tokens": tokens, "error": error, "provider": provider,
            "route": route, "cache": cache, "synthetic": synthetic, "fallbacks": fallbacks}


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


def test_summary_groups_by_provider_and_keeps_recent_rows():
    traces = [trace(provider="groq", ms=100), trace(provider="gemini", ms=300),
              trace(provider="gemini", status=500, ms=200, error="boom", synthetic="True")]
    out = summarise(traces)
    providers = {row["provider"]: row for row in out["providers"]}
    assert providers["gemini"]["requests"] == 2
    assert providers["gemini"]["error_rate"] == 0.5
    assert providers["groq"]["requests"] == 1
    assert out["window"]["synthetic"] == 1
    assert len(out["recent"]) == 3
    assert {"route", "cache", "synthetic", "provider", "ms"} <= set(out["recent"][0])


def test_recent_is_newest_first():
    # Timestamps are relative to now on purpose. Hardcoded dates fall outside the
    # one-hour window as the clock moves, which is how this test started failing
    # on its own an hour after it was written: the code was right and the fixture
    # was a time bomb.
    now = datetime.now(timezone.utc)
    older = dict(trace(), ts=(now - timedelta(minutes=4)).isoformat())
    newer = dict(trace(), ts=(now - timedelta(minutes=1)).isoformat())
    out = summarise([older, newer])
    assert len(out["recent"]) == 2
    assert out["recent"][0]["ts"] == newer["ts"]


def test_a_stub_provider_is_flagged_as_synthetic(monkeypatch):
    from app import providers as pv

    monkeypatch.delenv("SYNTHETIC_TRACES", raising=False)
    monkeypatch.setitem(pv.PROVIDERS["groq"], "base_url", "http://127.0.0.1:8090/v1")
    monkeypatch.setitem(pv.PROVIDERS["gemini"], "base_url", "https://generativelanguage.googleapis.com/v1beta/openai")
    assert pv.is_synthetic("groq") is True
    assert pv.is_synthetic("gemini") is False
    monkeypatch.setenv("SYNTHETIC_TRACES", "true")
    assert pv.is_synthetic("gemini") is True


def test_the_page_carries_the_simulated_data_warning(app):
    application, _ = app
    page = TestClient(application).get("/api/eval/dashboard").text
    assert "Simulated data" in page
    assert "must not be" in page  # "must not be presented as a real provider's"
    assert "Providers" in page and "Recent requests" in page


def test_the_empty_page_says_how_to_make_the_first_request(app):
    """With no traces the page is an instruction, not a broken chart."""
    application, _ = app
    page = TestClient(application).get("/api/eval/dashboard").text
    assert "No requests yet" in page
    assert "/api/eval/team" in page and "/v1/chat/completions" in page
    assert "X-Admin-Key" in page


def test_the_summary_carries_what_the_page_shows():
    traces = [trace(provider="groq", cache="hit", inr=0.004),
              trace(provider="gemini", cache="miss", fallbacks="groq", status=500, error="boom")]
    out = summarise(traces, minutes=60)
    w = out["window"]
    assert w["cache_hits"] == 1 and w["cache_hit_rate"] == 0.5
    assert w["fallbacks"] == 1
    assert len(out["series"]) == 24
    assert sum(point["requests"] for point in out["series"]) == 2
    assert out["status"]["state"] in ("serving", "degraded")
    assert set(out["status"]) == {"state", "detail", "providers"}
    # every provider the process knows about is listed, with its vendor and model
    names = {row["name"] for row in out["providers"]}
    assert {"groq", "gemini"} <= names
    gemini = [row for row in out["providers"] if row["name"] == "gemini"][0]
    assert gemini["vendor"] == "gemini"
    assert "configured" in gemini and "share" in gemini
    assert gemini["share"] == 0.5


def _at(hours_utc, requests=0, inr=0.01):
    """Traces stamped at a fixed UTC hour, for the today arithmetic."""
    base = datetime(2026, 12, 26, hours_utc, 0, tzinfo=timezone.utc)
    return [dict(trace(), ts=(base + timedelta(seconds=30 * i)).isoformat()) for i in range(requests)]


def test_the_projection_is_the_rate_so_far_carried_to_midnight():
    from app.dashboard import today_block

    # 06:00 UTC is 11:30 in Asia/Kolkata, so 11.5 hours of the day have gone
    now = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
    traces = _at(5, requests=46, inr=0.01)
    out = today_block(traces, now=now)
    assert out["day"] == "2026-12-26" and out["timezone"] == "Asia/Kolkata"
    assert out["hours_elapsed"] == 11.5
    assert out["requests"] == 46
    assert out["spend_inr"] == pytest.approx(0.46)
    projection = out["projection"]
    assert projection is not None
    # 46 requests in 11.5 h is 4 per hour, which is 96 in a 24 hour day
    assert projection["requests_per_hour"] == pytest.approx(4.0)
    assert projection["requests"] == 96
    assert projection["spend_inr"] == pytest.approx(0.96)
    assert projection["based_on"] == {"requests": 46, "hours": 11.5}


def test_no_projection_from_two_requests():
    """Two requests extrapolated to a day is a confident-looking number with nothing behind it."""
    from app.dashboard import today_block

    now = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
    out = today_block(_at(5, requests=2), now=now)
    assert out["requests"] == 2
    assert out["projection"] is None
    assert "2 requests" in out["why_not"]
    assert out["needs"] == {"hours": 0.5, "requests": 10}


def test_no_projection_before_half_an_hour_of_the_day():
    from app.dashboard import today_block

    # 19:00 UTC on the 25th is 00:30 IST on the 26th: half an hour in
    now = datetime(2026, 12, 25, 19, 30, tzinfo=timezone.utc)
    out = today_block(_at(19, requests=20), now=now)
    assert out["hours_elapsed"] == 1.0
    assert out["requests"] == 20
    assert out["projection"] is not None  # 20 requests and an hour is enough

    early = datetime(2026, 12, 25, 18, 50, tzinfo=timezone.utc)  # 00:20 IST
    out_early = today_block(_at(18, requests=20), now=early)
    assert out_early["hours_elapsed"] < 0.5
    assert out_early["projection"] is None


def test_yesterday_does_not_count_as_today():
    from app.dashboard import today_block

    now = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
    old = [dict(trace(), ts="2026-12-25T05:00:00+00:00") for _ in range(40)]
    out = today_block(old, now=now)
    assert out["requests"] == 0
    assert out["projection"] is None


def test_the_page_carries_the_today_block_and_a_gentle_live_poll(app):
    application, _ = app
    page = TestClient(application).get("/api/eval/dashboard").text
    assert "requests today, IST" in page and "projection to midnight" in page
    # the poll is gentle, pauses on a hidden tab and gives up on a failing service
    assert "POLL_MS = 10000" in page
    assert "document.hidden" in page and "visibilitychange" in page
    assert "MAX_FAILURES = 4" in page
    # the projection is labelled as one wherever it can appear
    assert "projection, not a measurement" in page
    assert "not enough data yet" in page


def test_a_cache_hit_is_not_listed_as_a_provider():
    """A cache hit is traced with provider "cache"; it has no key and no model."""
    traces = [trace(provider="groq"), trace(provider="cache", cache="hit"), trace(provider="cache", cache="hit")]
    out = summarise(traces)
    names = [row["name"] for row in out["providers"]]
    assert "cache" not in names
    groq = [row for row in out["providers"] if row["name"] == "groq"][0]
    assert groq["requests"] == 1
    # the share is of all traffic, so cache hits leave the rest of the bars short,
    # which is the honest picture: a third of this window was served from cache
    assert groq["share"] == pytest.approx(1 / 3, rel=1e-3)
