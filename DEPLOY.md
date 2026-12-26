# Deploy, free, on Render + Neon

Two accounts, both "Continue with Google", neither asking for a card. Render runs
the container from this repo. Neon holds Postgres, with pgvector. Redis is
optional and not needed: without `REDIS_URL` the traces go to Postgres, so the
dashboard still works and still survives a restart. A scheduled GitHub workflow
keeps the free Render instance awake, so no uptime service is needed either.

Total cost: 0. What the free tiers actually give, from each provider's own pages
on 2026-12-26:

| Service | Free tier | The catch |
| --- | --- | --- |
| Render web service | 512MB RAM, `free` instance, 750 instance hours per workspace per month | Spins down after 15 minutes with no traffic; the next request waits about a minute. Ephemeral disk, no persistent disk on free |
| Neon Postgres | 1GB storage per project, no card | Compute scales to zero after a few minutes idle, so the first query after a nap is slower. Free Neon does not expire |

Render's own free Postgres expires 30 days after creation, which is why the
database lives on Neon instead.

## What runs where

```
judge ──> Render (tomato-gateway, Docker, 512MB)
              │
              └──> Neon Postgres  (teams, budgets, prompts, traces, pgvector cache)

GitHub Actions ── every 10 min ──> /healthz   (keeps the free instance awake)
```

`render.yaml` is the blueprint: Docker build from `Dockerfile`, free plan, health
check on `/healthz`, and the environment variables below. It has not been
deployed. Nothing here has been run against Render.

## Step 1: Neon (the database)

On the phone, in a browser:

1. Go to `neon.com` and tap **Sign up**. Choose **Continue with Google** and pick
   `bluckyg123@gmail.com`. No card is asked for.
2. On the project screen tap **Create project**. Name it `tomato`. Leave the
   Postgres version at its default. Pick the region closest to India that the
   list offers, `AWS ap-southeast-1` (Singapore) if it is there.
3. When the project opens, find **Connect** (or the connection string panel) and
   copy the string that starts `postgresql://`. Either form works: the pooled
   host with `-pooler` in it is what Neon offers first and it has been verified
   against this code, and a direct host works too. Keep `?sslmode=require`.
4. Paste it somewhere you can copy from again. This is `DATABASE_URL`.

The app creates its own tables on first start (`teams`, `reservations`, `traces`,
`prompts`, `eval_runs`, `cache_entries`) and runs
`CREATE EXTENSION IF NOT EXISTS vector`. Neon supports pgvector, so nothing else
is needed.

## Step 2: Render (the app)

1. Go to `render.com` and tap **Get Started**, then **GitHub**, and authorise it
   for the account that owns `bluckyg123-commits/tomato-ai-gateway`. No card.
2. On the dashboard tap **New**, then **Blueprint**. Pick the
   `tomato-ai-gateway` repo. Render reads `render.yaml` and shows one service.
3. It asks for exactly three things, and nothing else:
   - `DATABASE_URL`: the Neon string from step 1
   - `GROQ_API_KEY`: the Groq key
   - `GEMINI_API_KEY`: the Gemini key

   Everything else already has a working default in `render.yaml`: the base URLs,
   the model ids (`openai/gpt-oss-120b`, `gemini-3.5-flash-lite` as the primary
   Gemini model, and `gemini-3.6-flash` as `gemini_strong` for model-level
   failover), the routing weights, the embedding model and width, and `ADMIN_KEY`,
   which Render generates at random so the eval surface is never left open. Read
   that value from the dashboard's Environment tab when you need to write to
   `/api/eval` yourself; `/healthz` reports only whether it is set. Reading is
   open: `/api/eval/dashboard`, `/api/eval/traces/summary` and
   `/api/eval/providers` answer without a key, so a visitor can see the live
   dashboard. Creating a team, registering or promoting a prompt and running an
   eval all still need the key.

   Five provider slots exist, all OpenAI-compatible: **Groq** and **Gemini** are
   the two this build was written around, and **OpenRouter**, **Together** and
   **DeepSeek** are slots in `.env.example` with their real base URLs and no
   keys. Add a key and a model id to any slot and it joins routing, the fallback
   order, the dashboard and the eval grid with no code change; leave it empty and
   the dashboard lists it as not configured and nothing is routed to it. The
   deployment this was built on has Groq and Gemini set and serves real traffic;
   the other three slots are empty, so its provider table lists three configured
   entries and nothing else.

   `gemini_strong` is not a fourth secret: it inherits `GEMINI_API_KEY`. It is a
   second model on the same vendor, and this runbook calls it that. It exists
   because a real Gemini key returned HTTP 503 "experiencing high demand" for
   `gemini-3.8-flash` during this build, so a busy model falls through to another
   one instead of failing the request.
4. Tap **Apply**. The first build takes a few minutes. When it goes live the URL
   is `https://tomato-gateway.onrender.com` (Render adds a suffix if the name is
   taken; the real URL is shown on the service page).

   **The two provider keys decide whether the service can answer a chat
   request.** They must be set on the service itself, not only in the blueprint
   form: if `GROQ_API_KEY` and `GEMINI_API_KEY` are missing or blank, the
   service still starts and `/healthz` still answers 200, but its provider list
   is empty (`"usable": []`, `"vendors": []`), the landing page says
   **degraded**, and every chat request returns 503 naming the variables to set.
   That is what this deployment looked like before its keys were added, and it is
   the state a fresh deploy starts in.
   That is how one deployment spent an evening: providers listed as usable
   because a base URL and a model id were present, with no key behind any of
   them. A provider now counts as usable only with a base URL, a model **and** a
   key.

