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
import json
import os
import re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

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
    def __init__(self):
        self.prompts: dict[tuple[str, str], dict] = {}
        self.active: dict[str, str] = {}
        self.runs: dict[str, dict] = {}

    async def start(self) -> None:
        pass

    async def put(self, record: dict) -> None:
        key = (record["name"], record["version"])
        self.prompts.setdefault(key, record)
        self.active.setdefault(record["name"], record["version"])

    async def get(self, name: str, version: str | None = None) -> dict | None:
        version = version or self.active.get(name)
        record = self.prompts.get((name, version)) if version else None
        if record is None:
            return None
        return {**record, "active": self.active.get(name) == record["version"]}

    async def versions(self, name: str) -> list[dict]:
        return [row for (n, _v), row in sorted(self.prompts.items()) if n == name]

    async def names(self) -> list[dict]:
        out = []
        for name in sorted({n for (n, _v) in self.prompts}):
            out.append({"name": name, "active": self.active.get(name),
                        "versions": [row["version"] for row in await self.versions(name)]})
        return out

    async def set_active(self, name: str, version: str) -> None:
        self.active[name] = version

    async def save_run(self, run: dict) -> None:
        self.runs[run["run_id"]] = run

    async def last_run(self, name: str) -> dict | None:
        runs = [r for r in self.runs.values() if r["prompt"] == name]
        return runs[-1] if runs else None


