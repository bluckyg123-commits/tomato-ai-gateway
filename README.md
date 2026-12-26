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
# edit .env: at minimum set GROQ_API_KEY and GEMINI_API_KEY. The model ids and
# base URLs already have working defaults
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
| `GROQ_MODEL`, `GEMINI_MODEL` | the model id to send to each provider. Defaults to `openai/gpt-oss-120b` and `gemini-3.5-flash-lite`, both callable on a free key |
| `GROQ_BASE_URL`, `GEMINI_BASE_URL` | provider base URLs, already set in `.env.example` |
| `GROQ_PRICE`, `GEMINI_PRICE` | INR per 1K tokens, used for budgets and routing |
| `GROQ_LATENCY`, `GEMINI_LATENCY`, `GROQ_QUALITY`, `GEMINI_QUALITY` | ranking numbers for the `fastest` and `best_quality` policies |
| `EVAL_HOOKS` | `true` enables the whole `/api/eval` surface |
| `ADMIN_KEY` | when set, every `/api/eval` route needs it: header `X-Admin-Key`, or `?admin_key=` for a browser page. Unset leaves the surface open, which is fine locally and wrong on a public URL |
| `DATABASE_URL` | Postgres DSN. Empty means in-memory state, one worker only |
| `REDIS_URL` | Redis URL. Empty means per-worker rate limit and breakers, and no trace stream |
| `GATEWAY_URL`, `AGENT_API_KEY` | how the refund agent reaches the gateway |
| `SEMANTIC_CACHE` | `true` turns the cache on. Off by default: it costs one embedding call per request |
| `EMBED_MODEL` | embedding model id, default `gemini-embedding-2`. It is part of the cache key |
| `EMBED_DIM` | embedding width, default `768`, which is also the pgvector column width. It is sent as `outputDimensionality`, so the model is never asked for a default width |
| `CACHE_MAX_DISTANCE` | cosine distance a hit may have, default `0.08` (about 0.92 similarity) |
| `CACHE_TTL_SECONDS` | how long an entry may be served, default `3600` |

## Adding a provider

The provider table is configuration, not code. Set three variables and a
provider exists everywhere: routing, the fallback order, the breaker table, the
dashboard's per-provider rows, and `/api/eval/providers`.

```sh
OPENROUTER_BASE_URL=https://openrouter.ai/api/v1
OPENROUTER_API_KEY=...
OPENROUTER_MODEL=openrouter/free
# optional weights, default 1.0 each
OPENROUTER_PRICE=0.05   # INR per 1K tokens
OPENROUTER_LATENCY=2
OPENROUTER_QUALITY=3
```

Any OpenAI-compatible endpoint works, because the adapter speaks one dialect.

A name that starts with a built-in, such as `gemini_strong`, is treated as a
second model entry on that same vendor: it inherits the vendor's API key, so one
key covers several models, and anything that counts vendors counts one. That is
model-level failover inside one provider, not a second provider company, and the
README and `/healthz` say so in those words. A real Gemini key returned HTTP 503
"experiencing high demand" for `gemini-3.8-flash` during this build, which is
exactly why the second entry exists: a busy model should fall through to another
one instead of failing the request.
A base URL without a model does not create a provider, so a half-finished
configuration cannot quietly enter the rotation. `groq` and `gemini` are always
present, and their existing variables are unchanged.

## With Postgres, and optionally Redis

Both are optional, and both change what the gateway can promise:

- `DATABASE_URL` moves teams, the budget ledger, prompts and traces into
  Postgres, which is what makes the budget hold across more than one worker and
  what lets the dashboard survive a restart. The schema is created on startup,
  including the `traces` table and the pgvector extension.
- `REDIS_URL` shares the rate limit and the circuit breakers between processes,
  and moves traces to a `tomato:traces` stream instead of the Postgres table.
  Without it, both fall back to per-process state, which is correct for a single
  instance and wrong for two. The dashboard reads traces from either place.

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
# expect: 85 passed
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