`REDIS_URL` is not in the blueprint on purpose. Leave it unset and the rate
limit and circuit breakers are per-process, which is correct for one instance,
and traces are written to Postgres so the dashboard works. Set it only if a
second instance is ever added.

## Step 3: keep it awake, with the workflow already in the repo

Free Render sleeps after 15 minutes without traffic, and a judge should not meet
a one-minute cold start. The repo already has `.github/workflows/keepalive.yml`,
so there is nothing to sign up for:

1. Open the repo on GitHub, tap **Actions**, and enable workflows if GitHub asks.
2. Open **keepalive** in the list and tap **Run workflow** once to check it
   works. It curls `/healthz` and fails loudly on anything but a 200.
3. After that it runs by itself every 10 minutes.

If the deployed URL is not the default, set a repository variable
`HEALTHZ_URL` to the real `/healthz` URL: **Settings**, **Secrets and variables**,
**Actions**, **Variables**, **New repository variable**.

Two things GitHub does that are worth knowing: scheduled runs can be delayed by
a few minutes under load, which is harmless here, and GitHub disables scheduled
workflows in a public repo after 60 days without a commit. If the pings stop
arriving, that is why, and one tap on **Enable workflow** brings them back.

## Step 4: check it is actually up

```sh
curl -s https://tomato-gateway.onrender.com/healthz
# {"ok":true}

curl -s https://tomato-gateway.onrender.com/api/eval/providers
# {"providers":["groq","gemini","gemini_strong"]}   read-only, no key needed

curl -s -X POST https://tomato-gateway.onrender.com/api/eval/team \
  -H "X-Admin-Key: $ADMIN_KEY" -H 'content-type: application/json' \
  -d '{"rpm":60,"budget_inr":100}'
# {"api_key":"tm-..."}   <- save this, it is the eval key

curl -s https://tomato-gateway.onrender.com/v1/chat/completions \
  -H "Authorization: Bearer tm-..." -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Say hi in five words."}]}'
```

If the first request after a quiet period takes a minute, that is the free
instance waking up, not a bug.

## What has been verified, and what has not

Verified on 2026-12-26 against a real Neon project on the free plan, running the
app's own code with no Redis:

- The pooled DSN connects with the statement cache off, which is what a
  transaction-mode pooler needs.
- Server PostgreSQL 18.7, pgvector 0.8.7, and `CREATE EXTENSION IF NOT EXISTS
  vector` succeeds.
- The schema is created: teams, reservations, traces, prompts, eval_runs, and
  cache_entries with a `vector(768)` column.
- Round trips: a team, a trace read back through `recent_traces`, a prompt, an
  eval run, and a 768-wide cache entry that hit on an identical vector and
  refused a different number signature.
- A full local run of the gateway against that database with no Redis: `/healthz`
  reported `traces: postgres`, a chat request completed, an eval cell came back
  with a latency and an INR cost, and the dashboard summary read the trace out of
  Postgres. Resident memory 56.8MB.
- Every verification row was deleted afterwards; the database is empty.

Not verified: the container build itself. There is no Docker on the machine that
wrote this, so `Dockerfile` (python:3.12-slim, `pip install -r requirements.txt`,
uvicorn) has not been built here. That is the first thing Render will do, and the
first place to look if the deploy fails before the health check.

Checked by inspection instead: every package in `requirements.txt` is either pure
Python or publishes a `cp312` manylinux wheel, so the slim image needs no
compiler. `asyncpg` is the only package with a C extension, and its files include
`asyncpg-0.32.0-cp312-cp312-manylinux_2_28_x86_64.whl` (and aarch64). The other
compiled pieces, `pydantic-core` and `rpds-py`, arrive through `fastapi` and
`jsonschema` and also publish cp312 manylinux wheels. If a future release of any
of them dropped its wheel, pip would try to compile and fail on an image with no
gcc; pinning the versions is the fix if that ever happens.

## What the code assumes, and what it does not

- **One process, not one machine.** The Dockerfile starts a single uvicorn
  process. With `DATABASE_URL` set, money, tokens, prompts and traces are in
  Postgres, so a restart loses nothing. Without `REDIS_URL` the rate limit and
  the breakers are per-process, which is the right answer for one instance and
  the wrong answer for two.
- **No local disk.** Nothing is written to the filesystem at runtime: no
  uploads, no local database, no cache files. Render's ephemeral disk therefore
  costs nothing here, and a redeploy loses nothing.
- **Memory.** Measured locally with Postgres and Redis attached: 51MB resident
  after start, 60MB after a burst of requests and a trace write. The free
  instance has 512MB, so there is roughly eight times the headroom.
- **CPU.** Render's pricing page lists the free instance as 512MB and does not
  publish a CPU figure, so this is not verified. The process is a single async
  loop, and the work per request is JSON in, JSON out plus a couple of SQL
  statements, so a fraction of a core is the expected shape. Treat "0.1 CPU" as
  plausible, not measured.

## Notes

- `render.yaml` sets `autoDeployTrigger: commit`, so a push to `main` deploys.
- Secrets are set in the Render dashboard, never in this repo. `.env` is
  gitignored and `.env.example` lists the names with empty values.
- A sleeping instance loses in-flight SSE streams. State does not: it is in
  Neon, and in Postgres for the traces.
- `fly.toml` is gone. Fly needs a card and this is a zero-cost build.
