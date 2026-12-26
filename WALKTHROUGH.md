# Walkthrough notes

Short answers to the questions this build will be asked. Everything here
describes code that exists today; the cache section is marked pending.

## 1. The hot path

`POST /v1/chat/completions` in `app/main.py`, in order:

1. Hash the bearer token and look the team up. Unknown key -> 401. The key
   itself is never stored, only its SHA-256.
2. Validate the policy name -> 400 `invalid_policy` if it is not one of
   cheapest / fastest / best_quality.
3. Parse the body and require a non-empty `messages` list -> 400 otherwise.
4. Blocked-topic check on the user turns -> 400 `blocked_topic`.
5. Redact PII in the messages before anything leaves the process.
6. `store.admit(...)` -> rate limit, then reserves money and tokens.
   A refusal is a 429 and nothing is called.
7. `providers.call(...)` walks the provider order for the team's policy. Each
   provider gets two attempts with a 250 ms backoff, the circuit breaker can
   skip it, and the chaos header can mark one as failed on purpose. The first
   usable answer wins; the rest are recorded as fallbacks.
8. Non-stream: charge actual usage, return the provider's JSON with
   `X-Tomato-Provider` and `X-Tomato-Fallbacks`.
   Stream: hand the response to `relay()`, which forwards frames and settles
   the reservation in a `finally`.
9. One trace record is written off the request path (a task, not an await) to
   the Redis Stream `tomato:traces`.

## 2. Circuit breaker

`Breaker` in `app/providers.py`. Three consecutive failures open it. While
open, `allow()` returns False for 30 seconds. The first call after that window
opens the window again and is let through as the single probe: if it succeeds
the failure count resets, if it fails the window restarts. One probe at a time
is the point, otherwise a recovering provider takes the whole fallback flood at
once. A provider that returns a 4xx caused by our own request is not counted as
a failure, and a stream that dies mid-flight is.

With `REDIS_URL` set the counters live in Redis and every worker reads the same
ones: `HGET fails`, and the probe window is claimed inside a Lua script so two
workers cannot both send the probe. Keys expire after 5 minutes, so a provider
nobody is calling costs nothing. If Redis itself is unreachable the breaker
fails open, because a request should not be refused over the health of the
breaker store. Without `REDIS_URL` it is the in-memory version, one per worker.

## 3. Budget safety

`app/store.py`. The bug it fixes: checking a running total before the call and
adding to it after means ten concurrent requests each see the same stale total
and all pass.

Two implementations, one contract:

- `MemoryStore` holds a per-team `asyncio.Lock`. Reserve, then settle, both
  under it. Correct for one worker.
- `PostgresStore` writes a reservation row inside a transaction that starts
  with `SELECT ... FROM teams WHERE key_hash = $1 FOR UPDATE`. That row lock is
  what makes it correct across workers: the second admission for a team waits,
  then reads the sum of live reservations including the first one, and refuses
  if the budget cannot cover both. The check is `spent + live reservations +
  this reservation <= budget`.

A reservation row expires after 60 seconds, so a worker that dies mid-call
stops holding budget instead of deadlocking the team forever. Reservations are
released in a `finally`, so a failed, refused or disconnected call gives its
money back immediately in the normal case.

Honest limits:
- The prompt estimate is characters/4 with 1.3x headroom, not a tokenizer, so
  it is conservative rather than exact.
- Overshoot is still possible if a provider reports more tokens than the
  reservation covered. With the default 1024-token completion allowance that
  needs a prompt far larger than its estimate.
- Admission is serialised per team by a row lock. That is the correct trade:
  one team's burst queues, different teams do not.

## 4. Stream safety

Two distinct cases:
- The provider answers 200 and its first frame is an error. Nothing has been
  sent to the client yet, so `open_stream()` discards it, marks the provider
  unhealthy and opens the next one. The fallback still works for streams.
- The stream dies after content has been forwarded. Headers and bytes are
  already on the wire, so a replay is impossible. `relay()` emits a terminal
  `{"error": {"code": "upstream_stream_error"}}` event and `data: [DONE]`, and
  charges whatever usage the provider reported before dying. A client can tell
  the difference between "finished" and "broke" without guessing.

## 5. Structured output safety (M5)

`app/schema.py`. A client asks with the OpenAI-compatible `response_format`.
The gateway parses the reply tolerantly (code fence, preamble, trailing commas,
smart quotes), validates it against the schema with `jsonschema`, and replaces
the message content with canonical JSON. If validation fails it makes exactly
one repair turn that names the validation error; a second failure returns 502
`schema_validation_failed` with the reason, never a 200 carrying invalid JSON.

Two honest limits: a streaming request with a schema is passed through without
validation, and the header says `skipped-stream`; and the repair turn is a
second provider call, which is charged but may exceed the original reservation.

## 6. Cache safety (M4)

`app/cache.py`. Five rules, each one a way a cache can serve a wrong answer:

1. **Per team.** The team's key hash is in every lookup and every insert. One
   team's answer is never handed to another.
2. **Per embedding model.** The model name is in the key, because two models put
   the same text in different coordinate systems and mixing them compares
   nonsense with confidence.
3. **Only replay what is safe.** Non-stream, no tools, temperature at or below
   0.3, a 200 with content. A stream cannot be replayed from a stored body, and a
   tool call has side effects the client is waiting on.
