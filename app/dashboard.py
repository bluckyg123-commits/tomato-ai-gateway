"""M7: the dashboard.

Two parts: a pure summary function over trace records, and a page that shows it.
No build step and no CDN, because the deploy target is a single 512MB machine
and a dashboard that needs npm to render is a dashboard that breaks in front of
a judge.

What it reports: per team, requests, error rate, p50 and p95 latency in ms, and
spend in INR. Totals across teams as well. Nothing here writes anything.
"""
import math
import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

WINDOW_MINUTES = 60
MAX_TRACES = 5000


def hooks_on() -> bool:
    """Same switch as the rest of /api/eval: the dashboard is demo surface."""
    return os.getenv("EVAL_HOOKS") == "true"


def _num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile. No interpolation, no surprises."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def summarise(traces: list[dict]) -> dict:
    """Group trace records by team and reduce them to the numbers on the page."""
    teams: dict[str, dict] = {}
    for trace in traces:
        team = str(trace.get("team") or "unknown")
        row = teams.setdefault(team, {"team": team, "requests": 0, "errors": 0,
                                      "latencies": [], "spend_inr": 0.0, "tokens": 0})
        row["requests"] += 1
        status = int(_num(trace.get("status"), 0))
        if status >= 500 or str(trace.get("error") or "").strip():
            row["errors"] += 1
        row["latencies"].append(_num(trace.get("ms"), 0.0))
        row["spend_inr"] += _num(trace.get("inr"), 0.0)
        row["tokens"] += int(_num(trace.get("tokens"), 0))

    rows = []
    for row in teams.values():
        latencies = row.pop("latencies")
        row["p50_ms"] = round(percentile(latencies, 0.50), 1)
        row["p95_ms"] = round(percentile(latencies, 0.95), 1)
        row["error_rate"] = round(row["errors"] / row["requests"], 4) if row["requests"] else 0.0
        row["spend_inr"] = round(row["spend_inr"], 4)
        rows.append(row)
    rows.sort(key=lambda r: (-r["requests"], r["team"]))

    total_requests = sum(r["requests"] for r in rows)
    total_errors = sum(r["errors"] for r in rows)
    all_latencies = [t for t in (_num(x.get("ms"), 0.0) for x in traces)]
    return {
        "window": {
            "traces": len(traces),
            "requests": total_requests,
            "error_rate": round(total_errors / total_requests, 4) if total_requests else 0.0,
            "p50_ms": round(percentile(all_latencies, 0.50), 1),
            "p95_ms": round(percentile(all_latencies, 0.95), 1),
            "spend_inr": round(sum(r["spend_inr"] for r in rows), 4),
        },
        "teams": rows,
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
 p.sub { margin: 0 0 20px; opacity: .7; font-size: 13px; }
 .cards { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 24px; }
 .card { border: 1px solid rgba(128,128,128,.35); border-radius: 10px; padding: 12px 16px; min-width: 130px; }
 .card b { display: block; font-size: 22px; font-weight: 600; }
 .card span { font-size: 12px; opacity: .7; text-transform: uppercase; letter-spacing: .04em; }
 table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
 th, td { text-align: right; padding: 6px 10px; border-bottom: 1px solid rgba(128,128,128,.25); }
 th:first-child, td:first-child { text-align: left; }
 th { font-size: 12px; text-transform: uppercase; letter-spacing: .04em; opacity: .7; }
 .err { color: #b3261e; }
 footer { margin-top: 20px; font-size: 12px; opacity: .6; }
</style></head>
<body>
<h1>Tomato AI Gateway</h1>
<p class="sub">Live from the trace stream. Refreshes every 5 seconds.</p>
<div class="cards" id="cards"></div>
<table>
 <thead><tr><th>team</th><th>requests</th><th>error rate</th><th>p50 ms</th><th>p95 ms</th><th>spend INR</th><th>tokens</th></tr></thead>
 <tbody id="rows"></tbody>
</table>
<footer id="foot"></footer>
<script>
const money = n => Number(n).toFixed(2);
const pct = n => (Number(n) * 100).toFixed(1) + '%';
function card(label, value) { return `<div class="card"><b>${value}</b><span>${label}</span></div>`; }
async function tick() {
  try {
    // relative to this page, so it still works behind a path prefix
    const r = await fetch(new URL('traces/summary', location.href), {cache: 'no-store'});
    const d = await r.json();
    const w = d.window;
    document.getElementById('cards').innerHTML =
      card('requests', w.requests) + card('error rate', pct(w.error_rate)) +
      card('p50', w.p50_ms + ' ms') + card('p95', w.p95_ms + ' ms') +
      card('spend', '₹' + money(w.spend_inr));
    document.getElementById('rows').innerHTML = d.teams.map(t => `<tr>
      <td>${t.team}</td><td>${t.requests}</td>
      <td class="${t.error_rate > 0 ? 'err' : ''}">${pct(t.error_rate)}</td>
      <td>${t.p50_ms}</td><td>${t.p95_ms}</td><td>${money(t.spend_inr)}</td><td>${t.tokens}</td>
    </tr>`).join('') || '<tr><td colspan="7">no requests yet</td></tr>';
    document.getElementById('foot').textContent =
      'last ' + d.window.traces + ' traces, generated ' + d.generated_at;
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

    def off() -> JSONResponse:
        return JSONResponse({"error": {"message": "Not found", "type": "not_found", "code": "not_found"}}, 404)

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
