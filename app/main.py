"""Tomato AI Gateway: OpenAI-compatible front door with routing, limits and guards."""
import asyncio
import hashlib
import html
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from . import admin
from . import env
from . import agent
from . import cache as semantic_cache
from . import control
from . import dashboard
from . import prompts
from . import providers as pv
from . import schema as json_schema
from .guard import blocked, redact
from .limits import Reservation, estimate_cost
from .store import MemoryStore, PostgresStore, build_store

MESSAGES = {
    "rate_limit_exceeded": "Rate limit exceeded",
    "budget_exceeded": "Team budget exhausted",
    "token_budget_exceeded": "Team token budget exhausted",
}

_background: set = set()


def spawn(coro) -> None:
    """Run a side task (a trace write) without holding up the response."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


class Team(BaseModel):
    rpm: int = 60
    budget_inr: float = 100.0
    token_budget: int | None = None
    blocked_topics: list[str] = []
    policy: str = "cheapest"


def failed_message(attempt) -> str:
    """Why every provider failed, in the words an operator needs.

    Provider names and HTTP statuses only: never a key, a header or a body, so
    this can sit in a public error response. "gemini 400" means the key or the
    request was rejected; "gemini 404" means the model is not available to that
    key; "gemini skipped" means the breaker is open from an earlier failure.
    """
    detail = getattr(attempt, "detail", None) or []
    if detail:
        return "All providers failed: " + ", ".join(detail)
    if not pv.usable():
        return ("No provider is configured: set GROQ_API_KEY and GEMINI_API_KEY "
                "(or NAME_API_KEY for any other provider) and retry")
    return "All providers failed"


def error(status: int, msg: str, code: str) -> JSONResponse:
    return JSONResponse({"error": {"message": msg, "type": code, "code": code}}, status)


def hooks_on() -> bool:
    return env.flag("EVAL_HOOKS")


def safe_error(exc: Exception) -> str:
    """An error for the health check, with anything credential-shaped removed.

    A driver message can quote the URL it failed on, and a URL can carry a
    password. The type name is the useful part; the rest is scrubbed.
    """
    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"]+", "[url]", text)
    text = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "[host]", text)
    return text[:200]


def key_hash(authorization: str) -> str:
    return hashlib.sha256(authorization.removeprefix("Bearer ").encode()).hexdigest()


def chaos_provider(header: str) -> str | None:
    """Read fail-provider=<name> out of X-Tomato-Chaos; ignore anything else."""
    for part in header.split(";"):
        key, _, value = part.partition("=")
        if key.strip() == "fail-provider" and value.strip():
            return value.strip()
    return None


def usage_tokens(data: dict) -> int:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        extra = data.get("x_groq")
        usage = extra.get("usage") if isinstance(extra, dict) else None
    if not isinstance(usage, dict):
        return 0
    try:
        return int(usage.get("total_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def sse_payload(line: str) -> dict | None:
    if not line.startswith("data:"):
        return None
    raw = line[5:].strip()
    if not raw or raw == "[DONE]":
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def track_usage(seen: dict, line: str) -> None:
    """Keep the last frame that carries usage; providers send it once."""
    data = sse_payload(line)
    if data and usage_tokens(data):
        seen.clear()
        seen.update(data)


def charge_for(tokens: int, name: str | None, fallback_price: float) -> float:
    price = pv.PROVIDERS[name]["price"] if name else fallback_price
    return tokens / 1000 * price


async def open_stream(body: dict, policy: str, failed: str | None):
    """Open a provider stream and read its first data frame.

    A provider that answers 200 and then sends an error frame has not put
    anything on the client's wire yet, so we can still fall back to the next
    provider instead of handing the caller a stream that is dead on arrival.
    """
    skip: set[str] = set()
    while True:
        attempt = await pv.call(body, policy, failed, skip)
        if attempt.response is None:
            return None
        lines = attempt.response.aiter_lines()
        head: list[str] = []
        first: dict | None = None
        try:
            while True:
                line = await lines.__anext__()
                head.append(line)
                first = sse_payload(line)
                if first is not None or line.startswith("data:"):
                    break
        except StopAsyncIteration:
            pass
        except httpx.HTTPError:
            first = {"error": "stream failed before first frame"}
        if first is not None and first.get("error"):
            if attempt.name:
                await pv.breakers.record(attempt.name, False)
            skip.add(attempt.name or "")
            attempt.fallbacks.append(attempt.name or "")
            await attempt.response.aclose()
            continue
        return attempt, head, lines


async def relay(attempt: pv.Attempt, head: list[str], lines, res: Reservation, store, trace: dict, started: float):
    """Forward provider frames, and never end a stream without saying so."""
    seen: dict = {}
    try:
        for line in head:
            track_usage(seen, line)
            yield line + "\n"
        async for line in lines:
            track_usage(seen, line)
            yield line + "\n"
    except asyncio.CancelledError:
        raise  # client went away; the finally below still settles
    except Exception as exc:
        if attempt.name:
            await pv.breakers.record(attempt.name, False)
        # Headers are already on the wire, so a fallback is not possible here.
        # The honest ending is a terminal error event, not a silent truncation.
        trace["error"] = "upstream_stream_error"
        body = {
            "error": {
                "message": f"Upstream provider failed mid-stream ({type(exc).__name__})",
                "type": "upstream_stream_error",
                "code": "upstream_stream_error",
            }
        }
        yield "data: " + json.dumps(body) + "\n\n"
        yield "data: [DONE]\n\n"
    finally:
        tokens = usage_tokens(seen)
        await store.settle(res, tokens=tokens, price_per_1k=pv.PROVIDERS[attempt.name]["price"] if attempt.name else None)
        trace.update(tokens=tokens, inr=round(charge_for(tokens, attempt.name, store.price_per_1k), 6),
                     ms=round((time.perf_counter() - started) * 1000, 1))
        spawn(store.trace(trace))
        await attempt.response.aclose()


def landing_page(report: dict) -> str:
    """One small page, no framework and no build step.

    It reads the same state /healthz does and says plainly what is and is not
    configured. Nothing secret is rendered: the admin key is reported as set or
    not set, never by value, so the dashboard link carries no key.
    """
    esc = html.escape
    ok = report.get("ok")
    providers = report.get("providers") or {}
    usable = providers.get("usable") or []
    vendors = providers.get("vendors") or []
    models = {name: pv.PROVIDERS.get(name, {}).get("model", "") for name in usable}

    def line(label: str, value: str, good: bool | None = None) -> str:
        colour = "" if good is None else ("good" if good else "bad")
        return f'<div class="row"><span class="k">{esc(label)}</span><span class="v {colour}">{value}</span></div>'

    provider_rows = "".join(
        line(name, esc(models[name] or "no model set")) for name in usable)
    if not usable:
        provider_rows = (
            '<div class="row"><span class="k">providers</span><span class="v bad">'
            'none configured &mdash; set <code>GROQ_API_KEY</code> and <code>GEMINI_API_KEY</code> '
            'on this service and a chat request will be routed</span></div>'
        )

    postgres = report.get("postgres") or {}
    redis = report.get("redis") or {}
    def dep(name: str, entry: dict) -> str:
        if not entry.get("configured"):
            return line(name, "not configured &mdash; state is in memory", None)
        if entry.get("reachable"):
            return line(name, "configured and reachable", True)
        return line(name, f"configured but unreachable: {esc(str(entry.get('error') or ''))}", False)

    admin = report.get("admin_key") or {}
    if not ok:
        badge = '<span class="badge bad">degraded</span>'
    elif not usable:
        # Up and answering /healthz, but it cannot serve a chat request: say so
        # rather than showing a green badge over an empty provider list.
        badge = '<span class="badge bad">degraded</span>'
    else:
        badge = '<span class="badge good">healthy</span>'

    dash_note = ("read-only and open to anyone; writing to the eval surface needs "
                 "<code>ADMIN_KEY</code>" if admin.get("set")
                 else "read-only and open, because ADMIN_KEY is not set")

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tomato AI Gateway</title>
<style>
 :root {{ color-scheme: light dark; }}
 body {{ font: 15px/1.55 system-ui, -apple-system, Segoe UI, sans-serif; margin: 0; padding: 40px 24px; max-width: 720px; }}
 h1 {{ font-size: 22px; margin: 0 0 6px; }}
 p.lead {{ margin: 0 0 24px; opacity: .8; }}
 .badge {{ font-size: 11px; text-transform: uppercase; letter-spacing: .06em; padding: 2px 8px;
           border-radius: 999px; border: 1px solid currentColor; margin-left: 8px; }}
 .good {{ color: #1a7f37; }} .bad {{ color: #b3261e; }} .warn {{ color: #8a6100; }}
 .card {{ border: 1px solid rgba(128,128,128,.35); border-radius: 10px; padding: 14px 18px; margin: 0 0 20px; }}
 .row {{ display: flex; gap: 12px; padding: 3px 0; }}
 .k {{ min-width: 110px; opacity: .65; }}
 .v {{ font-variant-numeric: tabular-nums; }}
 h2 {{ font-size: 12px; text-transform: uppercase; letter-spacing: .05em; opacity: .65; margin: 26px 0 8px; }}
 ul {{ margin: 0; padding-left: 18px; }} li {{ margin: 3px 0; }}
 code {{ font-size: 13px; }}
 footer {{ margin-top: 28px; font-size: 12px; opacity: .6; }}
</style></head>
<body>
<h1>Tomato AI Gateway {badge}</h1>
<p class="lead">An OpenAI-compatible gateway in front of several LLM providers: routing by
policy, per-team budgets and rate limits, fallback and circuit breakers, a safe semantic
cache, and a trace for every request.</p>

<div class="card">
{provider_rows}
{line("vendors", esc(", ".join(vendors)) if vendors else "none")}
{dep("postgres", postgres)}
{dep("redis", redis)}
{line("traces", esc(str(report.get("traces") or "memory")))}
{line("semantic cache", "configured" if (report.get("semantic_cache") or {}).get("configured") else "off")}
{line("embedding model", esc(str(report.get("embed_model") or "")))}
{line("admin key", "set" if admin.get("set") else "not set")}
</div>

<h2>Try it</h2>
<ul>
 <li><a href="/docs">/docs</a>: the interactive API reference, every route this process serves.</li>
 <li><a href="/api/eval/dashboard">/api/eval/dashboard</a>: the live dashboard ({dash_note}).</li>
 <li><a href="/healthz">/healthz</a>: the same state as this page, as JSON.</li>
</ul>

<footer>Every number on the dashboard comes from the trace stream. Requests served by a stub
provider are marked on the trace and shown with a banner, so simulated latency is never
presented as a real model's.</footer>
</body></html>"""


