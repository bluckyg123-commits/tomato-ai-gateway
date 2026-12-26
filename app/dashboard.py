"""M7: the dashboard.

Three parts: a pure summary function over trace records, a page that shows it,
and a visible warning when the data is simulated.

No build step and no CDN, because the deploy target is a single 512MB machine
and a dashboard that needs npm to render is a dashboard that breaks in front of
a judge. One HTML string, one inline script, plain SVG for the chart.

What it reports: the state of the service and of each provider, a window summary
(requests, error rate, p50 and p95 latency, spend in INR, cache hit rate, fallback
count), requests and spend over time, traffic share per provider, and the most
recent requests one row each. Nothing here writes anything.

Everything on the page comes from the trace stream and from the provider table
the process is actually running with, so the page cannot claim a provider that
is not configured or a number no request produced.
"""
import json
import math
import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import env
from . import providers as pv

WINDOW_MINUTES = 60
MAX_TRACES = 5000
RECENT_ROWS = 50
BUCKETS = 24


def hooks_on() -> bool:
    """Same switch as the rest of /api/eval: the dashboard is demo surface."""
    return env.flag("EVAL_HOOKS")


def _num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes")


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile. No interpolation, no surprises."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def _row(bucket: dict) -> dict:
    latencies = bucket.pop("latencies")
    bucket["p50_ms"] = round(percentile(latencies, 0.50), 1)
    bucket["p95_ms"] = round(percentile(latencies, 0.95), 1)
    bucket["error_rate"] = round(bucket["errors"] / bucket["requests"], 4) if bucket["requests"] else 0.0
    bucket["spend_inr"] = round(bucket["spend_inr"], 4)
    return bucket


def _blank(key: str, value: str) -> dict:
    return {"requests": 0, "errors": 0, "latencies": [], "spend_inr": 0.0, "tokens": 0, key: value}


def _when(stamp: str) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def series(traces: list[dict], minutes: int = WINDOW_MINUTES, buckets: int = BUCKETS) -> list[dict]:
    """Requests and spend over time, in equal buckets ending now.

    A bucket with no traffic is present and zero, so the chart has a shape even
    when most of the window is quiet. That is the honest picture: a gap in the
    line is a gap in the traffic, not a gap in the drawing.
    """
    now = datetime.now(timezone.utc)
    span = timedelta(minutes=max(1, minutes))
    start = now - span
    width = span / buckets
    out = [{"t": (start + width * i).isoformat(timespec="seconds"), "requests": 0, "errors": 0,
            "spend_inr": 0.0} for i in range(buckets)]
    for trace in traces:
        when = _when(trace.get("ts"))
        if when is None or when < start or when > now:
            continue
        index = min(buckets - 1, int((when - start) / width))
        slot = out[index]
        slot["requests"] += 1
        slot["spend_inr"] += _num(trace.get("inr"), 0.0)
        if int(_num(trace.get("status"), 0)) >= 500 or str(trace.get("error") or "").strip():
            slot["errors"] += 1
    for slot in out:
        slot["spend_inr"] = round(slot["spend_inr"], 6)
    return out


def first_request(origin: str) -> str:
    """The two commands that put the first trace on this page.

    A dashboard with nothing in it should tell a visitor how to fill it, using
    the real origin of the deployment rather than a placeholder host.
    """
    base = origin.rstrip("/")
    create = (
        f"curl -s -X POST {base}/api/eval/team \\\n"
        "  -H \"X-Admin-Key: $ADMIN_KEY\" -H 'content-type: application/json' \\\n"
        "  -d '{\"rpm\":60,\"budget_inr\":100,\"policy\":\"cheapest\"}'"
    )
    chat = (
        f"curl -s {base}/v1/chat/completions \\\n"
        "  -H \"Authorization: Bearer tm-...\" -H 'content-type: application/json' \\\n"
        "  -d '{\"model\":\"auto\",\"messages\":[{\"role\":\"user\",\"content\":\"Say hi in five words.\"}]}'"
    )
    return create + "\n\n" + chat


IST = timezone(timedelta(hours=5, minutes=30))
MIN_HOURS_FOR_PROJECTION = 0.5
MIN_REQUESTS_FOR_PROJECTION = 10


