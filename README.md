# Tomato AI Gateway

An OpenAI-compatible gateway that sits in front of several LLM providers and
makes them behave like one dependable service: it routes each request by policy,
holds a team to its budget, falls back when a provider misbehaves, refuses to
serve a cached answer to a different question, and records every request so the
cost and latency can be defended.

**Live now:** <https://tomato-gateway.onrender.com/> · API reference:
<https://tomato-gateway.onrender.com/docs> · health:
<https://tomato-gateway.onrender.com/healthz>

![The landing page at / on the live deployment: healthy, three providers configured across two vendors, the semantic cache on, and Postgres not configured so state is in memory](docs/landing.png)

It is about 2,600 lines of Python, and every claim below is backed by a test or a
measurement that is named next to it.

## The problem it solves

Calling one LLM API from one service is easy. Calling several, from several
teams, with money involved, is where things go wrong quietly: a provider returns
503 and the feature breaks, two concurrent requests both spend the last of a
budget, a cache answers "order 8841" with the answer for "order 8842", a model
returns prose where JSON was promised, and nobody can say afterwards which
provider served what or what it cost. Each of those is a real failure mode in
this repo, with a test that pins it shut.

## One request, with real numbers

A team with policy `cheapest` and a ₹100 budget sends:

```sh
curl -s https://tomato-gateway.onrender.com/v1/chat/completions \
  -H "Authorization: Bearer tm-..." -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Say hi in five words."}]}'
```

1. The team key is looked up in Postgres; the request is admitted against the
   rate limit and the budget, and the worst-case cost is **reserved** before any
   provider is called, so a concurrent request cannot spend the same rupee twice.
2. `cheapest` picks the provider by configured price per 1K tokens. If that
   provider returns 500, 503 or a body that is not JSON, the next one is tried,
   and the response header says who served it: `X-Tomato-Provider: gemini`,
   `X-Tomato-Fallbacks: groq`.
3. A real call to Gemini 3.5 Flash Lite on this build took **0.6 s** and reported
   **7 tokens** (6 prompt, 1 completion). Gemini 3.8 Flash returned
   `503 high demand` at the same moment, which is why the fallback exists and why
   a second model entry is configured.
4. The reservation is settled against the tokens the provider actually reported,
   not the estimate, and one trace record is written. Ask the identical question
   again at temperature 0 and the answer comes from the cache: `X-Tomato-Cache:
   hit`, `usage` of zero, **₹0.00** charged, because that request really did cost
   nothing.
5. `GET /api/eval/traces/summary` and the dashboard page read those traces: p50,
   p95, error rate, spend in INR, per team and per provider.

The gateway's own cost, measured against a stub provider with 80 ms of simulated
latency: **3.4 ms** added in memory, **6.3 ms** with Postgres and Redis attached.
Three of those milliseconds are the Postgres round trips (team lookup, admission,
settle) and one is the Redis rate limit.

## How to run it

Needs Python 3.10+. Postgres and Redis are optional: without them, state is
in-process.

```sh
python3 -m venv .v && . .v/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then set GROQ_API_KEY and GEMINI_API_KEY
python -m pytest -q             # 131 passed, 12 skipped
python -m uvicorn app.main:app --port 8000
```

```sh
curl -s localhost:8000/healthz                     # what is configured, and reachable
curl -s -X POST localhost:8000/api/eval/team \
  -H 'content-type: application/json' -d '{"rpm":60,"budget_inr":100}'
# {"api_key":"tm-..."}   then call /v1/chat/completions with it
```

[DEMO.md](DEMO.md) is a scripted walkthrough of the live URL, one request per
claim. [SUBMISSION.md](SUBMISSION.md) is the short write-up.
[DEPLOY.md](DEPLOY.md) is the free deploy runbook.

## What is proven, and what is not

Proven, with the evidence named:

- **143 tests pass** with a real Postgres 16 and a real Redis; 131 pass and 12 skip
  with neither. Every provider call in the suite goes through a stub, so the
  tests prove the gateway's behaviour, not a model's.