def create_app(store=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if app.state.store is not None:
            await app.state.store.close()

    app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
    app.state.store = store
    app.state.cache = None
    app.state.embedder = None

    async def get_store(request: Request):
        store = request.app.state.store
        if store is None:
            store = request.app.state.store = build_store(pv.max_price())
        await store.start()  # idempotent
        if not getattr(request.app.state, "breakers_shared", False):
            request.app.state.breakers_shared = await pv.set_breakers(env.read("REDIS_URL") or None)
        if not getattr(request.app.state, "cache_ready", False):
            request.app.state.cache_ready = True
            embedder = semantic_cache.build_embedder()
            if embedder is not None:  # no flag or no key means no cache, not a broken one
                distance, ttl = semantic_cache.settings()
                if isinstance(store, PostgresStore):
                    # The column width follows the embedder, so a change of width
                    # recreates the table instead of silently missing every lookup.
                    cache = semantic_cache.PgCache(store.pool, dim=embedder.dim,
                                                   max_distance=distance, ttl_seconds=ttl)
                    await cache.start()
                else:
                    cache = semantic_cache.MemoryCache(max_distance=distance, ttl_seconds=ttl)
                app.state.cache, app.state.embedder = cache, embedder
        return store

    admin.gate(app)  # /api/eval needs ADMIN_KEY when it is set; everything else is untouched
    app.include_router(agent.router)
    app.include_router(dashboard.build_router(get_store))
    app.include_router(control.build_router())
    app.include_router(prompts.build_router(get_store))

    @app.post("/api/eval/team")
    async def eval_team(request: Request, cfg: Team | None = None):
        if not hooks_on():
            return error(404, "Not found", "not_found")
        cfg = cfg or Team()
        if cfg.policy not in pv.POLICIES:
            return error(400, f"Unknown policy {cfg.policy!r}", "invalid_policy")
        store = await get_store(request)
        key = "tm-" + secrets.token_urlsafe(24)
        await store.put_team(hashlib.sha256(key.encode()).hexdigest(), cfg.model_dump())
        return {"api_key": key}

    @app.get("/api/eval/teams")
    async def eval_teams(request: Request):
        """Every team, for the control page. The id is the key hash, shortened.

        A team's key is stored hashed and is never recoverable, so this lists
        what a control plane can act on: policy, rate limit, budget, spend.
        """
        if not hooks_on():
            return error(404, "Not found", "not_found")
        store = await get_store(request)
        rows = await store.list_teams()
        return {"teams": [{**row, "id": row["id"][:12]} for row in rows]}

    @app.post("/api/eval/teams/{team_id}/budget")
    async def eval_team_budget(team_id: str, request: Request):
        if not hooks_on():
            return error(404, "Not found", "not_found")
        try:
            payload = await request.json()
            budget = float(payload["budget_inr"])
        except (ValueError, KeyError, TypeError):
            return error(400, "budget_inr must be a number", "invalid_request")
        if budget < 0:
            return error(400, "budget_inr cannot be negative", "invalid_request")
        store = await get_store(request)
        rows = await store.list_teams()
        matches = [row for row in rows if row["id"].startswith(team_id)]
        if not matches:
            return error(404, "Unknown team", "not_found")
        if len(matches) > 1:
            return error(409, "That prefix matches more than one team", "ambiguous_team")
        updated = await store.set_team_budget(matches[0]["id"], budget)
        return {"id": team_id, "budget_inr": updated["budget_inr"]}

    @app.get("/api/eval/providers")
    def eval_providers():
        if not hooks_on():
            return error(404, "Not found", "not_found")
        return {"providers": list(pv.PROVIDERS)}

    async def health_state(request: Request) -> dict:
        """One request that says whether the deploy is configured and reachable.

        It reports presence and reachability, never a value: no DSN, no host, no
        key. A configured dependency that cannot be reached makes this a 503, so
        a misconfigured deploy is visible from the health check itself instead of
        needing a hunt through logs.
        """
        dsn = env.read("DATABASE_URL")
        redis_url = env.read("REDIS_URL")
        report: dict = {
            "ok": True,
            "service": "tomato-gateway",
            "postgres": {"configured": bool(dsn)},
            "redis": {"configured": bool(redis_url)},
            "admin_key": {"set": bool(env.read("ADMIN_KEY"))},
            "eval_hooks": hooks_on(),
            "semantic_cache": {"configured": bool(env.flag("SEMANTIC_CACHE")
                                                   and env.read("GEMINI_API_KEY"))},
            "embed_model": os.getenv("EMBED_MODEL") or semantic_cache.DEFAULT_EMBED_MODEL,
        }
        problems = []

        if dsn:
            try:
                store = await get_store(request)
                await asyncio.wait_for(store.pool.fetchval("SELECT 1"), timeout=3)
                report["postgres"]["reachable"] = True
            except Exception as exc:
                report["postgres"].update(reachable=False, error=safe_error(exc))
                problems.append("postgres")

        if redis_url:
            try:
                store = await get_store(request)
                if store.redis is None:
                    raise RuntimeError("redis client did not connect")
                await asyncio.wait_for(store.redis.ping(), timeout=3)
                report["redis"]["reachable"] = True
            except Exception as exc:
                report["redis"].update(reachable=False, error=safe_error(exc))
                problems.append("redis")

        report["providers"] = {
            "usable": pv.usable(),
            # Two model entries on one vendor are one vendor. A count that said
            # otherwise would be a claim the deploy cannot back up.
            "vendors": sorted({pv.vendor(n) for n in pv.usable()}),
            # The one-line answer to "can this deployment serve a chat request?"
            "configured": bool(pv.usable()),
        }
        report["traces"] = ("redis" if report["redis"].get("reachable")
                            else "postgres" if report["postgres"].get("reachable") else "memory")
        report["ok"] = not problems
        if problems:
            report["problems"] = problems
        return report

    @app.get("/healthz")
    async def healthz(request: Request):
        """The machine-readable version. Same state as the landing page."""
        report = await health_state(request)
        return JSONResponse(report, 200 if report["ok"] else 503)

    @app.get("/", response_class=HTMLResponse)
    async def landing(request: Request):
        """A first visit should explain the service, not 404 at it."""
        return HTMLResponse(landing_page(await health_state(request)))

    @app.post("/v1/chat/completions")
    async def chat(request: Request, authorization: str = Header(""), x_tomato_chaos: str = Header("")):
        started = time.perf_counter()
        store = await get_store(request)
        key = key_hash(authorization)
        team = await store.team(key)
        if team is None:
            return error(401, "Invalid API key", "invalid_api_key")
        policy = team["policy"]
        if policy not in pv.POLICIES:
            return error(400, f"Unknown policy {policy!r}", "invalid_policy")

        try:
            body = await request.json()
            messages = body["messages"]
            if not isinstance(messages, list) or not messages:
                raise TypeError
            if not all(isinstance(m, dict) for m in messages):
                raise TypeError
        except (ValueError, KeyError, TypeError, AttributeError):
            return error(400, "Body must be JSON with a messages array", "invalid_request")

        # An opt-in extra field, not a change to the OpenAI surface: name a
        # prompt and the active version of it renders the last user turn.
        prompt_label = ""
        prompt_name = body.pop("prompt", None)
        prompt_version = body.pop("prompt_version", None)
        if prompt_name:
            if not isinstance(prompt_name, str):
                return error(400, "prompt must be a prompt name", "invalid_request")
            registry = await prompts.registry_for(request, store)
            record = await registry.get(key, prompt_name,
                                        prompt_version if isinstance(prompt_version, str) else None)
            if record is None:
                return error(404, f"Unknown prompt {prompt_name!r}", "unknown_prompt")
            last = next((m for m in reversed(messages) if m.get("role") == "user"), None)
            if last is None:
                return error(400, "A prompt needs a user message to fill {input}", "invalid_request")
            try:
                last["content"] = prompts.render(record["template"], last.get("content") or "")
            except ValueError as exc:
                return error(400, str(exc), "invalid_request")
            prompt_label = f"{prompt_name}@{record['version']}"

        if blocked(messages, team["blocked_topics"]):
            return error(400, "Request matches a blocked topic", "blocked_topic")

        body["messages"] = redact(messages)
        if body.get("stream"):
            body["stream_options"] = {"include_usage": True}
        failed = chaos_provider(x_tomato_chaos) if hooks_on() else None

        tokens_estimate, inr_estimate = estimate_cost(body, pv.max_price())
        res, refusal = await store.admit(key, tokens_estimate, inr_estimate)
        if res is None:
            return error(429, MESSAGES.get(refusal or "", "Request rejected"), refusal or "request_rejected")

        trace = {
            "id": secrets.token_hex(8),
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "team": key[:8],
            "route": "/v1/chat/completions",
            "model": str(body.get("model") or ""),
            "prompt": prompt_label,
            "stream": bool(body.get("stream")),
            "provider": "",
            "fallbacks": "",
            "cache": "",
            "synthetic": any(pv.is_synthetic(n) for n in pv.usable()),
            "status": 0,
            "ms": 0,
            "tokens": 0,
            "inr": 0.0,
            "error": "",
        }
        cache = app.state.cache
        embedder = app.state.embedder
        use_cache = cache is not None and embedder is not None and semantic_cache.cacheable(body)
        vector = None
        if use_cache:
            text = semantic_cache.cache_text(body["messages"])
            sig = semantic_cache.signature(text)
            try:
                vector = await embedder.embed(text)
                hit = await cache.lookup(key, semantic_cache.model_key(body, embedder.model), vector,
                                         sig, lambda payload: semantic_cache.schema_ok(body, payload))
            except Exception:
                vector, hit = None, None  # a cache that cannot answer is a miss, never an error
            if hit is not None:
                await store.settle(res)  # nothing was spent, and the reservation goes back
                if isinstance(hit.get("usage"), dict):
                    # The reply was generated once, earlier. This request cost
                    # nothing, and the usage it reports should say so.
                    hit["usage"] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
                trace.update(provider="cache", cache="hit", status=200, tokens=0, inr=0.0,
                             ms=round((time.perf_counter() - started) * 1000, 1))
                spawn(store.trace(trace))
                return JSONResponse(hit, 200, headers={"X-Tomato-Cache": "hit", "X-Tomato-Provider": "cache"})

        handed_off = False
        try:
            if body.get("stream"):
                opened = await open_stream(body, policy, failed)
                if opened is None:
                    trace.update(status=503, error="providers_unavailable")
                    return error(503, "All providers failed", "providers_unavailable")
                attempt, head, lines = opened
                trace.update(provider=attempt.name or "", fallbacks=",".join(attempt.fallbacks), status=200,
                             synthetic=pv.is_synthetic(attempt.name or ""),
                             cache="miss" if use_cache else "")
                meta = {"X-Tomato-Provider": attempt.name or "", "X-Tomato-Fallbacks": ",".join(attempt.fallbacks)}
                if json_schema.wanted(body) is not None:
                    # Validating a stream means holding it back, which is not a
                    # stream. Say so in a header rather than pretend.
                    meta["X-Tomato-Schema"] = "skipped-stream"
                handed_off = True
                return StreamingResponse(relay(attempt, head, lines, res, store, trace, started),
                                         media_type="text/event-stream", headers=meta)

            attempt = await pv.call(body, policy, failed)
            if attempt.response is None or attempt.payload is None:
                trace.update(status=503, error="providers_unavailable")
                return error(503, failed_message(attempt), "providers_unavailable")
            tokens = usage_tokens(attempt.payload)

            spec = json_schema.wanted(body)
            schema_state = ""
            if spec is not None:
                attempt.payload, schema_state, schema_error = json_schema.check(attempt.payload, spec)
                if schema_state == "failed":
                    repair_body = {**body, "messages": list(body["messages"]) + [json_schema.repair_turn(schema_error, spec)]}
                    retry = await pv.call(repair_body, policy, failed)
                    if retry.response is not None and retry.payload is not None:
                        tokens += usage_tokens(retry.payload)
                        retry.payload, schema_state, schema_error = json_schema.check(retry.payload, spec)
                        if schema_state != "failed":
                            attempt = retry
                    if schema_state == "failed":
                        # The provider still billed these tokens.
                        billed = pv.PROVIDERS[attempt.name]["price"] if attempt.name else None
                        await store.settle(res, tokens=tokens, price_per_1k=billed)
                        trace.update(status=502, error="schema_validation_failed", tokens=tokens)
                        return error(502, f"Response did not match the requested schema: {schema_error}",
                                     "schema_validation_failed")

            price = pv.PROVIDERS[attempt.name]["price"] if attempt.name else None
            await store.settle(res, tokens=tokens, price_per_1k=price)
            trace.update(provider=attempt.name or "", fallbacks=",".join(attempt.fallbacks),
                         status=attempt.response.status_code, tokens=tokens,
                         synthetic=pv.is_synthetic(attempt.name or ""),
                         cache="miss" if use_cache else "",
                         inr=round(charge_for(tokens, attempt.name, store.price_per_1k), 6))
            meta = {"X-Tomato-Provider": attempt.name or "", "X-Tomato-Fallbacks": ",".join(attempt.fallbacks)}
            if spec is not None:
                meta["X-Tomato-Schema"] = schema_state
            if use_cache:
                meta["X-Tomato-Cache"] = "miss"
                if vector is not None and semantic_cache.cacheable(body, attempt.payload):
                    try:
                        await cache.store(key, semantic_cache.model_key(body, embedder.model), vector,
                                          attempt.payload, sig)
                    except Exception:
                        pass  # a cache that cannot store must not fail the request
            return JSONResponse(attempt.payload, attempt.response.status_code, headers=meta)
        finally:
            if not handed_off:
                await store.settle(res)  # no-op when the line above already settled
                trace["ms"] = round((time.perf_counter() - started) * 1000, 1)
                spawn(store.trace(trace))

    return app


app = create_app()