def today_block(traces: list[dict], now: datetime | None = None) -> dict:
    """Today so far, and a projection only when the rate is worth projecting.

    "Today" is the calendar day in Asia/Kolkata, because that is the day the
    people reading this page are in. The projection is the rate so far carried
    to midnight, and it is labelled as a projection wherever it appears: two
    requests in ten minutes extrapolated to 24 hours is a number that looks
    authoritative and means nothing, so below half an hour of the day or ten
    requests there is no projection at all, only the count and a sentence
    saying what is missing.
    """
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(IST)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = (local - start).total_seconds() / 3600.0

    today = []
    for trace in traces:
        when = _when(trace.get("ts"))
        if when is not None and when >= start:
            today.append(trace)

    requests = len(today)
    spend = round(sum(_num(t.get("inr"), 0.0) for t in today), 6)
    enough = elapsed >= MIN_HOURS_FOR_PROJECTION and requests >= MIN_REQUESTS_FOR_PROJECTION

    out = {
        "day": start.date().isoformat(),
        "timezone": "Asia/Kolkata",
        "hours_elapsed": round(elapsed, 2),
        "requests": requests,
        "spend_inr": spend,
        "projection": None,
        "needs": {"hours": MIN_HOURS_FOR_PROJECTION, "requests": MIN_REQUESTS_FOR_PROJECTION},
    }
    if enough:
        rate_requests = requests / elapsed
        rate_spend = spend / elapsed
        out["projection"] = {
            "requests": int(round(rate_requests * 24)),
            "spend_inr": round(rate_spend * 24, 4),
            "requests_per_hour": round(rate_requests, 2),
            "spend_inr_per_hour": round(rate_spend, 4),
            "based_on": {"requests": requests, "hours": round(elapsed, 2)},
        }
    else:
        out["why_not"] = (
            f"{requests} request{'s' if requests != 1 else ''} in {elapsed:.1f} h today; "
            f"a projection needs at least {MIN_REQUESTS_FOR_PROJECTION} requests and "
            f"{MIN_HOURS_FOR_PROJECTION:g} h of the day")
    return out


def provider_table() -> list[dict]:
    """Every provider this process knows about, and whether it can serve.

    The names come from the running provider table, not from the traces: a
    provider with no traffic still belongs on the page, and a provider the
    process does not have must never appear.
    """
    rows = []
    for name in pv.PROVIDERS:
        entry = pv.PROVIDERS[name]
        rows.append({
            "name": name,
            "provider": name,  # the trace rows use this key; both name the same thing
            "vendor": pv.vendor(name),
            "model": entry.get("model") or "",
            "configured": bool(pv.configured(name)),
            "synthetic": bool(pv.is_synthetic(name)),
            "requests": 0, "errors": 0, "tokens": 0, "spend_inr": 0.0, "share": 0.0,
        })
    return rows


