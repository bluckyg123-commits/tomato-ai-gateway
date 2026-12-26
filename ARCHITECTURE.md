# Architecture

One process, an OpenAI-compatible front door, and two providers behind it. This
document says how the pieces fit, where the state lives, what happens when
something fails, and which decisions are trade-offs rather than facts.

## Shape

```
                    ┌─────────────────────────────────────────────┐
  client ──────────▶│  FastAPI app (one uvicorn worker)           │
  (Bearer team key) │                                             │
                    │  /v1/chat/completions   the hot path        │
                    │  /api/agent/refund      tool-calling agent  │
                    │  /api/eval/*            team, providers,    │
                    │                         traces, dashboard,  │
                    │                         prompts, evals      │
                    │  /healthz                                   │
                    └───────┬──────────────┬──────────────┬───────┘
                            │              │              │
                 ┌──────────▼───┐  ┌───────▼──────┐  ┌────▼─────────┐
                 │ Groq / Gemini│  │ Postgres     │  │ Redis        │
                 │ (HTTP)       │  │ teams, money,│  │ rate limit,  │
                 │              │  │ reservations,│  │ breakers,    │
                 │              │  │ prompts,     │  │ traces,      │
                 │              │  │ refunds,     │  │ cache (via   │
                 │              │  │ cache vectors│  │ pgvector on  │
                 │              │  │              │  │ Postgres)    │
                 └──────────────┘  └──────────────┘  └──────────────┘
```

Postgres and Redis are optional. Without them the gateway runs in memory, which
is correct for one worker and wrong for more than one, and the README says so.

The refund agent is mounted in the same app but is not part of the gateway: it
calls `/v1/chat/completions` over HTTP with its own team key, exactly as an
outside client would. That is deliberate. It exercises the gateway rather than
bypassing it, so a demo of the agent is also a demo of tool passthrough, budgets
and traces.

## Modules

| file | what it owns |
| --- | --- |
| `app/main.py` | the app factory, the chat route, admission, streaming relay, traces |
| `app/providers.py` | provider config, ordering by policy, retry, fallback, circuit breaker |
| `app/limits.py` | sizing a request's cost before it runs, the reservation object |
| `app/store.py` | team state: memory and Postgres implementations, rate limit, traces |
| `app/guard.py` | PII redaction, blocked topics |
| `app/schema.py` | JSON-schema validation, repair, and the repair turn |
| `app/cache.py` | semantic cache: embeddings, pgvector, threshold, TTL |
| `app/dashboard.py` | trace summary and the HTML page, including the simulated-data banner |
| `app/prompts.py` | prompt registry, eval grid, promotion rule |
| `app/agent.py` | the refund agent: tool loop, sqlite orders, gateway calls |
| `tools/` | a fake provider and a load test. Not part of the product |

## A request, in order

1. Hash the bearer token, look up the team. Unknown → 401. The key itself is
   never stored.
2. Validate the team's routing policy → 400 if it is not one we know.
3. Parse the body, require a non-empty `messages` list → 400 otherwise.
4. Blocked-topic check → 400.
5. Redact PII before anything leaves the process.
6. `store.admit(...)`: rate limit, then reserve money and tokens. Refusal → 429
   and no provider is called.
7. If the cache is on and the request is cacheable: embed, look up, and on a hit
   settle with zero tokens and return.
8. `providers.call(...)`: order providers by the team's policy, skip a failed
   chaos provider or an open breaker, try each twice with backoff, fall back on
   failure. Non-JSON and unusable replies count as failures.
9. Non-stream: charge actual usage, return the provider's JSON with
   `X-Tomato-Provider` and `X-Tomato-Fallbacks`.
   Stream: peek the first frame (so a dead stream can still fall back), then
   relay frames; a mid-stream failure ends with an explicit error event.
10. Settle the reservation in a `finally`, then write one trace off the request
    path.

## Where state lives

| what | memory | Postgres | Redis |
| --- | --- | --- | --- |
| team config | dict | `teams` | - |
| money and tokens spent | counters in the dict | `teams.spent_*` | - |
| in-flight reservations | counters under a lock | `reservations` rows with `expires_at` | - |
| rate limit | per-team deque | - | sorted set, sliding window, Lua |
| circuit breakers | per-provider counters | - | hash per provider, Lua |
| traces | bounded deque | - | `tomato:traces` stream |
| semantic cache | list of vectors | `cache_entries` (pgvector) | - |
| prompts and eval runs | dicts | `prompts`, `eval_runs` | - |
| refund orders | sqlite in memory (agent) | - | - |

