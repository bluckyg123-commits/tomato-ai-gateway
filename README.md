# Tomato AI Gateway

An OpenAI-compatible gateway in front of two LLM providers, with per-team
routing, budgets, guards and traces, plus a small refund agent that uses it.

- `POST /v1/chat/completions`: OpenAI-compatible, streams, tool calls, bearer auth
- Routing policies per team: `cheapest`, `fastest`, `best_quality`, with retry,
  fallback and a circuit breaker per provider
- Per-team limits: requests per minute, INR budget, token budget. Money is
  reserved before a call and settled after it, so concurrent requests cannot
  overspend the same budget
- Guards: PII redaction, blocked topics, JSON-schema validation and one repair
  turn for structured output
- Traces: one record per request to a Redis Stream
- Refund agent at `POST /api/agent/refund`: a tool-calling agent that reaches
  the model only through this gateway

Status of each module is at the bottom of this file. Read it before believing
any single feature works: some of it is only tested against a stub provider.

## Quick start, from a fresh clone

Needs Python 3.10 or newer. Docker, Postgres and Redis are optional; without
them the gateway keeps state in memory.

```sh
git clone <this repo> tomato-ai-gateway
cd tomato-ai-gateway

python3 -m venv .v
. .v/bin/activate
pip install -r requirements.txt

cp .env.example .env
# edit .env: at minimum set GROQ_API_KEY, GROQ_MODEL, GEMINI_API_KEY, GEMINI_MODEL
# the app reads .env itself on startup; exported variables override it

python -m pytest -q
# expect: 59 passed, 8 skipped
# the 7 skips are the Postgres and Redis tests, which need a real server
```

Run it:

```sh
python -m uvicorn app.main:app --port 8000
```

In another terminal:

```sh
curl -s localhost:8000/healthz
# {"ok":true}

curl -s localhost:8000/api/eval/providers
# {"providers":["groq","gemini"]}

# a team key is how you call the gateway; budget is in INR
curl -s -X POST localhost:8000/api/eval/team \
  -H 'content-type: application/json' \
  -d '{"rpm": 60, "budget_inr": 100}'
# {"api_key":"tm-..."}

curl -s localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer tm-..." \
  -H 'content-type: application/json' \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Say hi in five words."}]}'
```

If both keys are empty the last call returns `503 providers_unavailable`, which
is the honest answer: no provider is configured. Everything before it works
without keys.

The refund agent is a second process only in the sense that it calls the gateway
over HTTP; it is mounted in the same app:

```sh
# the agent uses a team key like any other client, and its own URL.
# put both in .env (or export them before starting the app):
#   GATEWAY_URL=http://localhost:8000
#   AGENT_API_KEY=tm-...

curl -s -X POST localhost:8000/api/agent/refund \
  -H 'content-type: application/json' \
  -d '{"message": "Can I get a refund for order TM1001?"}'
# {"reply": "...", "tools_used": ["check_refund_eligibility"]}
```

With no provider keys set, that call returns `502 {"detail": "Gateway request
failed"}`, because the gateway has nothing to call and the agent will not invent
an answer. Set the keys and it answers for real.

The orders table is a sqlite database created in memory at import, with three
sample orders (TM1001 eligible, TM1002 older than 7 days, TM1003 already
refunded). The agent endpoint has no auth of its own: give the team key it uses
a small budget.

## Configuration

Every setting is an environment variable; `.env.example` lists them all. Nothing
is read from a file other than `.env` through your shell or `docker --env-file`.

