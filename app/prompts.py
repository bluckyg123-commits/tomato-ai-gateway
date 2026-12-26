"""M6: prompt registry and evals.

WHAT THIS IS, AND WHAT I ASSUMED

The spec has not reached us, so this is my design and these are the assumptions,
listed here so they can be corrected in one place:

1. A prompt is a name, a version and a template. Versions are immutable: editing
   a prompt means registering a new version, which is what makes an eval result
   mean anything later.
2. The template uses `{input}` for the case's text. Any other placeholder is a
   400, not a silent empty string.
3. Scoring is deterministic checks: contains, equals, regex, or json_has_keys.
   No model judges another model here. A judge is a second opinion that costs
   money and cannot be audited the way a string check can; if it is wanted it
   should be added deliberately, with its own score column.
4. An eval run is a grid: versions x models x cases. Every cell is one provider
   call, so a run is capped (default 50 calls) and refuses to start beyond that
   rather than quietly spending a team's budget.
5. Promotion requires evidence: a version may be promoted only if the most
   recent run for that prompt shows it scoring at least as well as the currently
   active version, or the caller passes force, which is recorded as such.
6. A failed provider call scores the cell zero and is reported, not hidden.

Everything is behind /api/eval and EVAL_HOOKS, like the rest of the eval surface.
"""
import asyncio
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import env
from . import providers as pv
from .limits import estimate_cost
from .store import PostgresStore

MAX_CALLS_PER_RUN = 50


class PromptVersion(BaseModel):
    name: str
    version: str
    template: str
    note: str | None = None


class Promote(BaseModel):
    version: str
    force: bool = False


class Case(BaseModel):
    input: str
    check: dict


class EvalRun(BaseModel):
    versions: list[str]
    models: list[str]
    cases: list[Case]
    max_tokens: int = 200


class RunRequest(EvalRun):
    prompt: str


def key_hash(authorization: str) -> str:
    import hashlib

    return hashlib.sha256(authorization.removeprefix("Bearer ").encode()).hexdigest()


def render(template: str, case_input: str) -> str:
    """Fill {input}. An unknown placeholder is the caller's error, not ours."""
    try:
        return template.format(input=case_input)
    except (KeyError, IndexError, ValueError) as exc:
        raise ValueError(f"template placeholder {exc} is not supported; only {{input}} is") from exc


def score(text: str, check: dict) -> tuple[bool, str]:
    """One deterministic check. Returns (passed, why)."""
    kind = str(check.get("type") or "").lower()
    value = check.get("value")
    if kind == "contains":
        ok = str(value) in text
        return ok, "" if ok else f"missing {value!r}"
    if kind == "equals":
        ok = text.strip() == str(value).strip()
        return ok, "" if ok else "text did not match"
    if kind == "regex":
        try:
            ok = re.search(str(value), text) is not None
        except re.error as exc:
            return False, f"bad regex: {exc}"
        return ok, "" if ok else f"no match for {value!r}"
    if kind == "json_has_keys":
        try:
            parsed = json.loads(text)
        except ValueError:
            return False, "reply was not JSON"
        if not isinstance(parsed, dict):
            return False, "reply was not a JSON object"
        wanted = value if isinstance(value, list) else [value]
        missing = [k for k in wanted if k not in parsed]
        return (not missing), ("" if not missing else f"missing keys {missing}")
    return False, f"unknown check type {kind!r}"