4. **Nothing lives forever.** Every entry has a TTL, an hour by default. A cached
   answer is a claim about the world, and the world moves; the TTL is the
   smallest honest bound on that. Expired rows are filtered out of the query and
   swept from the table.
5. **A broken cache is a miss.** Every embedding and cache call is wrapped: an
   error falls through to the provider, it never fails the request.

Money: the lookup happens after admission, so a hit still counts against the
rate limit, and the reservation is settled with zero tokens. The hit also
reports `usage` of zero, because reporting the original 300 tokens would make a
free request look like a paid one in every cost dashboard downstream.

Threshold and TTL are both configuration (`CACHE_MAX_DISTANCE`,
`CACHE_TTL_SECONDS`) because both are judgement calls about this product's data:
how similar is similar enough, and how stale is too stale. Neither should be a
constant buried in code.

Storage is pgvector, cosine distance, exact scan. An ivfflat index needs data to
tune its lists against, so it goes in once there is data.

## 7. The dashboard, and saying when data is fake

`app/dashboard.py`. Three tables and a banner, no build step: the deploy target
is one 512MB machine and a dashboard that needs npm is a dashboard that fails in
front of a judge.

The part that matters is not the percentiles, it is the label. A trace carries
`synthetic: true` when its provider's base URL is a local address or when
`SYNTHETIC_TRACES=true` is set. The page counts those and prints a banner: how
many of the window's requests came from a stub, and that the latency, tokens and
spend shown are simulated. The mark lives on the record, so the page cannot be
wrong about it, and it survives being exported or screenshotted.

Percentiles are nearest-rank, not interpolated: with ten samples p95 is the
ninth, and nobody has to wonder which method produced the number. Error rate
counts a 5xx or a non-empty error field, so a stream that died mid-flight is an
error even though its HTTP status was 200.

## 8. Prompt registry and promotion

`app/prompts.py`. A prompt is a name, a version and a template, and versions are
immutable. Editing a prompt in place would quietly invalidate every eval result
that came before it, which is the whole point of keeping a registry.

An eval is a grid: versions x models x cases, one provider call per cell, capped
at 50 calls so a run cannot quietly spend a team's budget. Scoring is
deterministic checks (contains, equals, regex, json_has_keys) because a model
judging a model costs money and cannot be audited the way a string comparison
can.

Promotion requires evidence: the most recent run for that prompt must show the
target scoring at least as well as the active version. `force` skips that and is
recorded as forced, because sometimes a person does know better than the grid,
and the record should say when that happened.

## 9. Measured, not estimated

Run in this sandbox with `tools/fake_provider.py` as the upstream: one uvicorn
process, a simulated 80 ms of provider latency and 300 tokens per reply, real
Postgres 14 and real Redis 6.2. The provider is fake, so these numbers measure
the gateway, not a model.

Sequential, 30 requests each:

| path | median | added by the gateway |
| --- | --- | --- |
| provider alone | 83.5 ms | - |
| gateway, in memory | 86.9 ms | 3.4 ms |
| gateway, Postgres + Redis | 89.8 ms | 6.3 ms |

So the gateway costs 3-6 ms of a real request, and 3 of those milliseconds are
the three Postgres round trips (team lookup, admission, settle) plus one Redis
round trip for the rate limit.

Concurrent, all 200s, no errors:

| concurrent | wall | p50 | p95 |
| --- | --- | --- | --- |
| 10 | 260 ms | 251 ms | 257 ms |
| 50 | 486 ms | 364 ms | 439 ms |
| 200 | 2185 ms | 1440 ms | 2094 ms |
| 500 | 10544 ms | 5785 ms | 9991 ms |

Read those with care, and read the control: at 50 concurrent the fake provider
alone takes 212 ms for the same burst. The gateway's 486 ms is 274 ms more,
which is almost exactly 50 x 5.5 ms. The added cost is not waiting, it is CPU
work in one process, so it serialises on the GIL. Beyond about 100 concurrent
the fake provider and the load client saturate before the gateway does, so I
cannot claim the gateway's ceiling from these numbers; I can claim the cost per
request.

That is the 10x answer, with a number: one worker does roughly 160-290 requests
a second of gateway work whatever the provider does. The fix is more workers
(`uvicorn --workers N`), which is now safe because money, rate limit and
breakers are shared, and after that, fewer round trips per request.

## 10. Refund agent (M8)

`app/agent.py`. `POST /api/agent/refund` takes a message. The model calls two
tools, `get_order` and `check_refund_eligibility`, on a mock orders database.
Code decides eligibility (not already refunded, 7 days or less). Every LLM call
goes through the gateway over HTTP, so redaction, budgets and traces apply.
It issues no refunds. Tested with a fake model only.

## 11. Where 10x breaks

- Teams, money and (with Redis) the rate limit and breakers are shared, so the
  numbers hold across workers. What is still per worker: nothing that costs
  money, only the in-process caches.
- Admission takes a row lock per team, so a single team's throughput is capped
  by how fast Postgres can serialise its admissions. Thousands of requests a
  second for one team would need a different accounting shape, not a faster
  query.
- Every request now costs a few Postgres round trips (team lookup, admission
  transaction, settle). At high volume the fix is caching the team row, not
  removing the ledger.
- One `httpx.AsyncClient` is shared by every request: fine to a few thousand
  concurrent streams, at which point connection-pool limits and timeouts matter
  more than the gateway's own Python.
- None of this is the real bottleneck until the provider call is: 300-2000 ms
  there against microseconds of gateway work.
