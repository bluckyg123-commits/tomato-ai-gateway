# Demo script

A walkthrough of the live deployment, one request per claim, in the order that
tells the story: routing, failover, cache safety, money, structure, the eval gate,
the dashboard. Every step says what it proves and how to read the numbers.

The audience is technical and skeptical, so the script shows failures on purpose:
a forced provider failure, a cache that refuses a hit, a request refused for
money. A gateway that never fails in a demo is a gateway nobody believes.

Set these once in your shell:

```sh
BASE=https://tomato-gateway.onrender.com
ADMIN=...          # the ADMIN_KEY from Render's Environment tab
TEAM=...           # filled in at step 1
```

## Step 0: what the process actually has

```sh
curl -s $BASE/healthz | python3 -m json.tool
```

Look at: `postgres.reachable`, `providers.usable`, `providers.vendors`,
`traces`, `admin_key.set`, `embed_model`.

What it proves: the process reports its own configuration and reachability, and
never prints a value. If `postgres.reachable` is false the endpoint returns 503
with the reason in `problems`, which is the first thing to check when a deploy
looks dead. `providers.vendors` is the honest count of provider *companies*:
`gemini` and `gemini_strong` are one vendor with two models.

If `providers.usable` is empty, no provider key is set and every chat request
below will answer `503 providers_unavailable`. That is the correct answer, not a
bug, and it is worth saying out loud before the demo rather than during it.

## Step 1: a team is how anyone calls this

```sh
curl -s -X POST $BASE/api/eval/team \
  -H "X-Admin-Key: $ADMIN" -H 'content-type: application/json' \
  -d '{"rpm": 60, "budget_inr": 100, "policy": "cheapest"}' | tee /tmp/team.json
TEAM=$(python3 -c "import json;print(json.load(open('/tmp/team.json'))['api_key'])")
```

What it proves: callers get a key, and the key carries the policy and the limits.
The key is stored as a SHA-256 hash; the raw key is never written down.

Also try it without the admin header: `curl -i -s -X POST $BASE/api/eval/team`
returns `401` with `"code": "admin_key_required"`. The eval surface is closed.

## Step 2: routing, and who served the request

```sh
curl -si $BASE/v1/chat/completions \
  -H "Authorization: Bearer $TEAM" -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Say hi in five words."}]}' \
  | sed -n '1,12p'
```

Read the headers: `X-Tomato-Provider` is the provider that answered.
`X-Tomato-Fallbacks` lists the ones tried first, if any.

What it proves: an unknown model name (`auto`) followed the team's policy instead
of failing, and the response says which provider that was. The body's `model`
field is the model the provider says served it, and `usage` is the provider's own
token count, not our estimate.

## Step 3: failover, forced

```sh
curl -si $BASE/v1/chat/completions \
  -H "Authorization: Bearer $TEAM" -H 'content-type: application/json' \
  -H 'X-Tomato-Chaos: fail-provider=gemini' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Say hi again."}]}' \
  | sed -n '1,12p'
```

Expect `200`, `X-Tomato-Provider` different from `gemini`, and
`X-Tomato-Fallbacks: gemini`.

What it proves: a provider failure is absorbed before the client sees it. The
chaos header only works when `EVAL_HOOKS=true`, which is why it exists: it is a
test hook, not a production feature.

Say the honest part here: with only Gemini configured, this is model-level
failover inside one vendor (`gemini` to `gemini_strong`). Cross-vendor failover
needs a second vendor's key, and the code path is the same.

## Step 4: the cache answers the second identical question for nothing

```sh
for i in 1 2; do
  curl -si $BASE/v1/chat/completions \
    -H "Authorization: Bearer $TEAM" -H 'content-type: application/json' \
    -d '{"model":"auto","temperature":0,"messages":[{"role":"user","content":"Where is order 8841?"}]}' \
    | grep -i -E 'x-tomato-cache|x-tomato-provider'
  echo ---
done
```