| variable | what it does |
| --- | --- |
| `GROQ_API_KEY`, `GEMINI_API_KEY` | provider credentials. Empty means that provider is skipped |
| `GROQ_MODEL`, `GEMINI_MODEL` | the model id to send to each provider |
| `GROQ_BASE_URL`, `GEMINI_BASE_URL` | provider base URLs, already set in `.env.example` |
| `GROQ_PRICE`, `GEMINI_PRICE` | INR per 1K tokens, used for budgets and routing |
| `GROQ_LATENCY`, `GEMINI_LATENCY`, `GROQ_QUALITY`, `GEMINI_QUALITY` | ranking numbers for the `fastest` and `best_quality` policies |
| `EVAL_HOOKS` | `true` enables `/api/eval/team` and `/api/eval/providers` |
| `DATABASE_URL` | Postgres DSN. Empty means in-memory state, one worker only |
| `REDIS_URL` | Redis URL. Empty means per-worker rate limit and breakers, and no trace stream |
| `GATEWAY_URL`, `AGENT_API_KEY` | how the refund agent reaches the gateway |
| `SEMANTIC_CACHE` | `true` turns the cache on. Off by default: it costs one embedding call per request |
| `EMBED_MODEL` | embedding model id, default `text-embedding-004`. It is part of the cache key |
| `CACHE_MAX_DISTANCE` | cosine distance a hit may have, default `0.08` (about 0.92 similarity) |
| `CACHE_TTL_SECONDS` | how long an entry may be served, default `3600` |

## With Postgres and Redis

Both are optional, and both change what the gateway can promise:

- `DATABASE_URL` moves teams and the budget ledger into Postgres, which is what
  makes the budget hold across more than one worker. The schema is created on
  startup. pgvector is only needed once the cache lands.
- `REDIS_URL` shares the rate limit and the circuit breakers, and turns on the
  `tomato:traces` stream.

Any Postgres 14+ and Redis 6+ will do. To run them locally with Docker:

```sh
docker run -d --name tomato-pg -p 5432:5432 -e POSTGRES_PASSWORD=tomato postgres:16
docker run -d --name tomato-redis -p 6379:6379 redis:7

export DATABASE_URL=postgresql://postgres:tomato@localhost:5432/postgres
export REDIS_URL=redis://localhost:6379/0
```

Then run the tests that were skipped before:

```sh
python -m pytest -q
# expect: 67 passed
```

## Docker

```sh
docker build -t tomato .
docker run --env-file .env -p 8000:8000 tomato
```

## Tests

`python -m pytest -q` runs everything. No test contacts a real provider: they
use an httpx transport that answers the way a provider would, including broken
ones.

- 59 pass with no Postgres and no Redis.
- 7 more run when `TEST_PG_DSN` and `TEST_REDIS_URL` are set, and are skipped
  otherwise. They use a real Postgres and a real Redis, and the Postgres ones
  drop and recreate their own tables.

```sh
TEST_PG_DSN=postgresql://postgres:tomato@localhost:5432/postgres \
TEST_REDIS_URL=redis://localhost:6379/0 \
python -m pytest -q
```

## Semantic cache
Off unless `SEMANTIC_CACHE=true` and `GEMINI_API_KEY` are set, because it costs
one embedding call per request. When on:

- The lookup happens after admission, so a hit still counts against the rate
  limit, costs no tokens, and returns `usage` of zero because this request
  really did cost nothing.
- The key includes the team hash, the embedding model name, the requested model
  and the temperature. A model change cannot serve a stale hit.
- Streams, tool calls and anything above temperature 0.3 are never cached.
- Every entry expires after `CACHE_TTL_SECONDS` (default an hour), so an answer
  that was right last week is not served today. Expired rows are skipped by the
  query and swept from the table.
- A cache that cannot answer is a miss, never an error.
- The response says `X-Tomato-Cache: hit` or `miss`.

Storage is pgvector with cosine distance, an exact scan for now: an ivfflat
index needs data to tune its lists against.

## Dashboard
`GET /api/eval/dashboard` is a page that refreshes every 5 seconds and shows:

- the window totals: requests, error rate, p50, p95, spend in INR
- per team: requests, error rate, p50, p95, spend, tokens
- per provider: requests, error rate, p50, p95, tokens
- the last 50 requests one row each: time, route, provider, model, tokens, INR,
  latency, cache hit or miss, which provider was the fallback, and the error