class MemoryRegistry:
    """Process-local registry. Every entry is namespaced by the team that made it."""

    def __init__(self):
        self.prompts: dict[tuple[str, str, str], dict] = {}
        self.active: dict[tuple[str, str], str] = {}
        self.runs: list[dict] = []

    async def start(self) -> None:
        pass

    async def put(self, team: str, record: dict) -> None:
        self.prompts.setdefault((team, record["name"], record["version"]), record)
        self.active.setdefault((team, record["name"]), record["version"])

    async def get(self, team: str, name: str, version: str | None = None) -> dict | None:
        version = version or self.active.get((team, name))
        record = self.prompts.get((team, name, version)) if version else None
        if record is None:
            return None
        return {**record, "active": self.active.get((team, name)) == record["version"]}

    async def versions(self, team: str, name: str) -> list[dict]:
        return [row for (t, n, _v), row in sorted(self.prompts.items()) if t == team and n == name]

    async def names(self, team: str) -> list[dict]:
        out = []
        for name in sorted({n for (t, n, _v) in self.prompts if t == team}):
            out.append({"name": name, "active": self.active.get((team, name)),
                        "versions": [row["version"] for row in await self.versions(team, name)]})
        return out

    async def set_active(self, team: str, name: str, version: str) -> None:
        self.active[(team, name)] = version

    async def save_run(self, team: str, run: dict) -> None:
        # one record per run id: a run that changes state is updated, not appended
        for index, row in enumerate(self.runs):
            if row["run_id"] == run["run_id"] and row.get("team") == team:
                self.runs[index] = {**run, "team": team}
                return
        self.runs.append({**run, "team": team})

    async def get_run(self, team: str, run_id: str) -> dict | None:
        for row in reversed(self.runs):
            if row["run_id"] == run_id and row.get("team") == team:
                return row
        return None

    async def last_run(self, team: str, name: str) -> dict | None:
        runs = [r for r in self.runs if r["prompt"] == name and r.get("team") == team]
        return runs[-1] if runs else None