First call: `X-Tomato-Cache: miss`. Second: `hit`, and the body's `usage` is all
zeros.

What it proves, and what the zeros mean: the second request really did cost
nothing, so reporting zero tokens is the truth rather than a discount. The cache
needs `SEMANTIC_CACHE=true` and a Gemini key; without them both calls are misses.

## Step 5: the cache refuses the question that looks identical

```sh
curl -si $BASE/v1/chat/completions \
  -H "Authorization: Bearer $TEAM" -H 'content-type: application/json' \
  -d '{"model":"auto","temperature":0,"messages":[{"role":"user","content":"Where is order 8842?"}]}' \
  | grep -i -E 'x-tomato-cache'
```

Expect `miss`, even though the two prompts are almost the same vector.

What it proves: numbers and ID-like tokens must match exactly before a semantic
hit is served. This is the failure mode that makes semantic caches dangerous, and
it is one test per rule: the numeric guard, the schema re-check, and the
output-shaping fields in the key. Ask the same question again at temperature 0.9
and it is also a miss, because a different temperature is a different answer.

## Step 6: money stops the request, not the process

```sh
POOR=$(curl -s -X POST $BASE/api/eval/team -H "X-Admin-Key: $ADMIN" \
  -H 'content-type: application/json' -d '{"budget_inr": 0.0001}' \
  | python3 -c "import json,sys;print(json.load(sys.stdin)['api_key'])")

curl -s -o /dev/null -w '%{http_code}\n' $BASE/v1/chat/completions \
  -H "Authorization: Bearer $POOR" -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"hi"}]}'
```

Expect `429` with `"code": "budget_exceeded"`.

What it proves: the budget is enforced before the provider is called, so an
exhausted team cannot spend. The same shape covers `token_budget_exceeded` and
`rate_limit_exceeded`; make a team with `"rpm": 1` and send two requests to see
the rate limit.

## Step 7: structured output, and what happened to it

```sh
curl -si $BASE/v1/chat/completions \
  -H "Authorization: Bearer $TEAM" -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Give the order status as JSON with keys id and status."}],
       "response_format":{"type":"json_schema","json_schema":{"name":"order","schema":
         {"type":"object","properties":{"id":{"type":"string"},"status":{"type":"string"}},
          "required":["id","status"]}}}}' \
  | grep -i 'x-tomato-schema'
```

`X-Tomato-Schema` is `ok` when the first reply already matched, `repaired` when
one repair turn fixed it, and a `502 schema_validation_failed` when two attempts
both missed.

What it proves: the schema is enforced, and the repair is visible rather than
silent. A stream that asks for a schema says `skipped-stream`, because validating
a stream means holding it back, and holding it back is not a stream.

## Step 8: prompts, evals, and the gate on promotion

With `ADMIN_KEY` set, every `/api/eval` call needs the admin header **and** the
team header: the admin key opens the surface, the team key says whose prompts
these are. Calls with only the team key answer `401 admin_key_required`.

```sh
A=(-H "X-Admin-Key: $ADMIN" -H "Authorization: Bearer $TEAM" -H 'content-type: application/json')

# promotion before any evidence is refused
curl -s -X POST $BASE/api/eval/prompts/greet/promote "${A[@]}" \
  -d '{"version":"v2"}'
# 409 {"error":{"code":"no_evidence", ...}}
```

Expect `409 no_evidence`, because nothing has been measured yet. That refusal is
the point of the feature: a prompt cannot go live on an opinion.

```sh
# two versions of one prompt
curl -s -X POST $BASE/api/eval/prompts "${A[@]}" \
  -d '{"name":"greet","version":"v1","template":"Answer briefly: {input}"}'

curl -s -X POST $BASE/api/eval/prompts "${A[@]}" \
  -d '{"name":"greet","version":"v2","template":"Answer in one word: {input}"}'

# an eval grid: versions x models x cases, each cell a real provider call
curl -s -X POST $BASE/api/eval/prompts/greet/evals "${A[@]}" \
  -d '{"versions":["v1","v2"],"models":["gemini-3.5-flash-lite"],"cases":[
        {"input":"capital of France","check":{"type":"contains","value":"Paris"}}]}' \
  | python3 -m json.tool | head -40
```

