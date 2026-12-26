"""Team state: rate limit, money, tokens and traces.

Two implementations behind one interface:

  MemoryStore   process-local, the default, used by the tests and a single worker
  PostgresStore shared across workers: money and tokens live in Postgres, the
                rate limit lives in Redis when REDIS_URL is set, and traces live
                in Redis when it is set and in Postgres when it is not

Both keep the same invariant: a request reserves before it calls a provider and
settles after it returns, and the sum of live reservations is visible to the
next admission. In Postgres that is one row lock per team, so two workers
cannot both admit the last affordable request.
"""
import asyncio
import os
import time
import uuid
from datetime import datetime, timezone
from collections import deque

from . import env
from .limits import Reservation

WINDOW_SECONDS = 60
TRACE_STREAM = "tomato:traces"

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    key_hash       text PRIMARY KEY,
    rpm            integer NOT NULL,
    budget_inr     double precision NOT NULL,
    token_budget   bigint,
    blocked_topics text[] NOT NULL DEFAULT '{}',
    policy         text NOT NULL,
    spent_inr      double precision NOT NULL DEFAULT 0,
    spent_tokens   bigint NOT NULL DEFAULT 0,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS reservations (
    id         uuid PRIMARY KEY,
    key_hash   text NOT NULL REFERENCES teams(key_hash) ON DELETE CASCADE,
    inr        double precision NOT NULL,
    tokens     bigint NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS reservations_live ON reservations (key_hash, expires_at);
CREATE TABLE IF NOT EXISTS traces (
    id        text PRIMARY KEY,
    ts        timestamptz NOT NULL,
    team      text NOT NULL,
    route     text NOT NULL,
    model     text,
    provider  text,
    stream    boolean,
    fallbacks text,
    cache     text,
    synthetic boolean,
    status    integer,
    ms        double precision,
    tokens    bigint,
    inr       double precision,
    error     text
);
CREATE INDEX IF NOT EXISTS traces_ts ON traces (ts DESC);
"""

# Sliding window in one round trip: trim, count, admit, expire. Runs inside
# Redis, so two workers cannot both take the last slot in a window.
RPM_LUA = """
local key, now, member, limit, window =
  KEYS[1], tonumber(ARGV[1]), ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
if redis.call('ZCARD', key) >= limit then return 0 end
redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, window * 1000)
return 1
"""


class MemoryStore:
    def __init__(self, price_per_1k: float = 1.0):
        self.price_per_1k = price_per_1k
        self._teams: dict[str, dict] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._traces: deque = deque(maxlen=1000)

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def put_team(self, key_hash: str, cfg: dict) -> None:
        self._teams[key_hash] = {
            "cfg": dict(cfg),
            "spent_inr": 0.0,
            "spent_tokens": 0,
            "reserved_inr": 0.0,
            "reserved_tokens": 0,
            "hits": deque(),
        }
        self._locks[key_hash] = asyncio.Lock()

    async def list_teams(self) -> list[dict]:
        rows = []
        for key_hash, entry in self._teams.items():
            cfg = entry["cfg"]
            rows.append({"id": key_hash, "rpm": cfg.get("rpm"), "budget_inr": cfg.get("budget_inr"),
                         "policy": cfg.get("policy"), "spent_inr": round(entry.get("spent_inr", 0.0), 4),
                         "spent_tokens": entry.get("spent_tokens", 0)})
        return sorted(rows, key=lambda row: row["id"])

    async def set_team_budget(self, key_hash: str, budget_inr: float) -> dict | None:
        entry = self._teams.get(key_hash)
        if entry is None:
            return None
        entry["cfg"]["budget_inr"] = float(budget_inr)
        return {"id": key_hash, "budget_inr": entry["cfg"]["budget_inr"]}

    async def team(self, key_hash: str) -> dict | None:
        found = self._teams.get(key_hash)
        return dict(found["cfg"]) if found else None

    async def admit(self, key_hash: str, tokens: int, inr: float) -> tuple[Reservation | None, str | None]:
        lock = self._locks.get(key_hash)
        if lock is None:
            return None, "invalid_api_key"
        async with lock:
            team = self._teams[key_hash]
            now = time.monotonic()
            hits = team["hits"]
            while hits and now - hits[0] >= WINDOW_SECONDS:
                hits.popleft()
            if len(hits) >= team["cfg"]["rpm"]:
                return None, "rate_limit_exceeded"
            if team["spent_inr"] + team["reserved_inr"] + inr > float(team["cfg"]["budget_inr"]):
                return None, "budget_exceeded"
            token_budget = team["cfg"].get("token_budget")
            if token_budget is not None and team["spent_tokens"] + team["reserved_tokens"] + tokens > token_budget:
                return None, "token_budget_exceeded"
            hits.append(now)
            team["reserved_inr"] += inr
            team["reserved_tokens"] += tokens
            return Reservation(key_hash, inr, tokens), None

    async def settle(self, res: Reservation, tokens: int = 0, price_per_1k: float | None = None) -> None:
        lock = self._locks.get(res.key_hash)
        if lock is None:
            return
        async with lock:
            if res.settled:
                return
            res.settled = True
            team = self._teams[res.key_hash]
            team["reserved_inr"] = max(0.0, team["reserved_inr"] - res.inr)
            team["reserved_tokens"] = max(0, team["reserved_tokens"] - res.tokens)
            if tokens > 0:
                price = self.price_per_1k if price_per_1k is None else price_per_1k
                team["spent_inr"] += tokens / 1000 * price
                team["spent_tokens"] += tokens

    async def trace(self, record: dict) -> None:
        self._traces.append(record)

    async def stats(self, key_hash: str) -> dict:
        team = self._teams[key_hash]
        return {k: team[k] for k in ("spent_inr", "spent_tokens", "reserved_inr", "reserved_tokens")}

    async def traces(self) -> list[dict]:
        return list(self._traces)

    async def recent_traces(self, limit: int = 2000) -> list[dict]:
        return list(self._traces)[-limit:]


def stamp(value) -> datetime:
    """A trace timestamp as a datetime, because asyncpg will not take a string.

    Traces arrive with an ISO string from the request path and with a datetime
    when they are read back from Postgres, so both have to work.
    """
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def pool_kwargs(dsn: str) -> dict:
    """Connection options that depend on who is answering the socket.

    A managed Postgres reached through a transaction-mode pooler (Neon's
    `-pooler` host, Supavisor, pgbouncer) can reject the server-side prepared
    statements asyncpg creates by default: "prepared statement already exists"
    or "does not exist", intermittently, under load. Turning the statement cache
    off costs a little speed and makes a pooled URL work. A direct URL keeps the
    cache, so nothing changes for a normal Postgres.
    """
    return {"statement_cache_size": 0} if "-pooler." in dsn else {}


class PostgresStore:
    def __init__(self, dsn: str, redis_url: str | None = None, price_per_1k: float = 1.0):
        self.dsn = dsn
        self.redis_url = redis_url
        self.price_per_1k = price_per_1k
        self.pool = None
        self.redis = None
        self._started = False
        self._start_lock = asyncio.Lock()
        self._hits: dict[str, deque] = {}
        self._rpm_locks: dict[str, asyncio.Lock] = {}
        self._trace_writes = 0

    async def start(self) -> None:
        async with self._start_lock:
            if self._started:
                return
            import asyncpg

            pool_max = int(os.getenv("DB_POOL_MAX", "10"))
            self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=pool_max,
                                               **pool_kwargs(self.dsn))
            async with self.pool.acquire() as conn:
                await conn.execute(SCHEMA)
            if self.redis_url:
                from redis.asyncio import from_url

                try:
                    self.redis = from_url(self.redis_url, decode_responses=True)
                    await self.redis.ping()
                except Exception:
                    self.redis = None  # rate limit falls back to per-worker windows
            self._started = True

    async def close(self) -> None:
        if self.redis is not None:
            await self.redis.aclose()
        if self.pool is not None:
            await self.pool.close()

    async def put_team(self, key_hash: str, cfg: dict) -> None:
        await self.pool.execute(
            """INSERT INTO teams (key_hash, rpm, budget_inr, token_budget, blocked_topics, policy)
               VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (key_hash) DO NOTHING""",
            key_hash,
            cfg["rpm"],
            float(cfg["budget_inr"]),
            cfg.get("token_budget"),
            list(cfg.get("blocked_topics") or []),
            cfg["policy"],
        )

    async def list_teams(self) -> list[dict]:
        rows = await self.pool.fetch(
            "SELECT key_hash, rpm, budget_inr, policy, spent_inr, spent_tokens FROM teams ORDER BY key_hash")
        return [{"id": row["key_hash"], "rpm": row["rpm"], "budget_inr": float(row["budget_inr"]),
                 "policy": row["policy"], "spent_inr": round(float(row["spent_inr"] or 0), 4),
                 "spent_tokens": int(row["spent_tokens"] or 0)} for row in rows]

    async def set_team_budget(self, key_hash: str, budget_inr: float) -> dict | None:
        row = await self.pool.fetchrow(
            "UPDATE teams SET budget_inr = $2 WHERE key_hash = $1 RETURNING key_hash, budget_inr",
            key_hash, float(budget_inr))
        return {"id": row["key_hash"], "budget_inr": float(row["budget_inr"])} if row else None

    async def team(self, key_hash: str) -> dict | None:
        row = await self.pool.fetchrow(
            "SELECT rpm, budget_inr, token_budget, blocked_topics, policy FROM teams WHERE key_hash = $1",
            key_hash,
        )
        return dict(row) if row else None

    async def _rpm_ok(self, key_hash: str, rpm: int) -> bool:
        if self.redis is not None:
            now = time.time()
            allowed = await self.redis.eval(RPM_LUA, 1, f"tomato:rpm:{key_hash}", now, f"{now}-{uuid.uuid4().hex}", rpm, WINDOW_SECONDS)
            return bool(allowed)
        lock = self._rpm_locks.setdefault(key_hash, asyncio.Lock())
        async with lock:
            hits = self._hits.setdefault(key_hash, deque())
            now = time.monotonic()
            while hits and now - hits[0] >= WINDOW_SECONDS:
                hits.popleft()
            if len(hits) >= rpm:
                return False
            hits.append(now)
            return True

    async def admit(self, key_hash: str, tokens: int, inr: float) -> tuple[Reservation | None, str | None]:
        row = await self.pool.fetchrow("SELECT rpm FROM teams WHERE key_hash = $1", key_hash)
        if row is None:
            return None, "invalid_api_key"
        if not await self._rpm_ok(key_hash, row["rpm"]):
            return None, "rate_limit_exceeded"
        rid = str(uuid.uuid4())
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # FOR UPDATE serialises admission per team across every worker.
                team = await conn.fetchrow(
                    """SELECT spent_inr, spent_tokens, budget_inr, token_budget
                         FROM teams WHERE key_hash = $1 FOR UPDATE""",
                    key_hash,
                )
                if team is None:
                    return None, "invalid_api_key"
                live = await conn.fetchrow(
                    """SELECT COALESCE(SUM(inr), 0) AS inr, COALESCE(SUM(tokens), 0) AS tokens
                         FROM reservations WHERE key_hash = $1 AND expires_at > now()""",
                    key_hash,
                )
                if team["spent_inr"] + float(live["inr"]) + inr > team["budget_inr"]:
                    return None, "budget_exceeded"
                if team["token_budget"] is not None and team["spent_tokens"] + int(live["tokens"]) + tokens > team["token_budget"]:
                    return None, "token_budget_exceeded"
                await conn.execute(
                    """INSERT INTO reservations (id, key_hash, inr, tokens, expires_at)
                       VALUES ($1::uuid, $2, $3, $4, now() + interval '60 seconds')""",
                    rid, key_hash, inr, tokens,
                )
        return Reservation(key_hash, inr, tokens, rid), None

    async def settle(self, res: Reservation, tokens: int = 0, price_per_1k: float | None = None) -> None:
        if res.settled:
            return
        res.settled = True
        price = self.price_per_1k if price_per_1k is None else price_per_1k
        charge = tokens / 1000 * price if tokens > 0 else 0.0
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM reservations WHERE id = $1::uuid", res.id)
                if tokens > 0:
                    await conn.execute(
                        "UPDATE teams SET spent_inr = spent_inr + $2, spent_tokens = spent_tokens + $3 WHERE key_hash = $1",
                        res.key_hash, charge, tokens,
                    )
                # A worker that dies mid-call leaves its reservation behind; the
                # expiry above stops it holding budget, this keeps the table tidy.
                await conn.execute("DELETE FROM reservations WHERE expires_at < now() - interval '5 minutes'")

    async def trace(self, record: dict) -> None:
        """A trace goes to Redis when there is one, and to Postgres when there is not.

        Postgres is the better fallback than a process buffer: the dashboard keeps
        working across a restart, and on a free host that sleeps that is the
        difference between a dashboard and a blank page.
        """
        try:
            if self.redis is not None:
                await self.redis.xadd(TRACE_STREAM, {k: ("" if v is None else str(v)) for k, v in record.items()},
                                      maxlen=10000, approximate=True)
                return
            await self.pool.execute(
                """INSERT INTO traces (id, ts, team, route, model, provider, stream, fallbacks, cache,
                                       synthetic, status, ms, tokens, inr, error)
                   VALUES ($1, $2::timestamptz, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
                   ON CONFLICT (id) DO NOTHING""",
                str(record.get("id") or uuid.uuid4().hex), stamp(record.get("ts")),
                str(record.get("team") or ""), str(record.get("route") or ""), str(record.get("model") or ""),
                str(record.get("provider") or ""), bool(record.get("stream")),
                str(record.get("fallbacks") or ""), str(record.get("cache") or ""),
                bool(record.get("synthetic")), int(record.get("status") or 0),
                float(record.get("ms") or 0.0), int(record.get("tokens") or 0),
                float(record.get("inr") or 0.0), str(record.get("error") or ""),
            )
            # Retention without a sweep on every request: one cheap delete every
            # few hundred traces keeps a long-lived deploy from growing forever.
            self._trace_writes += 1
            if self._trace_writes % 200 == 0:
                await self.pool.execute("DELETE FROM traces WHERE ts < now() - interval '7 days'")
        except Exception:
            pass  # tracing must never break a request

    async def recent_traces(self, limit: int = 2000) -> list[dict]:
        """Newest traces, oldest first: from the Redis stream, or from Postgres."""
        if self.redis is not None:
            try:
                entries = await self.redis.xrevrange(TRACE_STREAM, max="+", min="-", count=limit)
            except Exception:
                return []
            return [dict(fields) for _, fields in reversed(entries)]
        try:
            rows = await self.pool.fetch(
                """SELECT id, ts, team, route, model, provider, stream, fallbacks, cache,
                          synthetic, status, ms, tokens, inr, error
                     FROM traces ORDER BY ts DESC LIMIT $1""", limit)
        except Exception:
            return []
        out = []
        for row in reversed(rows):  # oldest first, like the stream
            record = dict(row)
            if record.get("ts") is not None:
                record["ts"] = record["ts"].isoformat()
            out.append(record)
        return out

    async def stats(self, key_hash: str) -> dict:
        team = await self.pool.fetchrow("SELECT spent_inr, spent_tokens FROM teams WHERE key_hash = $1", key_hash)
        live = await self.pool.fetchrow(
            """SELECT COALESCE(SUM(inr), 0) AS inr, COALESCE(SUM(tokens), 0) AS tokens
                 FROM reservations WHERE key_hash = $1 AND expires_at > now()""",
            key_hash,
        )
        return {
            "spent_inr": team["spent_inr"],
            "spent_tokens": team["spent_tokens"],
            "reserved_inr": float(live["inr"]),
            "reserved_tokens": int(live["tokens"]),
        }


def build_store(price_per_1k: float = 1.0):
    dsn = env.read("DATABASE_URL")
    redis_url = env.read("REDIS_URL")
    if dsn:
        return PostgresStore(dsn, redis_url or None, price_per_1k)
    return MemoryStore(price_per_1k)