class PgRegistry:
    """Shared registry. The team is part of every key, so one team cannot read,
    run or promote another team's prompt even with the right name."""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS prompts (
        team       text NOT NULL DEFAULT '',
        name       text NOT NULL,
        version    text NOT NULL,
        template   text NOT NULL,
        note       text,
        active     boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (team, name, version)
    );
    CREATE TABLE IF NOT EXISTS eval_runs (
        run_id     text PRIMARY KEY,
        team       text NOT NULL DEFAULT '',
        prompt     text NOT NULL,
        result     jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    ALTER TABLE prompts ADD COLUMN IF NOT EXISTS team text NOT NULL DEFAULT '';
    ALTER TABLE eval_runs ADD COLUMN IF NOT EXISTS team text NOT NULL DEFAULT '';
    CREATE INDEX IF NOT EXISTS eval_runs_team_prompt ON eval_runs (team, prompt, created_at DESC);
    -- A table created before team scoping has PRIMARY KEY (name, version), which
    -- would make two teams collide on the same prompt name. Swap it once.
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
             WHERE t.relname = 'prompts' AND c.conname = 'prompts_team_pkey'
        ) THEN
            ALTER TABLE prompts DROP CONSTRAINT IF EXISTS prompts_pkey;
            ALTER TABLE prompts ADD CONSTRAINT prompts_team_pkey PRIMARY KEY (team, name, version);
        END IF;
    END $$;
    """

    def __init__(self, pool):
        self.pool = pool
        self.ready = False

    async def start(self) -> None:
        if not self.ready:
            await self.pool.execute(self.SCHEMA)
            self.ready = True

    async def put(self, team: str, record: dict) -> None:
        await self.pool.execute(
            """INSERT INTO prompts (team, name, version, template, note) VALUES ($1, $2, $3, $4, $5)
               ON CONFLICT (team, name, version) DO NOTHING""",
            team, record["name"], record["version"], record["template"], record.get("note"),
        )
        exists = await self.pool.fetchval(
            "SELECT 1 FROM prompts WHERE team = $1 AND name = $2 AND active", team, record["name"])
        if not exists:
            await self.pool.execute("UPDATE prompts SET active = (version = $3) WHERE team = $1 AND name = $2",
                                    team, record["name"], record["version"])

    async def get(self, team: str, name: str, version: str | None = None) -> dict | None:
        if version:
            row = await self.pool.fetchrow(
                "SELECT * FROM prompts WHERE team = $1 AND name = $2 AND version = $3", team, name, version)
        else:
            row = await self.pool.fetchrow(
                "SELECT * FROM prompts WHERE team = $1 AND name = $2 AND active", team, name)
        return dict(row) if row else None

    async def versions(self, team: str, name: str) -> list[dict]:
        rows = await self.pool.fetch(
            "SELECT * FROM prompts WHERE team = $1 AND name = $2 ORDER BY version", team, name)
        return [dict(row) for row in rows]

    async def names(self, team: str) -> list[dict]:
        rows = await self.pool.fetch(
            "SELECT name, version, active FROM prompts WHERE team = $1 ORDER BY name, version", team)
        grouped: dict[str, dict] = {}
        for row in rows:
            entry = grouped.setdefault(row["name"], {"name": row["name"], "active": None, "versions": []})
            entry["versions"].append(row["version"])
            if row["active"]:
                entry["active"] = row["version"]
        return list(grouped.values())

    async def set_active(self, team: str, name: str, version: str) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("UPDATE prompts SET active = false WHERE team = $1 AND name = $2", team, name)
                await conn.execute(
                    "UPDATE prompts SET active = true WHERE team = $1 AND name = $2 AND version = $3",
                    team, name, version)

    async def save_run(self, team: str, run: dict) -> None:
        await self.pool.execute(
            "INSERT INTO eval_runs (run_id, team, prompt, result) VALUES ($1, $2, $3, $4::jsonb) "
            "ON CONFLICT (run_id) DO UPDATE SET result = EXCLUDED.result",
            run["run_id"], team, run["prompt"], json.dumps(run))

    async def get_run(self, team: str, run_id: str) -> dict | None:
        row = await self.pool.fetchrow(
            "SELECT result FROM eval_runs WHERE team = $1 AND run_id = $2", team, run_id)
        if row is None:
            return None
        result = row["result"]
        return json.loads(result) if isinstance(result, str) else result

    async def last_run(self, team: str, name: str) -> dict | None:
        row = await self.pool.fetchrow(
            "SELECT result FROM eval_runs WHERE team = $1 AND prompt = $2 ORDER BY created_at DESC LIMIT 1",
            team, name)
        if row is None:
            return None
        result = row["result"]
        return json.loads(result) if isinstance(result, str) else result


async def registry_for(request: Request, store):
    registry = getattr(request.app.state, "prompt_registry", None)
    if registry is None:
        registry = PgRegistry(store.pool) if isinstance(store, PostgresStore) else MemoryRegistry()
        await registry.start()
        request.app.state.prompt_registry = registry
    return registry


def require_hooks() -> None:
    """The whole surface is demo-only, same switch as the rest of /api/eval."""
    if not env.flag("EVAL_HOOKS"):
        raise HTTPException(404, "Not found")


class RunFailed(Exception):
    """A run that cannot finish. In the request path it is an HTTP error; in the
    background it is a failed run with a visible reason."""

    def __init__(self, message: str, status: int = 400, code: str = "invalid_request"):
        super().__init__(message)
        self.status, self.code = status, code


async def perform_run(registry, store, team_id: str, name: str, payload, authorization: str,
                      run_id: str) -> dict:
    """Run every cell of an eval and return the record. Raises RunFailed.

    Used by the synchronous route and by the background runner, so both produce
    exactly the same record and the same numbers.
    """
    results, spent = [], 0
    for version in payload.versions:
        record = await registry.get(team_id, name, version)
        if record is None:
            raise RunFailed(f"Unknown version {version}", 404, "not_found")
        for model in payload.models:
            for case in payload.cases:
                try:
                    prompt_text = render(record["template"], case.input)
                except ValueError as exc:
                    return JSONResponse({"error": {"message": str(exc), "type": "invalid_request",
                                                   "code": "invalid_request"}}, 400)
                body = {"model": model, "max_tokens": payload.max_tokens, "temperature": 0,
                        "messages": [{"role": "user", "content": prompt_text}]}
                tokens_estimate, inr_estimate = estimate_cost(body, pv.max_price())
                res, refusal = await store.admit(key_hash(authorization), tokens_estimate, inr_estimate)
                if res is None:
                    raise RunFailed(f"Budget or rate limit stopped the run: {refusal}",
                                    429, refusal or "request_rejected")
                tokens, provider, text, inr = 0, None, "", 0.0
                started = time.perf_counter()
                try:
                    attempt = await pv.call(body, "cheapest")
                    provider = attempt.name
                    if attempt.payload is not None:
                        tokens = int((attempt.payload.get("usage") or {}).get("total_tokens") or 0)
                        text = ((attempt.payload.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                finally:
                    price = pv.PROVIDERS[provider]["price"] if provider else None
                    await store.settle(res, tokens=tokens, price_per_1k=price)
                latency_ms = round((time.perf_counter() - started) * 1000, 1)
                inr = round(tokens / 1000 * price, 6) if (provider and tokens) else 0.0
                passed, why = score(text, case.check)
                spent += tokens
                results.append({"version": version, "model": model, "input": case.input,
                                "passed": passed, "why": why, "output": text[:500],
                                "provider": provider, "tokens": tokens,
                                "latency_ms": latency_ms, "inr": inr})

    totals = {}
    for row in results:
        entry = totals.setdefault(row["version"], {"passed": 0, "cells": 0, "tokens": 0,
                                                   "inr": 0.0, "latency_ms": 0.0})
        entry["cells"] += 1
        entry["passed"] += 1 if row["passed"] else 0
        entry["tokens"] += row["tokens"]
        entry["inr"] = round(entry["inr"] + row["inr"], 6)
        entry["latency_ms"] = round(entry["latency_ms"] + row["latency_ms"], 1)
    for version, entry in totals.items():
        entry["score"] = round(entry["passed"] / entry["cells"], 4) if entry["cells"] else 0.0
        entry["latency_ms_avg"] = round(entry["latency_ms"] / entry["cells"], 1) if entry["cells"] else 0.0
    ranked = sorted(totals.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
    run = {"run_id": run_id, "prompt": name, "versions": payload.versions,
           "models": payload.models, "cases": len(payload.cases), "cells": results,
           "totals": totals, "winner": ranked[0][0] if ranked else None,
           "tokens": spent,
           "inr": round(sum(row["inr"] for row in results), 6),
           "latency_ms": round(sum(row["latency_ms"] for row in results), 1),
           "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    await registry.save_run(team_id, run)
    return run


# Runs that this process is executing right now. A record on disk that says
# "running" while its id is not in here was interrupted by a restart, and it is
# reported as failed rather than left looking busy forever.
ACTIVE_RUNS: dict[str, str] = {}


def build_router(get_store) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_hooks)])

    async def auth(request: Request):
        store = await get_store(request)
        team_id = key_hash(request.headers.get("authorization", ""))
        team = await store.team(team_id)
        return store, team, team_id

    @router.post("/api/eval/prompts")
    async def register(request: Request, payload: PromptVersion, authorization: str = Header("")):
        store, team, team_id = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        try:
            render(payload.template, "x")
        except ValueError as exc:
            return JSONResponse({"error": {"message": str(exc), "type": "invalid_request",
                                           "code": "invalid_request"}}, 400)
        registry = await registry_for(request, store)
        await registry.put(team_id, payload.model_dump())
        stored = await registry.get(team_id, payload.name, payload.version)
        return {"name": payload.name, "version": payload.version, "active": stored["active"]}

    @router.get("/api/eval/prompts")
    async def list_prompts(request: Request, authorization: str = Header("")):
        store, team, team_id = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        return {"prompts": await (await registry_for(request, store)).names(team_id)}

    @router.get("/api/eval/prompts/{name}")
    async def read_prompt(request: Request, name: str, version: str | None = None, authorization: str = Header("")):
        store, team, team_id = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        record = await (await registry_for(request, store)).get(team_id, name, version)
        if record is None:
            return JSONResponse({"error": {"message": "Unknown prompt", "type": "not_found",
                                           "code": "not_found"}}, 404)
        return record

    @router.post("/api/eval/prompts/{name}/evals")
    async def run_eval(request: Request, name: str, payload: EvalRun, authorization: str = Header("")):
        store, team, team_id = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        registry = await registry_for(request, store)
        calls = len(payload.versions) * len(payload.models) * len(payload.cases)
        if calls == 0:
            return JSONResponse({"error": {"message": "Nothing to run", "type": "invalid_request",
                                           "code": "invalid_request"}}, 400)
        if calls > MAX_CALLS_PER_RUN:
            return JSONResponse({"error": {"message": f"{calls} calls exceeds the {MAX_CALLS_PER_RUN} per run limit",
                                           "type": "invalid_request", "code": "invalid_request"}}, 400)

        try:
            run = await perform_run(registry, store, team_id, name, payload, authorization, uuid.uuid4().hex)
        except RunFailed as exc:
            return JSONResponse({"error": {"message": str(exc), "type": exc.code, "code": exc.code}},
                                exc.status)
        return run

    @router.post("/api/eval/run")
    async def start_run(request: Request, payload: RunRequest, authorization: str = Header("")):
        """Queue an eval and return at once. The work happens off this request."""
        store, team, team_id = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        registry = await registry_for(request, store)
        calls = len(payload.versions) * len(payload.models) * len(payload.cases)
        if calls == 0:
            return JSONResponse({"error": {"message": "Nothing to run", "type": "invalid_request",
                                           "code": "invalid_request"}}, 400)
        if calls > MAX_CALLS_PER_RUN:
            return JSONResponse({"error": {"message": f"{calls} calls exceeds the {MAX_CALLS_PER_RUN} per run limit",
                                           "type": "invalid_request", "code": "invalid_request"}}, 400)
        for version in payload.versions:
            if await registry.get(team_id, payload.prompt, version) is None:
                return JSONResponse({"error": {"message": f"Unknown version {version}", "type": "not_found",
                                               "code": "not_found"}}, 404)

        run_id = uuid.uuid4().hex
        record = {"run_id": run_id, "prompt": payload.prompt, "status": "queued", "cells": [],
                  "totals": {}, "winner": None, "tokens": 0, "inr": 0.0, "latency_ms": 0.0,
                  "versions": payload.versions, "models": payload.models, "cases": len(payload.cases),
                  "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        await registry.save_run(team_id, record)
        ACTIVE_RUNS[run_id] = team_id

        async def worker() -> None:
            running = {**record, "status": "running",
                       "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            await registry.save_run(team_id, running)
            try:
                done = await perform_run(registry, store, team_id, payload.prompt, payload, authorization, run_id)
                done["status"] = "done"
                await registry.save_run(team_id, done)
            except RunFailed as exc:
                await registry.save_run(team_id, {**running, "status": "failed", "error": str(exc),
                                                  "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            except Exception as exc:  # a crash in a background task must not vanish
                await registry.save_run(team_id, {**running, "status": "failed",
                                                  "error": f"{type(exc).__name__}: {exc}"[:300],
                                                  "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            finally:
                ACTIVE_RUNS.pop(run_id, None)

        asyncio.create_task(worker())
        return {"run_id": run_id, "status": "queued", "poll": f"/api/eval/run/{run_id}"}

    @router.get("/api/eval/run/{run_id}")
    async def run_status(request: Request, run_id: str, authorization: str = Header("")):
        store, team, team_id = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        registry = await registry_for(request, store)
        record = await registry.get_run(team_id, run_id)
        if record is None:
            return JSONResponse({"error": {"message": "Unknown run", "type": "not_found",
                                           "code": "not_found"}}, 404)
        if record.get("status") in ("queued", "running") and run_id not in ACTIVE_RUNS:
            record = {**record, "status": "failed",
                      "error": "interrupted: the process restarted before this run finished"}
        return record

    @router.post("/api/eval/prompts/{name}/promote")
    async def promote(request: Request, name: str, payload: Promote, authorization: str = Header("")):
        store, team, team_id = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        registry = await registry_for(request, store)
        target = await registry.get(team_id, name, payload.version)
        if target is None:
            return JSONResponse({"error": {"message": "Unknown version", "type": "not_found",
                                           "code": "not_found"}}, 404)
        active = await registry.get(team_id, name)
        evidence = None
        if not payload.force:
            run = await registry.last_run(team_id, name)
            if run is None:
                return JSONResponse({"error": {"message": "No eval has been run for this prompt; run one, or force",
                                               "type": "no_evidence", "code": "no_evidence"}}, 409)
            totals = run["totals"]
            if payload.version not in totals or (active and active["version"] not in totals):
                return JSONResponse({"error": {"message": "The last run did not compare this version with the active one",
                                               "type": "no_evidence", "code": "no_evidence"}}, 409)
            if active and totals[payload.version]["score"] < totals[active["version"]]["score"]:
                return JSONResponse({"error": {"message":
                                               f"{payload.version} scored {totals[payload.version]['score']} against "
                                               f"{active['version']} at {totals[active['version']]['score']}",
                                               "type": "not_better", "code": "not_better"}}, 409)
            evidence = run["run_id"]
        await registry.set_active(team_id, name, payload.version)
        return {"name": name, "active": payload.version, "forced": payload.force, "evidence_run": evidence}

    return router