`models` takes model ids, not provider names: an id that matches a configured
provider's model is routed to that provider, and anything else follows the team's
policy. Use the ids `/healthz` reports (`gemini-3.5-flash-lite`,
`gemini-3.6-flash`) rather than guessing.

Read the run: every cell carries `latency_ms` and `inr`, each version total adds
them up, and the run totals carry `inr` and `latency_ms` for the whole grid. A
cell measured on a local stub during this build read `latency_ms: 28.4` and
`inr: 0.0009` for 30 tokens at 0.03 INR per 1K, which is the arithmetic to
check: 30/1000 x 0.03.

```sh
# now the same promotion has evidence
curl -s -X POST $BASE/api/eval/prompts/greet/promote "${A[@]}" \
  -d '{"version":"v2"}'
```

Expect `200` with `evidence_run` naming the run, or `409 not_better` if `v2`
scored below `v1`. `"force": true` skips the check and is recorded as forced.

Then show that a promotion changes what a chat call gets:

```sh
curl -s $BASE/v1/chat/completions -H "Authorization: Bearer $TEAM" \
  -H 'content-type: application/json' \
  -d '{"model":"auto","prompt":"greet","messages":[{"role":"user","content":"France"}]}'
```

What it proves: the prompt name is an opt-in field, not a change to the OpenAI
surface. The field never reaches the provider, and the trace records
`greet@v2`. Ask for `{"prompt":"greet","prompt_version":"v1"}` to pin a version.

One more thing worth showing, because it is the kind of isolation a reviewer
asks about: a second team sees none of these prompts. Mint a second team key and
call `GET /api/eval/prompts` with it: the list comes back empty, and reading,
running or promoting `greet` answers `404`.

## Step 9: the dashboard

Open in a browser, with the key in the query string because a page cannot send a
header:

```
$BASE/api/eval/dashboard?admin_key=$ADMIN
```

Read it in this order: the banner first (if any request came from a stub provider
it says so, and the numbers are simulated), then the cards (requests, error rate,
p50, p95, spend), then by team, then by provider, then the recent-requests table,
where each row is one request with its provider, tokens, INR, latency, cache
state, fallback and error.

What it proves: the same trace stream that produced the headers in steps 2 to 7
is the source of the page. Every number on it can be traced back to a request the
audience just watched.

The same data as JSON, if a reviewer prefers it:

```sh
curl -s "$BASE/api/eval/traces/summary?admin_key=$ADMIN" | python3 -m json.tool | head -30
```

## Step 10: the refund agent, which only reaches the model through the gateway

```sh
curl -s -X POST $BASE/api/agent/refund -H 'content-type: application/json' \
  -d '{"message":"Can I get a refund for order TM1001?"}' | python3 -m json.tool
```

Expected: a reply, and `tools_used` naming `check_refund_eligibility` or
`get_order`. Sample orders: TM1001 is eligible, TM1002 is older than 7 days,
TM1003 is already refunded.

What it proves: the agent's decision is code, not a model's opinion. The model
chooses which tool to call; the tool decides eligibility; the agent cannot issue a
refund at all, only report.

Caveat to state before running it: this endpoint needs `GATEWAY_URL` and
`AGENT_API_KEY` in the app's environment, and `AGENT_API_KEY` is a team key that
only exists after step 1. If they are not set, the answer is
`502 {"detail":"Gateway request failed"}`, which is the agent refusing to invent
an answer when the gateway cannot be reached.

## Closing line

The three claims worth ending on, each one demonstrated above rather than
asserted: a provider failure does not reach the caller (step 3); a cached answer
can never be served to a different question (step 5); and a team cannot spend
money it does not have, even under concurrency (step 6, and the concurrency test
in `tests/test_store.py`).