Every table is created on startup. There is no migration tool: the schema is
small, and a migration system that nobody runs is worse than none.

## Money

The rule: reserve before the call, settle after it, release in a `finally`.

In memory that is a lock and two counters. In Postgres it is a transaction that
starts with `SELECT ... FROM teams WHERE key_hash = $1 FOR UPDATE`, sums the
live reservations, and inserts one only if `spent + reserved + this` fits the
budget. The row lock is what makes it correct across workers: the second
admission for a team waits, then sees the first one's reservation.

A reservation row expires after 60 seconds, so a worker that dies mid-call stops
holding the team's budget instead of deadlocking it. Expired rows are deleted
opportunistically.

Two honest limits. The prompt size is estimated as characters/4 with 1.3x
headroom, not tokenised, so the reservation is conservative rather than exact. A
provider that reports more tokens than the reservation covered can still push a
request past the budget; closing that fully would mean forcing `max_tokens` onto
requests the client did not ask to truncate.

## Failure handling

| failure | what happens |
| --- | --- |
| provider 5xx, timeout, connection error | retried once, then the next provider in policy order |
| provider returns 200 with HTML | treated as a failure, next provider |
| provider returns 400/422 with JSON | passed back to the client, not retried: it is our request that was wrong |
| provider returns 200 then an error frame | skipped before any byte reaches the client, next provider |
| stream dies mid-flight | terminal `upstream_stream_error` event and `[DONE]`, usage charged |
| all providers fail | 503 `providers_unavailable` |
| breaker open | provider skipped until its probe window |
| cache or embedding fails | treated as a miss; the request goes to the provider |
| Redis unreachable | breaker fails open, rate limit falls back per worker, traces stop |
| schema cannot be satisfied | one repair turn, then 502 `schema_validation_failed`, tokens still charged |

## Observability

Every request writes one trace record: id, timestamp, team hash prefix, route,
model, provider, fallbacks, cache hit or miss, tokens, INR, latency, status,
error, and `synthetic`.

`synthetic` is set when the provider's base URL is a local address or when
`SYNTHETIC_TRACES=true`. The dashboard counts it and shows a banner. This exists
because the fastest way to mislead a judge is to screenshot a 70 ms p50 produced
by a stub and call it a provider's latency.

The dashboard reads the last N traces from the stream, filters them to the
window, and reduces them three ways: by team, by provider, and one row per
request. Percentiles are nearest-rank.

## Deployment

One Render web service on the free plan (512MB, Docker build from this repo),
with Neon for Postgres and Upstash for Redis. All three are free and none asks
for a card. Free Render sleeps after 15 minutes without traffic, so a free
uptime pinger hits `/healthz` every 10 minutes. [DEPLOY.md](DEPLOY.md) is the runbook and
`render.yaml` is the blueprint. Fly is gone: it needs a card.

Two consequences worth stating. A sleeping instance loses in-flight streams but
not state: budgets, prompts, rate limits and traces live in Neon and Upstash.
And the process writes nothing to local disk, so Render's ephemeral filesystem
costs nothing here.

Scaling out is safe because money, rate limit and breakers live outside the
process, and it is also unnecessary: the gateway's own work is a few
milliseconds per request, so one worker is not the limit until hundreds of
requests a second.

## Decisions worth defending

- **Rules decide money, models do not.** The refund agent's eligibility is code.
  A model may classify a free-text reason; it cannot approve a refund.
- **Deterministic eval scoring.** No model judges another model. A judge is a
  second opinion that costs money and cannot be audited like a string check.
- **Reservations, not checks.** A check before the call plus an add after it is
  the bug this design exists to avoid.
- **Schema enforcement beats streaming when both are asked for.** A stream that
  has to be validated is not a stream; the header says `skipped-stream` rather
  than pretending.
- **A cache that cannot answer is a miss.** Cache and embedding failures never
  become request failures.
- **Versioned prompts.** Editing a prompt in place would silently invalidate
  every eval result that came before it.
- **One page, no build step.** A dashboard that needs npm is a dashboard that
  can fail to load in front of a judge.

## Not built, not verified

- Never run against a real Groq or Gemini key. Every provider answer in the
  tests and in the screenshots came from a stub.
- The Gemini embedder has never been called against the real endpoint.
- The refund agent's orders table is sqlite in memory with three sample orders,
  and executing a refund writes a ledger row: no payment provider is connected.
- The cache does an exact scan; an ivfflat index needs data to tune against.
- The circuit breaker fails open if Redis is unreachable, which is a choice, not
  a guarantee.
