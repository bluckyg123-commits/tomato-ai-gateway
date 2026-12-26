"""M6: the registry, the eval grid, and the promotion rule."""
import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import providers as pv
from app.main import create_app
from app.prompts import render, score
from app.store import MemoryStore


class Stub(httpx.AsyncBaseTransport):
    """A good prompt gets the right capital, a lazy one gets London."""

    async def handle_async_request(self, request):
        body = json.loads(request.content or b"{}")
        text = " ".join(str(m.get("content", "")) for m in body.get("messages") or [])
        answer = ("paris" if "France" in text else "lima") if "GOOD" in text else "london"
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}],
                                        "usage": {"total_tokens": 20}})


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("EVAL_HOOKS", "true")
    monkeypatch.delenv("REDIS_URL", raising=False)
    for price, name in enumerate(pv.PROVIDERS, 1):
        for k, v in {"base_url": f"http://{name}", "model": name, "price": float(price)}.items():
            monkeypatch.setitem(pv.PROVIDERS[name], k, v)
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())
    monkeypatch.setattr(pv, "client", httpx.AsyncClient(transport=Stub()))
    store = MemoryStore(1.0)
    client = TestClient(create_app(store))
    key = client.post("/api/eval/team", json={"budget_inr": 500}).json()["api_key"]
    client.headers["Authorization"] = "Bearer " + key
    return client, store, hashlib.sha256(key.encode()).hexdigest()


def register(client, version, template):
    return client.post("/api/eval/prompts", json={"name": "geo", "version": version, "template": template})


def run_eval(client, versions=("v1", "v2"), models=("groq", "gemini"), cases=None):
    cases = cases or [{"input": "capital of France?", "check": {"type": "contains", "value": "paris"}},
                      {"input": "capital of Peru?", "check": {"type": "contains", "value": "lima"}}]
    return client.post("/api/eval/prompts/geo/evals", json={"versions": list(versions), "models": list(models),
                                                            "cases": cases})


def test_score_checks():
    assert score("the capital is paris", {"type": "contains", "value": "paris"})[0]
    assert not score("london", {"type": "contains", "value": "paris"})[0]
    assert score("  paris ", {"type": "equals", "value": "paris"})[0]
    assert score("paris, france", {"type": "regex", "value": r"^paris"})[0]
    assert score('{"a": 1}', {"type": "json_has_keys", "value": ["a"]})[0]
    assert not score('{"a": 1}', {"type": "json_has_keys", "value": ["b"]})[0]
    assert not score("not json", {"type": "json_has_keys", "value": ["a"]})[0]
    assert not score("anything", {"type": "nonsense"})[0]


def test_render_fills_input_and_rejects_other_placeholders():
    assert render("Q: {input}", "hi") == "Q: hi"
    with pytest.raises(ValueError):
        render("Q: {question}", "hi")


def test_register_and_read(app):
    client, _, _ = app
    assert register(client, "v1", "Answer: {input}").status_code == 200
    listed = client.get("/api/eval/prompts").json()["prompts"]
    assert listed == [{"name": "geo", "active": "v1", "versions": ["v1"]}]
    assert client.get("/api/eval/prompts/geo").json()["template"] == "Answer: {input}"
    assert client.get("/api/eval/prompts/nope").status_code == 404


def test_a_bad_template_is_refused(app):
    client, _, _ = app
    r = client.post("/api/eval/prompts", json={"name": "geo", "version": "bad", "template": "Q: {question}"})
    assert r.status_code == 400


def test_eval_grid_runs_every_cell_and_picks_a_winner(app):
    client, store, key = app
    register(client, "v1", "Answer briefly: {input}")
    register(client, "v2", "GOOD answer briefly: {input}")
    r = run_eval(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["cells"]) == 8                      # 2 versions x 2 models x 2 cases
    assert body["totals"]["v2"]["score"] == 1.0
    assert body["totals"]["v1"]["score"] == 0.0
    assert body["winner"] == "v2"
    assert body["tokens"] == 160                        # 8 calls x 20 tokens
    assert store._teams[key]["spent_tokens"] == 160     # and the team was charged


def test_a_run_bigger_than_the_cap_is_refused(app):
    client, _, _ = app
    register(client, "v1", "Answer: {input}")
    cases = [{"input": f"q{i}", "check": {"type": "contains", "value": "x"}} for i in range(30)]
    r = run_eval(client, versions=("v1",), models=("groq", "gemini"), cases=cases)
    assert r.status_code == 400
    assert "exceeds" in r.json()["error"]["message"]