def summarise(traces: list[dict], minutes: int = WINDOW_MINUTES) -> dict:
    """Group trace records by team and by provider, and keep the recent ones.

    `traces` may cover more than the window: the caller passes everything since
    midnight so the today block has the whole day, and the window aggregates are
    taken from the recent part of it.
    """
    now = datetime.now(timezone.utc)
    all_traces = traces
    window_start = now - timedelta(minutes=max(1, minutes))
    in_window = []
    for trace in traces:
        when = _when(trace.get("ts"))
        if when is None or when >= window_start:  # a record with no time still counts
            in_window.append(trace)
    traces = in_window

    teams: dict[str, dict] = {}
    providers: dict[str, dict] = {}
    recent: list[dict] = []
    synthetic = 0
    cache_hits = 0
    fallbacks = 0

    for trace in traces:
        is_synthetic = _truthy(trace.get("synthetic"))
        synthetic += 1 if is_synthetic else 0
        status = int(_num(trace.get("status"), 0))
        failed = status >= 500 or bool(str(trace.get("error") or "").strip())
        latency = _num(trace.get("ms"), 0.0)
        tokens = int(_num(trace.get("tokens"), 0))
        spend = _num(trace.get("inr"), 0.0)
        cache_hits += 1 if str(trace.get("cache") or "") == "hit" else 0
        fallbacks += 1 if str(trace.get("fallbacks") or "").strip() else 0

        team = str(trace.get("team") or "unknown")
        team_row = teams.setdefault(team, _blank("team", team))
        provider = str(trace.get("provider") or "(none)")  # a failed request never got one
        provider_row = providers.setdefault(provider, _blank("provider", provider))
        for row in (team_row, provider_row):
            row["requests"] += 1
            row["errors"] += 1 if failed else 0
            row["latencies"].append(latency)
            row["spend_inr"] += spend
            row["tokens"] += tokens

        recent.append({
            "ts": str(trace.get("ts") or ""),
            "team": team,
            "route": str(trace.get("route") or ""),
            "provider": provider,
            "model": str(trace.get("model") or ""),
            "status": status,
            "tokens": tokens,
            "inr": round(spend, 6),
            "ms": round(latency, 1),
            "cache": str(trace.get("cache") or ""),
            "fallbacks": str(trace.get("fallbacks") or ""),
            "error": str(trace.get("error") or ""),
            "synthetic": is_synthetic,
        })

    team_rows = sorted((_row(row) for row in teams.values()), key=lambda r: (-r["requests"], r["team"]))
    provider_rows = sorted((_row(row) for row in providers.values()), key=lambda r: (-r["requests"], r["provider"]))
    recent.sort(key=lambda r: r["ts"], reverse=True)

    latencies = [_num(t.get("ms"), 0.0) for t in traces]
    errors = sum(1 for t in traces
                 if int(_num(t.get("status"), 0)) >= 500 or str(t.get("error") or "").strip())
    total = len(traces)

    # the provider table this process is actually running with, with traffic merged in
    traffic = {row["provider"]: row for row in provider_rows}
    table = provider_table()
    for row in table:
        hit = traffic.pop(row["name"], None)
        if hit:
            row.update(requests=hit["requests"], errors=hit["errors"], tokens=hit["tokens"],
                       spend_inr=hit["spend_inr"], error_rate=hit["error_rate"],
                       p50_ms=hit["p50_ms"], p95_ms=hit["p95_ms"])
        row["share"] = round(row["requests"] / total, 4) if total else 0.0
    # a cache hit is recorded with the provider "cache"; it is not a provider and
    # must not appear as one with a share of traffic and no key
    traffic.pop("cache", None)
    # a trace can name a provider this process no longer has configured
    for leftover in traffic.values():
        leftover["vendor"] = pv.vendor(leftover["provider"])
        leftover["model"] = ""
        leftover["configured"] = False
        leftover["synthetic"] = False
        leftover["share"] = round(leftover["requests"] / total, 4) if total else 0.0
        table.append(leftover)

    serving = [row["name"] for row in table if row["configured"]]

    return {
        "status": {
            "state": "serving" if serving else "degraded",
            "detail": ("serving from " + ", ".join(serving)) if serving
                      else "no provider configured, so a chat request will answer 503",
            "providers": serving,
        },
        "window": {
            "minutes": minutes,
            "traces": total,
            "requests": total,
            "errors": errors,
            "error_rate": round(errors / total, 4) if total else 0.0,
            "p50_ms": round(percentile(latencies, 0.50), 1),
            "p95_ms": round(percentile(latencies, 0.95), 1),
            "spend_inr": round(sum(r["spend_inr"] for r in team_rows), 4),
            "cache_hits": cache_hits,
            "cache_hit_rate": round(cache_hits / total, 4) if total else 0.0,
            "fallbacks": fallbacks,
            "synthetic": synthetic,
        },
        "teams": team_rows,
        "providers": table,
        "series": series(traces, minutes),
        "recent": recent[:RECENT_ROWS],
        "today": today_block(all_traces, now),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


PAGE = """<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tomato AI Gateway - live</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #0d0f13;
    --panel: #151920;
    --panel-2: #1b2029;
    --line: #262c37;
    --text: #e8ecf2;
    --muted: #98a2b3;
    --accent: #e2563c;
    --accent-soft: rgba(226, 86, 60, .14);
    --good: #3fb950;
    --warn: #d29922;
    --bad: #f85149;
    --radius: 14px;
  }
  html[data-theme="light"] {
    color-scheme: light;
    --bg: #f6f7f9;
    --panel: #ffffff;
    --panel-2: #f0f2f5;
    --line: #e3e6eb;
    --text: #14181f;
    --muted: #5b6472;
    --accent: #c2402a;
    --accent-soft: rgba(194, 64, 42, .1);
    --good: #1a7f37;
    --warn: #8a6100;
    --bad: #b3261e;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
  }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }
  .wrap { max-width: 1080px; margin: 0 auto; padding: 22px 20px 56px; }
  header.top {
    display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
    padding-bottom: 18px; border-bottom: 1px solid var(--line); margin-bottom: 22px;
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 650; letter-spacing: -.01em; }
  .dot { width: 12px; height: 12px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 0 4px var(--accent-soft); }
  .pill {
    display: inline-flex; align-items: center; gap: 7px; padding: 4px 11px; border-radius: 999px;
    border: 1px solid var(--line); background: var(--panel); font-size: 12px; font-weight: 600;
    text-transform: uppercase; letter-spacing: .06em;
  }
  .pill .led { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
  .pill.serving .led { background: var(--good); }
  .pill.degraded { border-color: var(--bad); color: var(--bad); }
  .pill.degraded .led { background: var(--bad); }
  .spacer { flex: 1; }
  .ghost {
    background: var(--panel); color: var(--text); border: 1px solid var(--line);
    border-radius: 9px; padding: 6px 11px; font: inherit; font-size: 13px; cursor: pointer;
  }
  .ghost:hover { background: var(--panel-2); }
  .live { display: inline-flex; align-items: center; gap: 6px; font-size: 11px; color: var(--muted);
          text-transform: uppercase; letter-spacing: .08em; }
  .live .led { width: 7px; height: 7px; border-radius: 50%; background: var(--good); animation: pulse 2.4s ease-in-out infinite; }
  .live.stalled { color: var(--warn); }
  .live.stalled .led { background: var(--warn); animation: none; }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: .25; } }
  @keyframes bump { from { color: var(--accent); transform: translateY(-1px); } to { color: inherit; transform: none; } }
  .bump { animation: bump .55s ease-out; }
  .today {
    display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-bottom: 18px;
  }
  .today .stat { background: var(--panel); }
  .today .v.proj { color: var(--accent); }
  .today .note { color: var(--muted); font-size: 11px; margin-top: 2px; }
  .hero {
    background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius);
    padding: 22px 24px; display: grid; gap: 18px;
  }
  .hero .big { font-size: 46px; font-weight: 680; letter-spacing: -.02em; line-height: 1; }
  .hero .label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .07em; }
  .hero .headline { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }
  .stats { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 12px; }
  .stat { background: var(--panel-2); border: 1px solid var(--line); border-radius: 11px; padding: 11px 13px; }
  .stat .v { font-size: 20px; font-weight: 640; font-variant-numeric: tabular-nums; }
  .stat .k { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .06em; }
  .grid2 { display: grid; grid-template-columns: 1.35fr 1fr; gap: 18px; margin-top: 18px; }
  section.panel {
    background: var(--panel); border: 1px solid var(--line); border-radius: var(--radius); padding: 18px 20px;
  }
  section.panel h2 {
    font-size: 12px; text-transform: uppercase; letter-spacing: .08em; color: var(--muted);
    margin: 0 0 14px; font-weight: 650;
  }
  .chart { width: 100%; height: 190px; display: block; }
  .legend { display: flex; gap: 16px; color: var(--muted); font-size: 12px; margin-top: 8px; }
  .legend i { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 6px; }
  .prov { display: grid; gap: 10px; }
  .prow { display: grid; grid-template-columns: 1fr auto; gap: 4px 12px; align-items: center; }
  .prow .nm { font-weight: 600; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .prow .md { color: var(--muted); font-size: 12px; grid-column: 1 / -1; margin-top: -4px; }
  .chip {
    font-size: 10px; text-transform: uppercase; letter-spacing: .06em; padding: 1px 7px; border-radius: 999px;
    border: 1px solid var(--line); color: var(--muted);
  }
  .chip.on { color: var(--good); border-color: var(--good); }
  .chip.off { color: var(--bad); border-color: var(--bad); }
  .chip.sim { color: var(--warn); border-color: var(--warn); }
  .bar { grid-column: 1 / -1; height: 6px; border-radius: 999px; background: var(--panel-2); overflow: hidden; }
  .bar > span { display: block; height: 100%; background: var(--accent); border-radius: 999px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; font-variant-numeric: tabular-nums; }
  th, td { text-align: right; padding: 8px 10px; border-bottom: 1px solid var(--line); white-space: nowrap; }
  th:first-child, td:first-child { text-align: left; }
  th { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .06em; font-weight: 650; }
  tbody tr:last-child td { border-bottom: 0; }
  .num { font-variant-numeric: tabular-nums; }
  .err { color: var(--bad); }
  .muted { color: var(--muted); }
  .scroll { overflow-x: auto; }
  .banner {
    display: none; margin: 0 0 18px; padding: 11px 14px; border-radius: 11px; font-size: 13px;
    border: 1px solid var(--warn); background: rgba(210, 153, 34, .12);
  }
  .banner b { text-transform: uppercase; letter-spacing: .05em; }
  .empty {
    background: var(--panel); border: 1px dashed var(--line); border-radius: var(--radius);
    padding: 26px 24px; margin-top: 18px;
  }
  .empty h3 { margin: 0 0 6px; font-size: 17px; }
  .empty p { margin: 0 0 14px; color: var(--muted); }
  pre {
    background: var(--panel-2); border: 1px solid var(--line); border-radius: 10px; padding: 13px 15px;
    overflow-x: auto; font-size: 12.5px; line-height: 1.5; margin: 0 0 10px;
  }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  footer { margin-top: 26px; color: var(--muted); font-size: 12px; display: flex; gap: 14px; flex-wrap: wrap; }
  @media (max-width: 900px) {
    .stats { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .today { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .today .stat:last-child { grid-column: 1 / -1; }
    .grid2 { grid-template-columns: 1fr; }
    .hero .big { font-size: 38px; }
  }
  @media (max-width: 480px) {
    .wrap { padding: 16px 14px 44px; }
    .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .today { grid-template-columns: 1fr; }
    .today .stat:last-child { grid-column: auto; }
    .hero { padding: 18px 16px; }
    .hero .big { font-size: 32px; }
    section.panel { padding: 15px 14px; }
    th, td { padding: 7px 8px; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { transition: none !important; animation: none !important; }
  }
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <span class="brand"><span class="dot"></span>Tomato AI Gateway</span>
    <span class="pill" id="pill"><span class="led"></span><span id="pillText">checking</span></span>
    <span class="live" id="liveState"><span class="led"></span><span id="liveText">live</span></span>
    <span class="spacer"></span>
    <button class="ghost" id="theme" type="button" aria-label="Switch theme">light</button>
    <a class="ghost" href="/" style="text-decoration:none">landing</a>
    <a class="ghost" href="/docs" style="text-decoration:none">API</a>
  </header>

  <div class="banner" id="banner"></div>

  <div class="today">
    <div class="stat"><div class="v" id="todayRequests">0</div><div class="k">requests today, IST</div></div>
    <div class="stat"><div class="v" id="todaySpend">&#8377;0.00</div><div class="k">spend today, IST</div></div>
    <div class="stat">
      <div class="v proj" id="todayProjection">&mdash;</div>
      <div class="k">projection to midnight</div>
      <div class="note" id="todayNote">waiting for data</div>
    </div>
  </div>

  <div class="hero">
    <div class="headline">
      <div class="big" id="requests">0</div>
      <div class="label" id="windowLabel">requests in the last hour</div>
    </div>
    <div class="stats">
      <div class="stat"><div class="v" id="errorRate">0%</div><div class="k">error rate</div></div>
      <div class="stat"><div class="v" id="p50">0 ms</div><div class="k">p50 latency</div></div>
      <div class="stat"><div class="v" id="p95">0 ms</div><div class="k">p95 latency</div></div>
      <div class="stat"><div class="v" id="spend">&#8377;0.00</div><div class="k">spend</div></div>
      <div class="stat"><div class="v" id="cacheRate">0%</div><div class="k">cache hit rate</div></div>
      <div class="stat"><div class="v" id="fallbacks">0</div><div class="k">fallbacks</div></div>
    </div>
  </div>

  <div id="empty" class="empty" style="display:none">
    <h3>No requests yet</h3>
    <p>Nothing has been through the gateway in this window, so there is nothing to measure.
       One request is enough to fill this page. Create a team, then ask it something:</p>
    <pre id="curl"></pre>
    <p class="muted" style="margin:0">Create the team with the admin key, then send the chat request with the
       team key it returns.</p>
  </div>

  <div id="live" style="display:none">
    <div class="grid2">
      <section class="panel">
        <h2>Requests and spend</h2>
        <svg class="chart" id="chart" viewBox="0 0 720 190" preserveAspectRatio="none" role="img"
             aria-label="Requests and spend over the window"></svg>
        <div class="legend">
          <span><i style="background:var(--accent)"></i>requests</span>
          <span><i style="background:var(--good)"></i>spend, INR</span>
          <span id="chartRange"></span>
        </div>
      </section>
      <section class="panel">
        <h2>Providers</h2>
        <div class="prov" id="providers"></div>
      </section>
    </div>

    <section class="panel" style="margin-top:18px">
      <h2>Recent requests</h2>
      <div class="scroll">
        <table>
          <thead><tr>
            <th>time (UTC)</th><th>team</th><th>provider</th><th>status</th><th>tokens</th>
            <th>latency</th><th>cost</th><th>cache</th><th>fallback</th>
          </tr></thead>
          <tbody id="recent"></tbody>
        </table>
      </div>
    </section>

    <section class="panel" style="margin-top:18px">
      <h2>By team</h2>
      <div class="scroll">
        <table>
          <thead><tr>
            <th>team</th><th>requests</th><th>errors</th><th>p50</th><th>p95</th><th>tokens</th><th>spend</th>
          </tr></thead>
          <tbody id="teams"></tbody>
        </table>
      </div>
    </section>
  </div>

  <footer>
    <span id="foot">loading</span>
    <span>Every number comes from the trace stream.</span>
    <span>Requests served by a stub provider are marked SIM.</span>
  </footer>
</div>
<script>
(function () {
  var money = function (n) {
    n = Number(n || 0);
    // a per-request cost rounds to nothing at two places, which reads as free
    return '\u20b9' + (Math.abs(n) > 0 && Math.abs(n) < 0.01 ? n.toFixed(4) : n.toFixed(2));
  };
  var pct = function (n) { return (Number(n || 0) * 100).toFixed(1) + '%'; };
  var esc = function (s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  };
  var latency = function (ms) {
    // a 32 second p95 is a number a person reads as 32.0 s, not 31954.3 ms
    ms = Number(ms || 0);
    return ms >= 1000 ? (ms / 1000).toFixed(1) + ' s' : ms + ' ms';
  };
  var dash = function (s) { return (s === '' || s === null || s === undefined) ? '<span class="muted">-</span>' : esc(s); };
  var clock = function (ts) {
    // 2026-12-26T11:00:20.515829+00:00 -> 2026-12-26 11:00:20
    return String(ts || '').replace('T', ' ').replace('+00:00', '').replace('Z', '')
      .replace(/\.\d+$/, '').slice(0, 19);
  };
  var adminKey = new URLSearchParams(location.search).get('admin_key') || '';

  // theme: remembered, and defaulting to dark like the rest of the product
  var root = document.documentElement;
  var saved = new URLSearchParams(location.search).get('theme');  // a link can pick one
  if (saved !== 'light' && saved !== 'dark') {
    try { saved = localStorage.getItem('tomato-theme'); } catch (e) { saved = null; }
  }
  if (saved === 'light' || saved === 'dark') { root.setAttribute('data-theme', saved); }
  var themeButton = document.getElementById('theme');
  var paint = function () {
    themeButton.textContent = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
  };
  paint();
  themeButton.addEventListener('click', function () {
    var next = root.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
    root.setAttribute('data-theme', next);
    try { localStorage.setItem('tomato-theme', next); } catch (e) {}
    paint();
  });

  // The exact two commands that make the first request. Built on the server from
  // the request's own origin and JSON-encoded, so no quoting has to survive here.
  var curlText = __CURL__;
  document.getElementById('curl').textContent = curlText;

  function drawChart(points) {
    var svg = document.getElementById('chart');
    var W = 720, H = 190, pad = 6;
    var maxR = 0, maxS = 0;
    points.forEach(function (p) { maxR = Math.max(maxR, p.requests); maxS = Math.max(maxS, p.spend_inr); });
    maxR = Math.max(1, maxR); maxS = Math.max(0.0001, maxS);
    var n = points.length || 1;
    var slot = (W - pad * 2) / n;
    var barW = Math.max(3, slot * 0.56);
    var parts = [];
    var line = [];
    points.forEach(function (p, i) {
      var h = (p.requests / maxR) * (H - pad * 2);
      var x = pad + slot * i + (slot - barW) / 2;
      var y = H - pad - h;
      parts.push('<rect x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + barW.toFixed(1) +
        '" height="' + Math.max(0, h).toFixed(1) + '" rx="2" fill="var(--accent)" opacity="' +
        (p.requests ? '0.9' : '0.18') + '"></rect>');
      var ly = H - pad - (p.spend_inr / maxS) * (H - pad * 2);
      line.push((pad + slot * i + slot / 2).toFixed(1) + ',' + ly.toFixed(1));
    });
    if (line.length > 1) {
      parts.push('<polyline points="' + line.join(' ') + '" fill="none" stroke="var(--good)" ' +
        'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"></polyline>');
    }
    parts.push('<line x1="0" y1="' + (H - pad) + '" x2="' + W + '" y2="' + (H - pad) +
      '" stroke="var(--line)" stroke-width="1"></line>');
    svg.innerHTML = parts.join('');
  }

  function renderToday(t) {
    document.getElementById('todayRequests').textContent = t.requests;
    document.getElementById('todaySpend').textContent = money(t.spend_inr);
    var value = document.getElementById('todayProjection');
    var note = document.getElementById('todayNote');
    if (t.projection) {
      value.innerHTML = '&asymp; ' + t.projection.requests + ' requests &middot; ' + money(t.projection.spend_inr);
      // say what it is, and what it is made of, every time it is shown
      note.textContent = 'projection, not a measurement: the rate over ' +
        t.projection.based_on.hours + ' h of today (' + t.projection.based_on.requests +
        ' requests), carried to midnight';
    } else {
      value.textContent = 'not enough data yet';
      note.textContent = t.why_not || 'no requests today';
    }
  }

  var lastSeen = {};
  function bump(id, value) {
    if (lastSeen[id] !== undefined && lastSeen[id] !== value) {
      var el = document.getElementById(id);
      el.classList.remove('bump');
      void el.offsetWidth;  // restart the animation
      el.classList.add('bump');
    }
    lastSeen[id] = value;
  }

  function render(d) {
    var w = d.window, st = d.status || {state: 'degraded', detail: ''};
    var pill = document.getElementById('pill');
    pill.className = 'pill ' + (st.state === 'serving' ? 'serving' : 'degraded');
    document.getElementById('pillText').textContent =
      st.state === 'serving' ? ('serving \u00b7 ' + (st.providers || []).join(', ')) : 'degraded \u00b7 no provider';

    var banner = document.getElementById('banner');
    if (w.synthetic > 0) {
      banner.style.display = 'block';
      banner.innerHTML = '<b>Simulated data</b> &mdash; ' + w.synthetic + ' of ' + w.requests +
        ' requests in this window came from a stub provider, not a real model. Latency, tokens and spend ' +
        'here are simulated and must not be presented as a real provider\u2019s.';
    } else {
      banner.style.display = 'none';
    }

    bump('requests', w.requests);
    bump('todayRequests', (d.today || {}).requests);
    document.getElementById('requests').textContent = w.requests;
    renderToday(d.today || {requests: 0, spend_inr: 0, projection: null});
    document.getElementById('windowLabel').textContent = 'requests in the last ' +
      (w.minutes >= 60 ? Math.round(w.minutes / 60) + ' hour' + (w.minutes >= 120 ? 's' : '') : w.minutes + ' minutes');
    document.getElementById('errorRate').textContent = pct(w.error_rate);
    document.getElementById('p50').textContent = latency(w.p50_ms);
    document.getElementById('p95').textContent = latency(w.p95_ms);
    document.getElementById('spend').textContent = money(w.spend_inr);
    document.getElementById('cacheRate').textContent = pct(w.cache_hit_rate);
    document.getElementById('fallbacks').textContent = w.fallbacks;

    var hasData = w.requests > 0;
    document.getElementById('empty').style.display = hasData ? 'none' : 'block';
    document.getElementById('live').style.display = hasData ? 'block' : 'none';
    if (hasData) {
      drawChart(d.series || []);
      var first = (d.series && d.series.length) ? clock(d.series[0].t).slice(11, 16) : '';
      var last = (d.series && d.series.length) ? clock(d.series[d.series.length - 1].t).slice(11, 16) : '';
      document.getElementById('chartRange').textContent = first && last ? (first + ' \u2192 ' + last + ' UTC') : '';
    }

    document.getElementById('providers').innerHTML = (d.providers || []).map(function (p) {
      var chip = p.configured ? '<span class="chip on">configured</span>' : '<span class="chip off">no key</span>';
      var sim = p.synthetic ? '<span class="chip sim">stub</span>' : '';
      return '<div class="prow"><div class="nm">' + esc(p.name) + ' ' + chip + ' ' + sim + '</div>' +
        '<div class="num">' + pct(p.share) + '</div>' +
        '<div class="md">' + esc(p.vendor) + (p.model ? ' \u00b7 ' + esc(p.model) : ' \u00b7 no model set') +
        ' \u00b7 ' + p.requests + (p.requests === 1 ? ' request' : ' requests') + '</div>' +
        '<div class="bar"><span style="width:' + Math.min(100, (p.share || 0) * 100).toFixed(1) + '%"></span></div></div>';
    }).join('') || '<div class="muted">no provider in this build</div>';

    document.getElementById('recent').innerHTML = (d.recent || []).map(function (r) {
      var cls = r.status >= 500 ? 'err' : (r.status >= 400 ? 'muted' : '');
      var sim = r.synthetic ? ' <span class="chip sim">sim</span>' : '';
      return '<tr><td>' + esc(clock(r.ts)) + '</td><td>' + dash(r.team) + '</td>' +
        '<td>' + esc(r.provider) + sim + '</td><td class="' + cls + '">' + (r.status || '-') + '</td>' +
        '<td>' + r.tokens + '</td><td>' + latency(r.ms) + '</td><td>' + money(r.inr) + '</td>' +
        '<td>' + (r.cache === 'hit' ? 'hit' : '<span class="muted">' + (r.cache || '-') + '</span>') + '</td>' +
        '<td>' + dash(r.fallbacks) + '</td></tr>';
    }).join('');

    document.getElementById('teams').innerHTML = (d.teams || []).map(function (t) {
      return '<tr><td>' + esc(t.team) + '</td><td>' + t.requests + '</td><td>' + t.errors + '</td>' +
        '<td>' + t.p50_ms + ' ms</td><td>' + t.p95_ms + ' ms</td><td>' + t.tokens + '</td>' +
        '<td>' + money(t.spend_inr) + '</td></tr>';
    }).join('');

    document.getElementById('foot').textContent = 'updated ' + clock(d.generated_at) + ' UTC \u00b7 ' +
      w.traces + ' traces in the window';
  }

  // Gentle by design: this runs on a free instance that sleeps, and a page left
  // open in a background tab should cost nothing at all.
  var POLL_MS = 10000;
  var MAX_FAILURES = 4;
  var failures = 0;
  var timer = null;
  var lastOk = null;

  function setLive(state, text) {
    var live = document.getElementById('liveState');
    live.className = 'live' + (state === 'ok' ? '' : ' stalled');
    document.getElementById('liveText').textContent = text;
  }

  function stop(reason) {
    if (timer) { clearInterval(timer); timer = null; }
    setLive('stalled', reason);
  }

  function tick() {
    if (document.hidden) { return; }  // a hidden tab asks the server for nothing
    var target = new URL('traces/summary', location.href);
    if (adminKey) { target.searchParams.set('admin_key', adminKey); }
    fetch(target, {cache: 'no-store'}).then(function (r) {
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    }).then(function (d) {
      failures = 0;
      lastOk = Date.now();
      render(d);
      setLive('ok', 'live');
    }).catch(function (e) {
      failures += 1;
      document.getElementById('foot').textContent = 'summary unavailable (' + failures + '/' +
        MAX_FAILURES + '): ' + e;
      if (failures >= MAX_FAILURES) { stop('paused'); }  // stop rather than hammer a down service
    });
  }

  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) { failures = 0; tick(); }  // catch up the moment it is visible again
  });

  tick();
  timer = setInterval(tick, POLL_MS);
  setInterval(function () {
    if (lastOk) {
      var seconds = Math.round((Date.now() - lastOk) / 1000);
      document.getElementById('foot').textContent = 'updated ' + seconds + ' s ago \u00b7 refreshed every ' +
        (POLL_MS / 1000) + ' s';
    }
  }, 1000);
})();
</script>
</body>
</html>
"""


def build_router(get_store) -> APIRouter:
    router = APIRouter()

    def off() -> JSONResponse:
        return JSONResponse({"error": {"message": "Not found", "type": "not_found", "code": "not_found"}}, 404)

    async def gather(request: Request) -> list[dict]:
        store = await get_store(request)
        minutes = int(_num(request.query_params.get("minutes"), WINDOW_MINUTES))
        # the window plus the whole of today in Asia/Kolkata, so the today block
        # and its projection see the day rather than the last hour
        local = datetime.now(timezone.utc).astimezone(IST)
        since_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
        day_minutes = (datetime.now(timezone.utc) - since_local).total_seconds() / 60.0
        since = datetime.now(timezone.utc) - timedelta(minutes=max(1, minutes, day_minutes))
        traces = await store.recent_traces(MAX_TRACES)
        kept = []
        for trace in traces:
            stamp = str(trace.get("ts") or "")
            try:
                when = datetime.fromisoformat(stamp)
            except ValueError:
                kept.append(trace)  # a record without a usable timestamp still counts
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when >= since:
                kept.append(trace)
        return kept

    @router.get("/api/eval/traces/summary")
    async def traces_summary(request: Request):
        if not hooks_on():
            return off()
        minutes = int(_num(request.query_params.get("minutes"), WINDOW_MINUTES))
        return summarise(await gather(request), minutes=max(1, minutes))

    @router.get("/api/eval/dashboard", response_class=HTMLResponse)
    async def dashboard(request: Request):
        if not hooks_on():
            return off()
        return HTMLResponse(PAGE.replace("__CURL__", json.dumps(first_request(str(request.base_url)))))

    return router