- **A real Gemini call works**: HTTP 200, model `gemini-3.5-flash-lite`, 0.6 s,
  7 tokens reported by the provider. **A real embedding call works**:
  `gemini-embedding-2` with `outputDimensionality: 768` returned a 768-wide
  vector, which is the pgvector column width.
- **A real Neon Postgres works** with this code: pooled DSN, pgvector 0.8.7, the
  full schema, and a team, a trace, a prompt, an eval run and a cache entry all
  written and read back, then deleted.
- **The container builds and serves**: the deployed instance answers
  `GET /healthz` with 200 on Render's free plan.
- **Load numbers exist** and their limits are stated in [WALKTHROUGH.md](WALKTHROUGH.md) §9: the
  gateway adds 3.4-6.3 ms per request; at 500 concurrent the upstream stub
  saturates before the gateway does, so the ceiling is not claimed.

### The live deployment, measured

The deployed instance at <https://tomato-gateway.onrender.com/> is configured and
serving with two vendors. These are measurements taken through the public URL,
not against a stub:

- **A real Groq call**: `POST /v1/chat/completions` on the `cheapest` policy,
  model `auto` → HTTP 200 in **1.21 s**, `X-Tomato-Provider: groq`, model
  `openai/gpt-oss-120b`, and the provider's own usage: **280 tokens**
  (82 prompt, 198 completion, 181 of those reasoning tokens).
- **Cross-vendor fallback, both directions**: with `X-Tomato-Chaos:
  fail-provider=groq` on a question the cache had never seen → HTTP 200 in
  0.93 s, `X-Tomato-Provider: gemini`, `X-Tomato-Fallbacks: groq`, model
  `gemini-3.5-flash-lite`, 20 tokens. With `fail-provider=gemini` → served by
  **groq**, 134 tokens.
- **The semantic cache against a real embedder and a real model**: the same
  question twice at temperature 0 → first `X-Tomato-Cache: miss`, 142 tokens;
  second `X-Tomato-Cache: hit`, provider `cache`, usage
  `{prompt_tokens: 0, completion_tokens: 0, total_tokens: 0}`, **₹0.00**, same
  answer text, 0.58 s.
- **Budget refusal**: a team with a 0.0001 INR budget → **429 `budget_exceeded`**
  in 0.20 s.
- **Every read route is public and every write is gated**: `/`, `/healthz`,
  `/docs`, `/api/eval/dashboard`, `/api/eval/control`, `/api/eval/traces/summary`
  and `/api/eval/providers` answer anonymously; `POST /api/eval/team` without a
  key answers 401.

Not proven, and said plainly:

- **The deployed instance has no `DATABASE_URL`**, so its traces are held in
  memory: history resets when the free host sleeps, and the dashboard is empty
  again after a restart. Postgres is proven against Neon on this code, not on
  this deployment.
- **No load run against real vendors.** The 3.4-6.3 ms gateway overhead and the
  500-concurrent ceiling are measured against a stub, as
  [WALKTHROUGH.md](WALKTHROUGH.md) says.
- **The OpenRouter, Together and DeepSeek slots have no keys** and have never
  been called. They are configuration slots, and the dashboard shows them as not
  configured.
- **The eval grid has only been run against stub providers.** The background
  runner, the scoring and the promotion rule are proven; a real eval run against
  real vendors has not been done.

The detail sections below cover each module, its configuration, and the failure
modes it refuses to hide.

## Configuration

Every setting is an environment variable; `.env.example` lists them all. Nothing
is read from a file other than `.env` through your shell or `docker --env-file`.

