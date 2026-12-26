# Deploy, free, on Render + Neon + Upstash

Three free services, no card on any of them. Render runs the container from this
repo, Neon holds Postgres (with pgvector), Upstash holds Redis. A free uptime
pinger keeps the Render service awake so a judge never meets a cold start.

Total cost: 0. What the free tiers actually give, from each provider's own pages
on 2026-12-26:

| Service | Free tier | The catch |
| --- | --- | --- |
| Render web service | 512MB RAM, `free` instance, 750 instance hours per workspace per month | Spins down after 15 minutes with no traffic; the next request waits about a minute. Ephemeral disk, no persistent disk on free |
| Neon Postgres | 1GB storage per project, no card | Compute scales to zero after a few minutes idle, so the first query after a nap is slower. Free Neon does not expire |
| Upstash Redis | 250MB, 500K commands a month, one free database | Counts every command, so a busy demo can reach 500K |

Render's own free Postgres expires 30 days after creation, which is why the
database lives on Neon instead.

## What runs where

```
phone browser ──> Render (tomato-gateway, Docker, 512MB)
                        │
                        ├──> Neon Postgres  (teams, budgets, prompts, pgvector cache)
                        └──> Upstash Redis  (rate limit, breakers, traces)
```

`render.yaml` in this repo is the blueprint: Docker build from `Dockerfile`,
free plan, health check on `/healthz`, and the environment variables listed
below. It has not been deployed. Nothing here has been run against Render.

## Step 1: Neon (the database)

On the phone, in a browser:

1. Go to `neon.com` and tap **Sign up**. Choose **Continue with Google** and pick
   `bluckyg123@gmail.com`. No card is asked for.
2. On the project screen tap **Create project**. Name it `tomato`. Leave the
   Postgres version at its default. Pick the region closest to India that the
   list offers, `AWS ap-southeast-1` (Singapore) if it is there.
3. When the project opens, find **Connect** (or the connection string panel) and
   copy the string that starts `postgresql://`. Use the **direct** one, not the
   one with `-pooler` in the host, unless you have to: the app also handles a
   pooled host, but direct is the simpler path. Keep the `?sslmode=require`.
4. Paste it somewhere you can copy from again. This is `DATABASE_URL`.

The app creates its own tables on first start (`teams`, `reservations`, `prompts`,
`eval_runs`, `cache_entries`) and runs `CREATE EXTENSION IF NOT EXISTS vector`.
Neon supports pgvector, so nothing else is needed.

## Step 2: Upstash (the cache and the rate limiter)

1. Go to `upstash.com` and tap **Sign up**, again **Continue with Google** with
   the same address.
2. Open the **Redis** tab, tap **Create database**. Name it `tomato-cache`. Type:
   **Regional**. Region: the one nearest you, `ap-southeast-1` if listed. Turn
   **TLS** on (it is on by default).
3. Open the database, scroll to **REST API / Connect**, and copy the **Redis
   URL** that starts `rediss://` (the TLS one). That is `REDIS_URL`.

Upstash counts commands, not connections. One chat request costs roughly six:
the rate-limit script, a couple of breaker reads and writes, and the trace
write. 500K a month is tens of thousands of requests.

## Step 3: Render (the app)

1. Go to `render.com` and tap **Get Started**, then **GitHub**, and authorise it
   for the account that owns `bluckyg123-commits/tomato-ai-gateway`. No card.
2. On the dashboard tap **New**, then **Blueprint**. Pick the
   `tomato-ai-gateway` repo. Render reads `render.yaml` and shows one service.
3. It asks for the values marked as secrets. Paste:
   - `DATABASE_URL`: the Neon string from step 1
   - `REDIS_URL`: the Upstash string from step 2
   - `GROQ_API_KEY`, `GEMINI_API_KEY`: the two provider keys
   - `GROQ_MODEL`, `GEMINI_MODEL`: the exact model ids those keys may call
   - `ADMIN_KEY`: any long random string you choose. This is the password for
     `/api/eval`. Set it or the eval surface is open.
4. Tap **Apply**. The first build takes a few minutes. When it goes live the URL
   is `https://tomato-gateway.onrender.com` (Render adds a suffix if the name is
   taken; the real URL is shown on the service page).

## Step 4: keep it awake

Free Render sleeps after 15 minutes without traffic, and a judge should not meet
a one-minute cold start.

1. Go to `uptimerobot.com` (or `cron-job.org`), sign up free, no card.
2. Add a monitor: type **HTTP(s)**, URL
   `https://tomato-gateway.onrender.com/healthz`, interval **10 minutes**.
3. Save. That is the whole job: one request every 10 minutes is enough to keep
   the service counted as active.

750 instance hours a month covers one always-on service (a month is about 730
hours). Do not add a second free web service to the same workspace or the hours
run out and Render suspends both until the next month.

## Step 5: check it is actually up

```sh
curl -s https://tomato-gateway.onrender.com/healthz
# {"ok":true}

curl -s https://tomato-gateway.onrender.com/api/eval/providers \
  -H "X-Admin-Key: $ADMIN_KEY"
# {"providers":["groq","gemini"]}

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

## What the code assumes, and what it does not

- **One process, not one machine.** The Dockerfile starts a single uvicorn
  process, and everything shared lives in Postgres and Redis, so a second
  instance would be safe. A second *worker* is safe too, with both URLs set.
  Without `DATABASE_URL` or `REDIS_URL` the state is per-process and the README
  says so.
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
  Neon and Upstash.
- `fly.toml` is gone. Fly needs a card and this is a zero-cost build.