- a banner across the top when any request in the window came from a stub
  provider, saying how many, because a simulated latency must never be shown as
  a real provider's

A request is marked synthetic when its provider's base URL is a local address,
or when `SYNTHETIC_TRACES=true` is set. The mark travels on the trace itself, so
the page cannot be wrong about it.

## Prompt registry and evals
All behind `/api/eval` and `EVAL_HOOKS`, with the team's bearer key:

- `POST /api/eval/prompts` registers a version. Versions are immutable; editing a
  prompt means a new version, which is what makes an old result mean anything.
- `GET /api/eval/prompts` lists names, versions and which version is active.
- `GET /api/eval/prompts/{name}` returns the active version, or `?version=`.
- `POST /api/eval/prompts/{name}/evals` runs a grid: versions x models x cases,
  one provider call per cell, capped at 50 calls per run. Checks are
  deterministic: `contains`, `equals`, `regex`, `json_has_keys`. No model judges
  another model here.
- `POST /api/eval/prompts/{name}/promote` promotes a version only if the most
  recent run shows it scoring at least as well as the active one. `force` skips
  that and is recorded as forced.

## Load testing
`tools/fake_provider.py` is a stand-in provider, not a real one: it simulates
latency and token counts. `tools/loadtest.py` fires a burst at a running
gateway. Measured numbers and the caveats that go with them are in
`WALKTHROUGH.md` section 7.

## Deploying

`DEPLOY.md` has the runbook for one always-on Fly.io machine, and `fly.toml` is
already sized for it (shared-cpu-1x, 512MB, health check on `/healthz`). It has
not been deployed: that needs an account, and the runbook says so.

## Status

- Complete against a stub provider: M1 (unified API, SSE, tool passthrough, team keys), M2 (policies, retry, fallback, breaker, chaos header), M3 (RPM, INR and token budgets, atomic across workers), M5 (redaction, blocked topics, schema repair), M8 (refund agent with tool calls)
- Complete against a stub provider: M7 (traces in a Redis Stream, and a dashboard at /api/eval/dashboard with p50, p95, error rate, spend, per-provider figures, a recent-requests table and a visible simulated-data warning)
- Complete against a stub embedder: M4 (semantic cache, per team, with a configurable threshold and TTL; the Gemini embedder has never run against a real key)
- Complete against a stub provider: M6 (prompt registry with immutable versions, an eval grid across versions and models with deterministic checks, and promotion that requires evidence)
- Never run against a real Groq or Gemini key. Every provider answer in the
  tests comes from a stub, so "complete" above means "complete against the
  contract", not "verified in production".

`ARCHITECTURE.md` covers the shape, where state lives, failure handling and the
decisions worth defending. `WALKTHROUGH.md` covers the questions a reviewer will
ask, in the order they will ask them.

## AI usage

Initial gateway code and tests generated with Claude.
2026-12-26: crash fixes, atomic budget reservation, token budget and stream
failure handling written with Claude; tests written and run the same
day against a stub provider.
2026-12-26: Postgres team and reservation ledger, Redis rate limit and trace
stream added with Claude, tested against a real Postgres 14 and Redis
6.2 in the sandbox.
2026-12-26: JSON-schema enforcement and repair, and Redis-shared circuit
breakers, added with Claude.
2026-12-26: the load harness (fake provider, load test) and the measured
figures in WALKTHROUGH.md were written and run with Claude.
2026-12-26: tool-based refund agent and two regression fixes written with Claude.
2026-12-26: dashboard (summary endpoint and page) written with Claude; verified
by rendering it in a headless browser against real Postgres and Redis traces.
2026-12-26: dashboard per-provider figures, recent-requests table and the
simulated-data banner written with Claude, verified by rendering the page in a
headless browser against real Postgres and Redis traces.
2026-12-26: semantic cache with a configurable threshold and TTL written with
Claude, tested against real pgvector, with the embedding call served by the fake
provider so the cache path could be exercised without a real key.