| variable | what it does |
| --- | --- |
| `GROQ_API_KEY`, `GEMINI_API_KEY` | provider credentials. Empty means that provider is skipped |
| `GROQ_MODEL`, `GEMINI_MODEL` | the model id to send to each provider. Defaults to `openai/gpt-oss-120b` and `gemini-3.5-flash-lite`, both callable on a free key |
| `GROQ_BASE_URL`, `GEMINI_BASE_URL` | provider base URLs, already set in `.env.example` |
| `OPENROUTER_*`, `TOGETHER_*`, `DEEPSEEK_*` | three more OpenAI-compatible slots in `.env.example`, with real base URLs and no keys. A slot with a base URL, a model id and a key joins routing and the dashboard with no code change; with no key it is listed as not configured and never routed to |
| `GROQ_PRICE`, `GEMINI_PRICE` | INR per 1K tokens, used for budgets and routing |
| `GROQ_LATENCY`, `GEMINI_LATENCY`, `GROQ_QUALITY`, `GEMINI_QUALITY` | ranking numbers for the `fastest` and `best_quality` policies |
| `EVAL_HOOKS` | `true` enables the whole `/api/eval` surface |
| `ADMIN_KEY` | when set, writing to `/api/eval` needs it: header `X-Admin-Key`, or `?admin_key=` for a browser page. Reading does not: the dashboard, the trace summary and the provider list are open to anyone. Unset leaves the whole surface open, which is fine locally and wrong on a public URL |
| `DATABASE_URL` | Postgres DSN. Empty means in-memory state, one worker only |
| `REDIS_URL` | Redis URL. Empty means per-worker rate limit and breakers, and no trace stream |
| `GATEWAY_URL`, `AGENT_API_KEY` | how the refund agent reaches the gateway |
| `SEMANTIC_CACHE` | `true` turns the cache on. Off by default: it costs one embedding call per request |
| `EMBED_MODEL` | embedding model id, default `gemini-embedding-2`. It is part of the cache key |
| `EMBED_DIM` | embedding width, default `768`, which is also the pgvector column width. It is sent as `outputDimensionality`, so the model is never asked for a default width |

Every value is read through `app/env.py`, which trims whitespace, drops one pair
of surrounding quotes and treats what is left as empty when it is blank. That is
not politeness: a key pasted into a hosting dashboard with a trailing newline is
non-empty, so the provider would count as configured, and then `httpx` refuses to
put a header value containing a newline on the wire, so every request dies inside
the process and the caller gets a 503 that blames the provider. A provider is
counted as usable only when it has a base URL, a model and a key; a local stub is
exempt, which is what the tests and a no-keys demo run against.

With no provider key set the service still starts and `/healthz` still answers
200, but its provider list is empty (`"usable": []`), the landing page says
**degraded** rather than healthy, and a chat request answers 503 naming the two
variables to set. That state is deliberate and recoverable, not a crash: it is
what a fresh deployment looks like before anyone has pasted a key.

When every provider fails, the 503 says which ones and with what status:
`All providers failed: gemini 400, groq 401`. Names and statuses only, never a
key, a header or a body, so the message is safe on a public endpoint and still
tells an operator which single field to look at.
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
# expect: 143 passed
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

- 131 pass with no Postgres and no Redis.
- 12 more run when `TEST_PG_DSN` and `TEST_REDIS_URL` are set, and are skipped
  otherwise (143 pass in total). The Postgres-only trace path is covered by two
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

## Control plane
`GET /api/eval/control` is the other half of the dashboard: a page that does what
observability cannot. It creates a team and shows its key exactly once (the key
is stored hashed, so no page can show it again), lists teams with policy, rate
limit, budget and spend and lets the budget be changed, lists and registers
prompt versions, and starts an eval and shows its status as it moves from
queued to running to done or failed.

It is a page, not a second security model. The page itself is inert HTML with no
data in it, so opening it grants nothing; every action is the same request a curl
would make, carrying the admin key the operator types in, and a missing or wrong
key is the server's 401 shown as it comes back. Two read-only endpoints back it,
`GET /api/eval/teams` and `POST /api/eval/teams/{id}/budget`, both behind the
admin gate like every other write.

## Dashboard
`GET /api/eval/dashboard` is one HTML page, no framework and no build step, that
refreshes every 5 seconds and shows:

- a status pill that reads **serving** with the providers that are configured, or
  **degraded** when none is, and a live indicator that says when the last refresh
  succeeded
