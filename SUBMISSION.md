# Submission write-up

Paste-ready text for the round form. Everything in it is either a test result or
a measurement from this build; where something is not proven, it says so.

---

## What I built

Tomato AI Gateway: an OpenAI-compatible gateway that puts several LLM providers
behind one endpoint and makes them behave like one dependable service, plus a
small tool-calling refund agent that reaches the model only through the gateway.

It answers the four questions a gateway has to answer, and each answer is code
with a test rather than a claim:

- **Who gets served?** `POST /v1/chat/completions` takes an OpenAI-shaped body and
  a team bearer key. Routing policies per team (`cheapest`, `fastest`,
  `best_quality`) choose a provider by configured weights. An unknown model name,
  including `auto`, follows the team's policy rather than failing. Responses
  stream, tool calls pass through, and the response headers say which provider
  served the request and which ones were tried first.
- **Can it fail over?** A provider that returns 500, 503, a non-JSON body, or an
  SSE stream whose first frame is an error is retried, then skipped. A circuit
  breaker opens after three consecutive failures and lets one probe through every
  30 seconds, shared across workers through Redis when Redis is configured.
- **Can it be trusted with money?** Every request reserves its worst-case cost
  against a per-team INR budget and token budget before calling a provider, then
  settles against the tokens the provider actually reported. The reservation is
  taken under a row lock in Postgres, so two concurrent requests cannot both
  spend the last affordable rupee. That is tested with a concurrent burst, not
  argued.
- **Can you tell what happened?** One trace per request goes to a Redis Stream, or
  to a Postgres table when there is no Redis, and a dashboard reads either: p50,
  p95, error rate, spend in INR, tokens, cache hits, fallbacks, per team and per
  provider. Requests served by a stub provider are marked on the trace itself and
  the dashboard shows a banner, so simulated latency can never be presented as a
  real model's.

Around that: PII redaction, blocked topics, JSON-schema validation with one
repair turn, a semantic cache with three safety rules, a prompt registry with
immutable versions and an eval grid, and team-scoped ownership of every prompt
and eval run.

## Design decisions that matter

**Reserve, then settle.** Estimating cost before a call and charging after is the
only way a budget survives concurrency. The estimate is deliberately
conservative (characters over four, times 1.3, plus max tokens); the settle uses
the provider's own `usage`. A request that fails after the provider billed still
settles, because the provider charged for it.

**The cache is keyed on meaning plus shape, and a hit is checked before it is
served.** The key includes the team, the embedding model, the requested model,
temperature, and every output-shaping field (`response_format`, `max_tokens`,
`stop`, `top_p`, `n`, `seed`, penalties, logprobs). A hit is re-validated against
the schema the caller asked for. And every number and ID-like token in the prompt
must match exactly, because "where is order 8841" and "where is order 8842" are
a hair apart in embedding space and are not the same question. Each of those
three is a separate test.

**Promotion needs evidence.** A prompt version can only be promoted if the most
recent eval run shows it scoring at least as well as the active version, unless
the caller passes `force`, which is recorded as forced. Every eval cell carries
its latency and its INR cost, so a version that scores the same for less money is
visible rather than guessed.

**Model-level failover is not vendor-level failover, and the system says so.**
A second model on the same vendor (`gemini_strong`) exists because a real Gemini
key returned `503 high demand` during this build. It inherits the vendor's key,
and both `/healthz` and the README describe it as one vendor with two models.
The provider table is configuration, not code: any OpenAI-compatible endpoint
joins routing, fallback, breakers and the dashboard by setting `NAME_BASE_URL`,
`NAME_API_KEY` and `NAME_MODEL`.

**A sleeping free host is not an excuse for losing state.** The free deploy runs
one Render web service with Neon Postgres. Traces go to Postgres when Redis is
absent, so the dashboard survives a restart and a spin-down. `/healthz` reports
what is configured and whether it answered, never a value, and turns into a 503
with the reason when a configured dependency is unreachable.

## What the round's requirements asked for, and where each one lives

- `POST /v1/chat/completions`, OpenAI-compatible, streaming, bearer auth: `app/main.py`.
- `X-Tomato-Chaos: fail-provider=<name>` to force a provider failure: `chaos_provider()` in `app/main.py`, used by the failover demo.
- `POST /api/eval/team` to mint a team key, `GET /api/eval/providers` to list providers: `app/main.py`.
- Unknown model names, including `auto`, follow the team policy: `providers.order()`.
- Eval hooks behind an environment flag (`EVAL_HOOKS`), with `ADMIN_KEY` gating writes to `/api/eval` when set while the dashboard, trace summary and provider list stay readable: `app/prompts.py`, `app/dashboard.py`, `app/admin.py`.

## Honesty section, which is the part I would want a reviewer to read

- 142 tests pass against a real Postgres 16 and Redis; 130 pass and 12 skip without
  them. Provider calls in the suite go through a stub transport, so the tests
  prove the gateway, not a model.
- A real Gemini chat call (HTTP 200, `gemini-3.5-flash-lite`, 0.6 s, 7 tokens) and
  a real Gemini embedding call (`gemini-embedding-2`, 768 dimensions) both
  succeeded on a real key. A real Neon Postgres accepted the schema, pgvector and
  every round trip.
- **Both vendors answered through the live URL**: Groq returned 200 in 1.21 s and
  reported 280 tokens for a real call; with Groq forced to fail, Gemini served
  the request and the response header named the fallback; the reverse direction
  worked too.
- **The semantic cache hit on a real embedding of a real prompt**: the second
  identical request at temperature 0 came back with zero tokens, ₹0.00 and the
  same answer.
- The deployed instance has no `DATABASE_URL`, so its traces live in memory and
  reset when the free host sleeps. Postgres is proven against Neon on this code,
  not on the deployment.
- The eval grid has been run against stub providers, not against real vendors,
  and the three optional provider slots have no keys and have never been called.

I would rather hand over those four lines than a demo that breaks in front of a
reviewer.