class PgRegistry:
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS prompts (
        name       text NOT NULL,
        version    text NOT NULL,
        template   text NOT NULL,
        note       text,
        active     boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (name, version)
    );
    CREATE TABLE IF NOT EXISTS eval_runs (
        run_id     text PRIMARY KEY,
        prompt     text NOT NULL,
        result     jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    """

    def __init__(self, pool):
        self.pool = pool
        self.ready = False

    async def start(self) -> None:
        if not self.ready:
            await self.pool.execute(self.SCHEMA)
            self.ready = True

    async def put(self, record: dict) -> None:
        await self.pool.execute(
            """INSERT INTO prompts (name, version, template, note) VALUES ($1, $2, $3, $4)
               ON CONFLICT (name, version) DO NOTHING""",
            record["name"], record["version"], record["template"], record.get("note"),
        )
        exists = await self.pool.fetchval("SELECT 1 FROM prompts WHERE name = $1 AND active", record["name"])
        if not exists:
            await self.pool.execute("UPDATE prompts SET active = (version = $2) WHERE name = $1",
                                    record["name"], record["version"])

    async def get(self, name: str, version: str | None = None) -> dict | None:
        if version:
            row = await self.pool.fetchrow("SELECT * FROM prompts WHERE name = $1 AND version = $2", name, version)
        else:
            row = await self.pool.fetchrow("SELECT * FROM prompts WHERE name = $1 AND active", name)
        return dict(row) if row else None

    async def versions(self, name: str) -> list[dict]:
        rows = await self.pool.fetch("SELECT * FROM prompts WHERE name = $1 ORDER BY version", name)
        return [dict(row) for row in rows]

    async def names(self) -> list[dict]:
        rows = await self.pool.fetch("SELECT name, version, active FROM prompts ORDER BY name, version")
        grouped: dict[str, dict] = {}
        for row in rows:
            entry = grouped.setdefault(row["name"], {"name": row["name"], "active": None, "versions": []})
            entry["versions"].append(row["version"])
            if row["active"]:
                entry["active"] = row["version"]
        return list(grouped.values())

    async def set_active(self, name: str, version: str) -> None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("UPDATE prompts SET active = false WHERE name = $1", name)
                await conn.execute("UPDATE prompts SET active = true WHERE name = $1 AND version = $2", name, version)

    async def save_run(self, run: dict) -> None:
        await self.pool.execute("INSERT INTO eval_runs (run_id, prompt, result) VALUES ($1, $2, $3::jsonb)",
                                run["run_id"], run["prompt"], json.dumps(run))

    async def last_run(self, name: str) -> dict | None:
        row = await self.pool.fetchrow(
            "SELECT result FROM eval_runs WHERE prompt = $1 ORDER BY created_at DESC LIMIT 1", name)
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
    if os.getenv("EVAL_HOOKS") != "true":
        raise HTTPException(404, "Not found")


def build_router(get_store) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_hooks)])

    async def auth(request: Request):
        store = await get_store(request)
        team = await store.team(key_hash(request.headers.get("authorization", "")))
        return store, team

    @router.post("/api/eval/prompts")
    async def register(request: Request, payload: PromptVersion, authorization: str = Header("")):
        store, team = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        try:
            render(payload.template, "x")
        except ValueError as exc:
            return JSONResponse({"error": {"message": str(exc), "type": "invalid_request",
                                           "code": "invalid_request"}}, 400)
        registry = await registry_for(request, store)
        await registry.put(payload.model_dump())
        stored = await registry.get(payload.name, payload.version)
        return {"name": payload.name, "version": payload.version, "active": stored["active"]}

    @router.get("/api/eval/prompts")
    async def list_prompts(request: Request, authorization: str = Header("")):
        store, team = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        return {"prompts": await (await registry_for(request, store)).names()}

    @router.get("/api/eval/prompts/{name}")
    async def read_prompt(request: Request, name: str, version: str | None = None, authorization: str = Header("")):
        store, team = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        record = await (await registry_for(request, store)).get(name, version)
        if record is None:
            return JSONResponse({"error": {"message": "Unknown prompt", "type": "not_found",
                                           "code": "not_found"}}, 404)
        return record

    @router.post("/api/eval/prompts/{name}/evals")
    async def run_eval(request: Request, name: str, payload: EvalRun, authorization: str = Header("")):
        store, team = await auth(request)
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

        results, spent = [], 0
        for version in payload.versions:
            record = await registry.get(name, version)
            if record is None:
                return JSONResponse({"error": {"message": f"Unknown version {version}", "type": "not_found",
                                               "code": "not_found"}}, 404)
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
                        return JSONResponse({"error": {"message": f"Budget or rate limit stopped the run: {refusal}",
                                                       "type": refusal or "request_rejected",
                                                       "code": refusal or "request_rejected"}}, 429)
                    tokens, provider, text = 0, None, ""
                    try:
                        attempt = await pv.call(body, "cheapest")
                        provider = attempt.name
                        if attempt.payload is not None:
                            tokens = int((attempt.payload.get("usage") or {}).get("total_tokens") or 0)
                            text = ((attempt.payload.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                    finally:
                        price = pv.PROVIDERS[provider]["price"] if provider else None
                        await store.settle(res, tokens=tokens, price_per_1k=price)
                    passed, why = score(text, case.check)
                    spent += tokens
                    results.append({"version": version, "model": model, "input": case.input,
                                    "passed": passed, "why": why, "output": text[:500],
                                    "provider": provider, "tokens": tokens})

        totals = {}
        for row in results:
            entry = totals.setdefault(row["version"], {"passed": 0, "cells": 0})
            entry["cells"] += 1
            entry["passed"] += 1 if row["passed"] else 0
        for version, entry in totals.items():
            entry["score"] = round(entry["passed"] / entry["cells"], 4) if entry["cells"] else 0.0
        ranked = sorted(totals.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
        run = {"run_id": uuid.uuid4().hex, "prompt": name, "versions": payload.versions,
               "models": payload.models, "cases": len(payload.cases), "cells": results,
               "totals": totals, "winner": ranked[0][0] if ranked else None,
               "tokens": spent, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        await registry.save_run(run)
        return run

    @router.post("/api/eval/prompts/{name}/promote")
    async def promote(request: Request, name: str, payload: Promote, authorization: str = Header("")):
        store, team = await auth(request)
        if team is None:
            return JSONResponse({"error": {"message": "Invalid API key", "type": "invalid_api_key",
                                           "code": "invalid_api_key"}}, 401)
        registry = await registry_for(request, store)
        target = await registry.get(name, payload.version)
        if target is None:
            return JSONResponse({"error": {"message": "Unknown version", "type": "not_found",
                                           "code": "not_found"}}, 404)
        active = await registry.get(name)
        evidence = None
        if not payload.force:
            run = await registry.last_run(name)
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
        await registry.set_active(name, payload.version)
        return {"name": name, "active": payload.version, "forced": payload.force, "evidence_run": evidence}

    return router