- 94 pass with no Postgres and no Redis.
- 12 more run when `TEST_PG_DSN` and `TEST_REDIS_URL` are set, and are skipped
  otherwise (106 pass in total). The Postgres-only trace path is covered by two
  of them, and it is the path the free deploy uses. They use a real Postgres and a real Redis, and the Postgres ones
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
- The key includes the team hash, the embedding model name, the requested model,
  the temperature, and every output-shaping field: `response_format`,
  `max_tokens`, `stop`, `top_p`, `n`, `seed`, the penalties and the logprobs
  switches. Two requests that could produce different text never share a hit.
- A hit is validated before it is served. If the caller asked for JSON, a cached
  reply that no longer parses, or no longer carries the required keys, is a miss.
- Numbers and ID-like tokens must match exactly. "Where is order 8841" and
  "where is order 8842" sit almost on top of each other in embedding space and
  are different questions; every digit run and every uppercase identifier is
  compared, and any difference is a miss. This is the rule that keeps a semantic
  cache from answering the wrong customer's question confidently.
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
All behind `/api/eval` and `EVAL_HOOKS`, with the team's bearer key. Prompts
belong to the team that registered them: listing shows only that team's prompts,
and reading, running an eval against, or promoting another team's prompt is a
404, not a peek. Two teams can use the same prompt name without colliding, and
one team's eval run is never evidence for another team's promotion.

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
- Every cell of a run carries its latency in milliseconds and its cost in INR,
  and the run and each version total them, so a cheaper version that scores the
  same is visible instead of being a guess.
- A chat request may name a prompt: `{"prompt": "geo", "messages": [...]}` renders
  the active version's template over the last user message, and
  `"prompt_version": "v2"` picks one. Promoting a version therefore changes what
  the next chat call gets. It is an extra field the caller opts into; without it
  the request is exactly OpenAI's. The field is removed before the provider call,
  and the trace records `name@version`.

### Admin protection
Set `ADMIN_KEY` and every `/api/eval` route answers 401 without it. Two ways to
send it, because a browser cannot put a header on a navigation:

```sh
curl -s https://tomato-gateway.onrender.com/api/eval/providers -H "X-Admin-Key: $ADMIN_KEY"
# or open the page with the key in the query string
# https://tomato-gateway.onrender.com/api/eval/dashboard?admin_key=$ADMIN_KEY
```

`/v1/chat/completions` is never gated: callers use their own team key. The
comparison is constant-time and exact, so a key with a stray space is a
different key.

Demo value, published on purpose and not a secret: `demo-admin-key-4f9c2b7e1a`.
Use it to try the surface on a local run. On a public URL, set your own with
`python -c "import secrets; print(secrets.token_urlsafe(32))"` and keep it in the
platform's secret store, never in this file.

## Load testing
`tools/fake_provider.py` is a stand-in provider, not a real one: it simulates
latency and token counts. `tools/loadtest.py` fires a burst at a running
gateway. Measured numbers and the caveats that go with them are in
`WALKTHROUGH.md` section 7.

## Health

`GET /healthz` reports what the process has and whether it can reach it, never a
value: no DSN, no host, no key. `ok` is true when every configured dependency
answered, and a configured dependency that cannot be reached turns the response
into a 503 with the reason, so a misconfigured deploy explains itself in one
request.

```json
{"ok": true, "service": "tomato-gateway",
 "postgres": {"configured": true, "reachable": true},
 "redis": {"configured": false},
 "admin_key": {"set": true}, "eval_hooks": true,
 "semantic_cache": {"configured": true}, "embed_model": "gemini-embedding-2",
 "traces": "postgres"}
```

## Deploying

`DEPLOY.md` is the runbook for a free stack: a Render web service (Docker,
512MB, free plan), Neon for Postgres and Upstash for Redis, plus a free uptime
pinger so the free instance does not sleep in front of a judge. `render.yaml` is
the blueprint Render reads. It has not been deployed: that needs accounts, and
the runbook says so. Cost is zero, which is why Fly is gone: it needs a card.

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
