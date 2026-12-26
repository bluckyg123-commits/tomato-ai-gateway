"""The control plane: a page that does the four things a control plane must do.

It is a page, not a second security model: every action goes to the same gated
route a curl would, and these tests check the gate from the outside.
"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import providers as pv
from app.main import create_app
from app.store import MemoryStore

KEY = "control-test-key"


class Stub(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "paris"}}],
                                        "usage": {"total_tokens": 5}})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("EVAL_HOOKS", "true")
    monkeypatch.setenv("ADMIN_KEY", KEY)
    monkeypatch.delenv("REDIS_URL", raising=False)
    for name in pv.PROVIDERS:
        monkeypatch.setitem(pv.PROVIDERS[name], "base_url", f"http://{name}")
        monkeypatch.setitem(pv.PROVIDERS[name], "model", name)
        monkeypatch.setitem(pv.PROVIDERS[name], "api_key", "test-key")
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())
    monkeypatch.setattr(pv, "client", httpx.AsyncClient(transport=Stub()))
    return TestClient(create_app(MemoryStore(1.0)))


def test_the_control_page_opens_without_a_key_and_holds_nothing(client):
    r = client.get("/api/eval/control")
    assert r.status_code == 200
    assert "control" in r.text
    # the page is a form; the data behind it is not in the HTML
    import re
    assert not re.search(r"tm-[A-Za-z0-9_-]{10,}", r.text)


def test_creating_a_team_shows_its_key_once(client):
    created = client.post("/api/eval/team", json={"rpm": 30, "budget_inr": 50, "policy": "fastest"},
                          headers={"X-Admin-Key": KEY})
    assert created.status_code == 200
    key = created.json()["api_key"]
    assert key.startswith("tm-")

    listed = client.get("/api/eval/teams", headers={"X-Admin-Key": KEY})
    assert listed.status_code == 200
    teams = listed.json()["teams"]
    assert len(teams) == 1
    assert teams[0]["policy"] == "fastest" and teams[0]["budget_inr"] == 50
    # the listing carries a shortened hash, never the key itself
    assert len(teams[0]["id"]) == 12
    assert key not in listed.text


def test_the_budget_can_be_changed_and_the_change_shows_up(client):
    client.post("/api/eval/team", json={"budget_inr": 50}, headers={"X-Admin-Key": KEY})
    team_id = client.get("/api/eval/teams", headers={"X-Admin-Key": KEY}).json()["teams"][0]["id"]

    changed = client.post(f"/api/eval/teams/{team_id}/budget", json={"budget_inr": 12.5},
                          headers={"X-Admin-Key": KEY})
    assert changed.status_code == 200, changed.text
    assert changed.json()["budget_inr"] == 12.5
    again = client.get("/api/eval/teams", headers={"X-Admin-Key": KEY}).json()["teams"][0]
    assert again["budget_inr"] == 12.5


def test_a_bad_budget_is_refused(client):
    client.post("/api/eval/team", json={"budget_inr": 50}, headers={"X-Admin-Key": KEY})
    team_id = client.get("/api/eval/teams", headers={"X-Admin-Key": KEY}).json()["teams"][0]["id"]
    assert client.post(f"/api/eval/teams/{team_id}/budget", json={"budget_inr": -1},
                       headers={"X-Admin-Key": KEY}).status_code == 400
    assert client.post(f"/api/eval/teams/{team_id}/budget", json={"budget_inr": "lots"},
                       headers={"X-Admin-Key": KEY}).status_code == 400
    assert client.post("/api/eval/teams/nosuchteam/budget", json={"budget_inr": 5},
                       headers={"X-Admin-Key": KEY}).status_code == 404


def test_the_ui_is_not_a_second_security_model(client):
    """Everything the page can do needs the key, exactly as a curl would."""
    assert client.get("/api/eval/teams").status_code == 401
    assert client.post("/api/eval/teams/abcdef012345/budget", json={"budget_inr": 5}).status_code == 401
    assert client.post("/api/eval/team", json={"budget_inr": 5}).status_code == 401
    # and a wrong key is refused just as hard
    assert client.get("/api/eval/teams", headers={"X-Admin-Key": "nope"}).status_code == 401


def test_registering_a_prompt_and_starting_a_run_from_the_page(client):
    key = client.post("/api/eval/team", json={"budget_inr": 100},
                      headers={"X-Admin-Key": KEY}).json()["api_key"]
    auth = {"Authorization": "Bearer " + key, "X-Admin-Key": KEY}

    registered = client.post("/api/eval/prompts",
                             json={"name": "geo", "version": "v1", "template": "GOOD {input}"},
                             headers=auth)
    assert registered.status_code == 200, registered.text
    listed = client.get("/api/eval/prompts", headers=auth)
    assert listed.status_code == 200
    assert "geo" in listed.text

    started = client.post("/api/eval/run", headers=auth,
                          json={"prompt": "geo", "versions": ["v1"], "models": ["groq"],
                                "cases": [{"input": "capital of France?",
                                           "check": {"type": "contains", "value": "paris"}}]})
    assert started.status_code == 200, started.text
    run_id = started.json()["run_id"]
    assert client.get(f"/api/eval/run/{run_id}", headers=auth).status_code == 200
