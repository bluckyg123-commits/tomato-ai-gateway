"""M7: the dashboard.

Three parts: a pure summary function over trace records, a page that shows it,
and a visible warning when the data is simulated.

No build step and no CDN, because the deploy target is a single 512MB machine
and a dashboard that needs npm to render is a dashboard that breaks in front of
a judge.

What it reports: per team and per provider, requests, error rate, p50 and p95
latency, spend and tokens; the most recent requests one row each; and a banner
that says plainly when any of it came from a stub provider instead of a real
model. Nothing here writes anything.
"""
import math
import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

WINDOW_MINUTES = 60
MAX_TRACES = 5000
RECENT_ROWS = 50


def hooks_on() -> bool:
    """Same switch as the rest of /api/eval: the dashboard is demo surface."""
    return os.getenv("EVAL_HOOKS") == "true"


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


def summarise(traces: list[dict]) -> dict:
    """Group trace records by team and by provider, and keep the recent ones."""
    teams: dict[str, dict] = {}
    providers: dict[str, dict] = {}
    recent: list[dict] = []
    synthetic = 0

    for trace in traces:
        is_synthetic = _truthy(trace.get("synthetic"))
        synthetic += 1 if is_synthetic else 0
        status = int(_num(trace.get("status"), 0))
        failed = status >= 500 or bool(str(trace.get("error") or "").strip())
        latency = _num(trace.get("ms"), 0.0)
        tokens = int(_num(trace.get("tokens"), 0))
        spend = _num(trace.get("inr"), 0.0)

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
    return {
        "window": {
            "traces": len(traces),
            "requests": len(traces),
            "errors": errors,
            "error_rate": round(errors / len(traces), 4) if traces else 0.0,
            "p50_ms": round(percentile(latencies, 0.50), 1),
            "p95_ms": round(percentile(latencies, 0.95), 1),
            "spend_inr": round(sum(r["spend_inr"] for r in team_rows), 4),
            "synthetic": synthetic,
        },
        "teams": team_rows,
        "providers": provider_rows,
        "recent": recent[:RECENT_ROWS],
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tomato gateway - live</title>
<style>
 :root { color-scheme: light dark; }
 body { font: 15px/1.5 system-ui, -apple-system, Segoe UI, sans-serif; margin: 0; padding: 24px; }
 h1 { font-size: 18px; margin: 0 0 4px; }
 h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .05em; opacity: .65; margin: 28px 0 8px; }
 p.sub { margin: 0 0 20px; opacity: .7; font-size: 13px; }
 .banner { display: none; margin: 0 0 20px; padding: 10px 14px; border-radius: 8px;
           border: 1px solid #b26a00; background: rgba(255,170,0,.14); color: inherit; font-size: 13px; }
 .banner b { text-transform: uppercase; letter-spacing: .04em; }
 .cards { display: flex; flex-wrap: wrap; gap: 12px; }
 .card { border: 1px solid rgba(128,128,128,.35); border-radius: 10px; padding: 12px 16px; min-width: 130px; }
 .card b { display: block; font-size: 22px; font-weight: 600; }
 .card span { font-size: 12px; opacity: .7; text-transform: uppercase; letter-spacing: .04em; }
 table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; font-size: 13px; }
 th, td { text-align: right; padding: 6px 10px; border-bottom: 1px solid rgba(128,128,128,.25); white-space: nowrap; }
 th:first-child, td:first-child { text-align: left; }
 th { font-size: 11px; text-transform: uppercase; letter-spacing: .04em; opacity: .7; }
 .err { color: #b3261e; }
 .sim { display: inline-block; font-size: 10px; text-transform: uppercase; letter-spacing: .05em;
        border: 1px solid #b26a00; color: #b26a00; border-radius: 4px; padding: 0 4px; margin-left: 6px; }
 .muted { opacity: .55; }
 footer { margin-top: 20px; font-size: 12px; opacity: .6; }
</style></head>
<body>
<h1>Tomato AI Gateway</h1>
<p class="sub">Live from the trace stream. Refreshes every 5 seconds.</p>
<div class="banner" id="banner"></div>

<div class="cards" id="cards"></div>

<h2>By team</h2>
<table>
 <thead><tr><th>team</th><th>requests</th><th>error rate</th><th>p50 ms</th><th>p95 ms</th><th>spend INR</th><th>tokens</th></tr></thead>
 <tbody id="teams"></tbody>
</table>

<h2>By provider</h2>
<table>
 <thead><tr><th>provider</th><th>requests</th><th>error rate</th><th>p50 ms</th><th>p95 ms</th><th>tokens</th></tr></thead>
 <tbody id="providers"></tbody>
</table>

<h2>Recent requests</h2>
<table>
 <thead><tr><th>time (UTC)</th><th>route</th><th>provider</th><th>model</th><th>tokens</th><th>INR</th><th>ms</th><th>cache</th><th>fallback</th><th>error</th></tr></thead>
 <tbody id="recent"></tbody>
</table>

<footer id="foot"></footer>
<script>
const money = n => Number(n).toFixed(2);
const pct = n => (Number(n) * 100).toFixed(1) + '%';
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const simChip = r => r ? '<span class="sim">sim</span>' : '';
const dash = s => (s === '' || s === null || s === undefined) ? '<span class="muted">-</span>' : esc(s);
function card(label, value) { return `<div class="card"><b>${value}</b><span>${label}</span></div>`; }

const adminKey = new URLSearchParams(location.search).get('admin_key') || '';

async function tick() {
  try {
    const target = new URL('traces/summary', location.href);
    if (adminKey) target.searchParams.set('admin_key', adminKey);  // a page cannot send a header
    const r = await fetch(target, {cache: 'no-store'});
    const d = await r.json();
    const w = d.window;

    const banner = document.getElementById('banner');
    if (w.synthetic > 0) {
      banner.style.display = 'block';
      banner.innerHTML = `<b>Simulated data</b> &mdash; ${w.synthetic} of ${w.requests} requests in this window
        came from a stub provider, not a real model. Latency, token counts and spend here are simulated and must not be
        presented as a real provider's.`;
    } else {
      banner.style.display = 'none';
    }

    document.getElementById('cards').innerHTML =
      card('requests', w.requests) + card('error rate', pct(w.error_rate)) +
      card('p50', w.p50_ms + ' ms') + card('p95', w.p95_ms + ' ms') +
      card('spend', '₹' + money(w.spend_inr));

    document.getElementById('teams').innerHTML = d.teams.map(t => `<tr>
      <td>${esc(t.team)}</td><td>${t.requests}</td>
      <td class="${t.error_rate > 0 ? 'err' : ''}">${pct(t.error_rate)}</td>
      <td>${t.p50_ms}</td><td>${t.p95_ms}</td><td>${money(t.spend_inr)}</td><td>${t.tokens}</td>
    </tr>`).join('') || '<tr><td colspan="7" class="muted">no requests yet</td></tr>';

    document.getElementById('providers').innerHTML = d.providers.map(p => `<tr>
      <td>${esc(p.provider)}</td><td>${p.requests}</td>
      <td class="${p.error_rate > 0 ? 'err' : ''}">${pct(p.error_rate)}</td>
      <td>${p.p50_ms}</td><td>${p.p95_ms}</td><td>${p.tokens}</td>
    </tr>`).join('') || '<tr><td colspan="6" class="muted">no requests yet</td></tr>';

    document.getElementById('recent').innerHTML = d.recent.map(r => `<tr>
      <td>${esc((r.ts || '').replace('T', ' ').replace('+00:00', ''))}</td>
      <td>${dash(r.route)}</td>
      <td>${esc(r.provider)}${simChip(r.synthetic)}</td>
      <td>${dash(r.model)}</td><td>${r.tokens}</td><td>${money(r.inr)}</td><td>${r.ms}</td>
      <td class="${r.cache === 'hit' ? '' : 'muted'}">${dash(r.cache)}</td>
      <td>${dash(r.fallbacks)}</td>
      <td class="${r.error ? 'err' : 'muted'}">${dash(r.error)}</td>
    </tr>`).join('') || '<tr><td colspan="10" class="muted">no requests yet</td></tr>';

    document.getElementById('foot').textContent =
      'last ' + w.traces + ' traces, generated ' + d.generated_at;
  } catch (e) {
    document.getElementById('foot').textContent = 'summary unavailable: ' + e;
  }
}
tick(); setInterval(tick, 5000);
</script>
</body></html>
"""


def build_router(get_store) -> APIRouter:
    router = APIRouter()

    def off() -> JSONResponse:
        return JSONResponse({"error": {"message": "Not found", "type": "not_found", "code": "not_found"}}, 404)

    async def gather(request: Request) -> list[dict]:
        store = await get_store(request)
        minutes = int(_num(request.query_params.get("minutes"), WINDOW_MINUTES))
        since = datetime.now(timezone.utc) - timedelta(minutes=max(1, minutes))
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
        return summarise(await gather(request))

    @router.get("/api/eval/dashboard", response_class=HTMLResponse)
    async def dashboard(request: Request):
        if not hooks_on():
            return off()
        return HTMLResponse(PAGE)

    return router