def test_promotion_needs_evidence(app):
    client, _, _ = app
    register(client, "v1", "Answer: {input}")
    register(client, "v2", "GOOD answer: {input}")
    r = client.post("/api/eval/prompts/geo/promote", json={"version": "v2"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "no_evidence"


def test_a_worse_version_cannot_be_promoted(app):
    client, _, _ = app
    register(client, "v1", "GOOD answer: {input}")
    register(client, "v2", "Answer: {input}")
    run_eval(client)
    r = client.post("/api/eval/prompts/geo/promote", json={"version": "v2"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "not_better"


def test_a_better_version_is_promoted_with_evidence(app):
    client, _, _ = app
    register(client, "v1", "Answer: {input}")
    register(client, "v2", "GOOD answer: {input}")
    run = run_eval(client).json()
    r = client.post("/api/eval/prompts/geo/promote", json={"version": "v2"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["active"] == "v2"
    assert body["evidence_run"] == run["run_id"]
    assert client.get("/api/eval/prompts/geo").json()["version"] == "v2"


def test_force_skips_the_evidence_and_says_so(app):
    client, _, _ = app
    register(client, "v1", "Answer: {input}")
    register(client, "v2", "Answer: {input}")
    r = client.post("/api/eval/prompts/geo/promote", json={"version": "v2", "force": True})
    assert r.status_code == 200
    assert r.json()["forced"] is True and r.json()["evidence_run"] is None


def test_unknown_version_in_a_run_is_a_404(app):
    client, _, _ = app
    register(client, "v1", "Answer: {input}")
    assert run_eval(client, versions=("v1", "nope")).status_code == 404


def test_the_surface_is_off_without_the_flag(monkeypatch):
    monkeypatch.delenv("EVAL_HOOKS", raising=False)
    client = TestClient(create_app(MemoryStore(1.0)))
    assert client.get("/api/eval/prompts").status_code == 404


# --- prompts belong to the team that made them ----------------------------

def other_team(client):
    r = client.post("/api/eval/team", json={"budget_inr": 500}, headers={"Authorization": ""})
    return {"Authorization": "Bearer " + r.json()["api_key"]}


def test_a_second_team_cannot_see_or_touch_the_first_teams_prompts(app):
    client, _, _ = app
    register(client, "v1", "Answer: {input}")
    b = other_team(client)

    # listing: B sees nothing, A still sees its own
    assert client.get("/api/eval/prompts", headers=b).json()["prompts"] == []
    assert [p["name"] for p in client.get("/api/eval/prompts").json()["prompts"]] == ["geo"]

    # reading another team's prompt is a 404, not a peek
    assert client.get("/api/eval/prompts/geo", headers=b).status_code == 404

    # running an eval against it is a 404
    r = client.post("/api/eval/prompts/geo/evals", headers=b,
                    json={"versions": ["v1"], "models": ["groq"], "cases": [
                        {"input": "x", "check": {"type": "contains", "value": "y"}}]})
    assert r.status_code == 404

    # promoting it is a 404 too
    assert client.post("/api/eval/prompts/geo/promote", headers=b, json={"version": "v1"}).status_code == 404


def test_two_teams_can_use_the_same_prompt_name_independently(app):
    client, _, _ = app
    register(client, "v1", "A says {input}")
    b = other_team(client)
    r = client.post("/api/eval/prompts", headers=b, json={"name": "geo", "version": "v1", "template": "B says {input}"})
    assert r.status_code == 200, r.text
    assert client.get("/api/eval/prompts/geo").json()["template"] == "A says {input}"
    assert client.get("/api/eval/prompts/geo", headers=b).json()["template"] == "B says {input}"


def test_evidence_for_a_promotion_is_the_team_s_own(app):
    """A run by team A is not evidence for team B's promotion."""
    client, _, _ = app
    register(client, "v1", "Answer: {input}")
    register(client, "v2", "GOOD answer: {input}")
    run_eval(client)
    b = other_team(client)
    client.post("/api/eval/prompts", headers=b, json={"name": "geo", "version": "v1", "template": "x {input}"})
    client.post("/api/eval/prompts", headers=b, json={"name": "geo", "version": "v2", "template": "y {input}"})
    r = client.post("/api/eval/prompts/geo/promote", headers=b, json={"version": "v2"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "no_evidence"


PG = __import__("os").getenv("TEST_PG_DSN")


@pytest.mark.skipif(not PG, reason="TEST_PG_DSN not set")
def test_team_scoping_holds_in_postgres(monkeypatch):
    """The SQL filters are the part a memory test cannot prove."""
    import asyncpg

    from app.prompts import PgRegistry

    async def run():
        pool = await asyncpg.create_pool(PG, min_size=1, max_size=2)
        try:
            await pool.execute("DROP TABLE IF EXISTS prompts")
            await pool.execute("DROP TABLE IF EXISTS eval_runs")
            registry = PgRegistry(pool)
            await registry.start()
            await registry.put("team-a", {"name": "geo", "version": "v1", "template": "A {input}", "note": None})
            await registry.put("team-b", {"name": "geo", "version": "v1", "template": "B {input}", "note": None})
            assert (await registry.get("team-a", "geo"))["template"] == "A {input}"
            assert (await registry.get("team-b", "geo"))["template"] == "B {input}"
            assert await registry.get("team-c", "geo") is None
            assert [p["name"] for p in await registry.names("team-c")] == []
            await registry.save_run("team-a", {"run_id": "r1", "prompt": "geo", "totals": {}})
            assert await registry.last_run("team-b", "geo") is None
            assert (await registry.last_run("team-a", "geo"))["run_id"] == "r1"
            await registry.set_active("team-b", "geo", "v1")
            assert (await registry.get("team-a", "geo"))["active"] is True
            # a table made before scoping is migrated, not left half-working
            assert await pool.fetchval(
                "SELECT 1 FROM pg_constraint WHERE conname = 'prompts_team_pkey'") == 1
        finally:
            await pool.close()

    asyncio_run(run())


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


def test_eval_cells_carry_latency_and_cost(app):
    """Every cell has a latency and an INR cost, and the run totals add up."""
    client, _, _ = app
    register(client, "v1", "Answer: {input}")
    run = run_eval(client, versions=("v1",), models=("groq",)).json()
    price = pv.PROVIDERS["groq"]["price"]
    assert len(run["cells"]) == 2
    for cell in run["cells"]:
        assert cell["latency_ms"] >= 0
        assert cell["inr"] == pytest.approx(20 / 1000 * price)   # the stub reports 20 tokens
    assert run["inr"] == pytest.approx(sum(c["inr"] for c in run["cells"]))
    assert run["latency_ms"] == pytest.approx(sum(c["latency_ms"] for c in run["cells"]), rel=0.01)
    totals = run["totals"]["v1"]
    assert totals["inr"] == pytest.approx(run["inr"])
    assert totals["tokens"] == 40
    assert totals["latency_ms_avg"] >= 0
