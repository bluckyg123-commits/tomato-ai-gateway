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
