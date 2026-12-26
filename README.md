# Tomato AI Gateway (work in progress)

Run: `cp .env.example .env`, fill keys and model names, then
`docker build -t tomato . && docker run --env-file .env -p 8000:8000 tomato`
Test: `pip install -r requirements.txt && python -m pytest`

Keys are read from the environment only. Nothing in the repo contains one, and
nothing prints one.

## Status
- Partial: M1 (2 providers, SSE, tools passthrough, team keys; still not verified against real providers)
- Partial: M2 (policies, retry, backoff, fallback, breaker, chaos header; breaker shared through Redis when REDIS_URL is set; verified against a stub transport, not real providers)
- Partial: M3 (RPM, INR budget and token budget; atomic reserve-then-settle in memory or in Postgres; Redis for a shared rate limit)
- Complete against the stub: M5 (input redaction, blocked topics, JSON-schema repair and one repair turn). Not yet exercised against a real provider.
- Partial: M7 (every request writes one trace record to a Redis Stream; no dashboard yet)
- Partial: M8 (refund agent with tools; tested with a fake model only)
- Pending: M4 cache, M6 prompts/evals

## State
With no `DATABASE_URL` the gateway keeps everything in memory: fine for one
worker, and what the test suite uses by default. Set `DATABASE_URL` and the
teams table and the reservation ledger live in Postgres, so several workers
share one budget; set `REDIS_URL` as well and the rate limit and the circuit
breakers are shared too, and traces go to the `tomato:traces` stream. The
schema is created on startup.

## Refund agent (M8)
`POST /api/agent/refund` with `{"message": "..."}`. It calls tools on a mock
orders database and reaches the LLM only through the gateway. Set `GATEWAY_URL`
(the app's own URL) and `AGENT_API_KEY` (a team key). The endpoint has no auth of
its own, so give that team a small budget. It reports eligibility only.

## Load testing
`tools/fake_provider.py` is a stand-in provider, not a real one: it simulates
latency and token counts. `tools/loadtest.py` fires a burst at a running
gateway. Measured numbers and the caveats that go with them are in
`WALKTHROUGH.md` section 7.

Deploying: see `DEPLOY.md`. `fly.toml` is sized for one always-on 512MB machine
with the health check on `/healthz`.

## Structured output
Send the OpenAI-compatible `response_format` and the gateway validates the
reply against your schema, strips code fences, preamble and trailing commas,
and replaces the content with canonical JSON. If the reply cannot be repaired
that way it makes exactly one repair turn; if that fails too the client gets a
502 `schema_validation_failed` rather than invalid JSON with a 200. The
`X-Tomato-Schema` header says `ok`, `repaired`, `failed` or `skipped-stream`.
A streaming request with a schema is not validated, because validating it means
holding the stream back; the header says so.

## Fixed in this increment
- An unknown routing policy is a 400 `invalid_policy` at team creation and on
  the call path, not a `KeyError` 500.
- A provider that answers 200 with HTML or plain text is treated as a provider
  failure and the next provider is tried; if none answers, the client gets a
  503 `providers_unavailable`, never a 500.
- Budget is reserved before the call and settled after it, under one lock, so
  concurrent requests cannot each pass a check that only covers one of them.
  Reservations are released on failure too.
- A stream that dies mid-flight ends with an explicit
  `upstream_stream_error` event and `[DONE]`, instead of a silent truncation.
  A provider whose first frame is an error is skipped before any byte reaches
  the client, so the fallback still works for streams.

## Known limits
- Without `REDIS_URL` the circuit breaker is per worker, so one worker can be
  sending to a provider another worker has just opened the breaker on.
- The budget reservation estimates prompt size from characters (no tokenizer),
  so it is deliberately conservative, not exact.
- A reservation expires after 60 seconds. A worker that dies mid-call gives its
  money back when the row expires, not the instant it dies.
- Without `REDIS_URL` the rate limit is per worker, so N workers allow N times
  the RPM.
- Trace records are written to a Redis Stream and nothing reads them yet; the
  field set is provisional until the dashboard is specified. A trace for a
  request still in flight when the process is killed can be lost, because the
  write is fired off the request path rather than awaited.
- A stream that fails after the first content frame cannot be replayed, because
  the response headers are already on the wire.

## AI usage
Initial gateway code and tests generated with Claude.
2026-12-26: crash fixes, atomic budget reservation, token budget and stream
failure handling written by the Instinct agent; tests written and run the same
day (14 tests against a stub provider, all passing, no real provider contacted).
2026-12-26: Postgres team and reservation ledger, Redis rate limit and trace
stream added by the Instinct agent, with 6 further tests run against a real
Postgres 14 and Redis 6.2 in the sandbox.
2026-12-26: JSON-schema enforcement and repair, and Redis-shared circuit
breakers, added by the Instinct agent; 7 further tests, 28 in total with
Postgres and Redis set, 21 with neither.
2026-12-26: the load harness (fake provider, load test) and the measured
figures in WALKTHROUGH.md were written and run by the Instinct agent.
2026-12-26: tool-based refund agent and two regression fixes written with Claude.
