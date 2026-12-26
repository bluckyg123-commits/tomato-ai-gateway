# Deploy

Target: one always-on Fly.io machine, 512MB, in `bom` (Mumbai), with a public
HTTPS URL that stays up until 31 Jan. `fly.toml` in this repo is already sized
for it and points the health check at `/healthz`.

These are the commands to run. Nothing here creates an account; that part is
yours. No key is ever written into this repo.

## 1. Sign in and create the app

```sh
fly auth login
fly apps create tomato-gateway
```

If the name is taken, change `app = "tomato-gateway"` in `fly.toml` to match.

## 2. Give it a database and a cache

Either use Fly's own:

```sh
fly postgres create --name tomato-db --region bom
fly postgres attach tomato-db          # sets DATABASE_URL on the app for you
fly redis create                        # Upstash-backed; prints a REDIS_URL
```

or point at free tiers (Neon for Postgres, Upstash for Redis) and set the two
URLs as secrets in the next step. Both work; the app only needs the strings.

## 3. Set the secrets

Write a file that is not in git, then import it and delete it:

```sh
cat > .env.secrets <<'EOF'
GROQ_API_KEY=...
GROQ_MODEL=...
GEMINI_API_KEY=...
GEMINI_MODEL=...
DATABASE_URL=postgres://...
REDIS_URL=redis://...
EOF
fly secrets import < .env.secrets
rm .env.secrets
```

`GROQ_MODEL` and `GEMINI_MODEL` are the exact model ids your keys can call, for
example `llama-3.3-70b-versatile` and `gemini-2.0-flash`. The gateway sends
whatever is configured there, so a wrong id shows up as a provider 400, not a
crash.

If `fly postgres attach` already set `DATABASE_URL`, leave it out of the file.

## 4. Deploy

```sh
fly deploy
```

## 5. Check it is actually up

```sh
curl -s https://tomato-gateway.fly.dev/healthz
# {"ok":true}

curl -s https://tomato-gateway.fly.dev/api/eval/providers
# {"providers":["groq","gemini"]}

curl -s -X POST https://tomato-gateway.fly.dev/api/eval/team \
  -H 'content-type: application/json' -d '{"rpm":60,"budget_inr":100}'
# {"api_key":"tm-..."}   <- save this, it is the eval key

curl -s https://tomato-gateway.fly.dev/v1/chat/completions \
  -H "Authorization: Bearer tm-..." -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Say hi in five words."}]}'
```

## Notes

- `auto_stop_machines = false` and `min_machines_running = 1` are what keep it
  awake. Do not "optimise" those to save money; a sleeping machine fails the
  "stays up until 31 Jan" requirement.
- One machine is enough: the budget and rate limit are shared through Postgres
  and Redis, so a second machine can be added later with `fly scale count 2`
  without double-spending a team's budget.
- `fly logs` shows uvicorn output. Traces are in the `tomato:traces` Redis
  Stream, not in the logs.