- a **today** block: requests and spend since midnight in Asia/Kolkata, and a
  projection to midnight at the rate so far. The projection appears only with at
  least 10 requests and half an hour of the day behind it, it is labelled as a
  projection every time it is shown, and it says what it is made of ("the rate
  over 16.7 h of today, 10 requests"). Below that it says "not enough data yet"
  and why, because two requests extrapolated to a day is a confident-looking
  number with nothing behind it
- the window totals: requests, error rate, p50, p95, spend in INR, cache hit rate
  and fallback count
- requests and spend over time, 24 buckets drawn as plain SVG
- per provider: vendor, model, whether it is configured, and its share of traffic
- per team: requests, errors, p50, p95, tokens, spend
- the last 50 requests one row each: time, team, provider, status, tokens, cost,
  latency, cache hit or miss, and which provider was the fallback
- a banner across the top when any request in the window came from a stub
  provider, saying how many, because a simulated latency must never be shown as
  a real provider's
- dark by default with a light theme, both remembered, `?theme=light|dark` for a
  link, breakpoints at 900px and 480px, and `prefers-reduced-motion` respected
- with no traces at all, an empty state that says so and prints the two curl
  commands that make the first request, using the deployment's own origin

A cache hit is recorded with the provider `cache`, which is not a provider: those
rows are kept out of the provider table, and the shares stay a share of all
traffic, so the bars fall short of 100% when part of the window came from cache.

The page refreshes itself every 10 seconds, which is gentle because the free
instance sleeps. It asks for nothing at all while the tab is hidden, it catches
up the moment the tab is visible again, and it stops after four failed refreshes
instead of hammering a service that is down; the footer says how long ago the
last good refresh was. A number that changes gets a brief colour flash, and
`prefers-reduced-motion` turns that off.

![The live dashboard with ten real requests in the window: groq served eight, gemini one, gemini_strong one, p50 774 ms and p95 5.4 s; the today block projects about 14 requests to midnight from 10 requests over 17.5 hours](docs/dashboard.png)

A request is marked synthetic when its provider's base URL is a local address,
or when `SYNTHETIC_TRACES=true` is set. The mark travels on the trace itself, so
the page cannot be wrong about it.

A request is marked synthetic when its provider's base URL is a local address,
or when `SYNTHETIC_TRACES=true` is set. The mark travels on the trace itself, so
the page cannot be wrong about it.

### Running an eval in the background

`POST /api/eval/run` queues a run and returns at once with a run id and a status,
and `GET /api/eval/run/{id}` answers `queued`, `running`, `done` or `failed`. The
work happens off the request path, so a run of forty cells does not hold the
connection open and does not slow anything else down: the request that starts it
returns in milliseconds while the cells are still going. The record is saved
through the same registry as a synchronous run, so a Postgres deployment keeps it
across a restart; a record that says `running` with no task behind it (the process
died) is reported as `failed` with `interrupted` in the reason rather than left
looking busy forever. A run that throws is recorded as `failed` with the error,
never silently dropped. The synchronous route `POST /api/eval/prompts/{name}/evals`
is unchanged and still returns the finished record.

## Prompt registry and evals
All behind `/api/eval` and `EVAL_HOOKS`. Two keys apply: `ADMIN_KEY`, when set,
must be in `X-Admin-Key` on every call, and the team's bearer key says whose
prompts these are. Prompts belong to the team that registered them: listing shows only that team's prompts,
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
# reading needs no key: the dashboard, the trace summary and the provider list
curl -s https://tomato-gateway.onrender.com/api/eval/providers
# writing does
curl -s -X POST https://tomato-gateway.onrender.com/api/eval/team \
  -H "X-Admin-Key: $ADMIN_KEY" -H 'content-type: application/json' \
  -d '{"rpm":60,"budget_inr":100}'
# a browser page cannot send a header, so a page may pass it in the query string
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
[WALKTHROUGH.md](WALKTHROUGH.md) section 7.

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

[DEPLOY.md](DEPLOY.md) is the runbook for a free stack: a Render web service (Docker,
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

[ARCHITECTURE.md](ARCHITECTURE.md) covers the shape, where state lives, failure handling and the
decisions worth defending. [WALKTHROUGH.md](WALKTHROUGH.md) covers the questions a reviewer will
ask, in the order they will ask them.
