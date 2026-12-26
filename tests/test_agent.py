import asyncio
from app import agent

def test_eligibility():
    assert agent.check_refund_eligibility("TM1001")["eligible"]
    assert not agent.check_refund_eligibility("TM1002")["eligible"]
    assert not agent.check_refund_eligibility("TM1003")["eligible"]
    assert "error" in agent.check_refund_eligibility("nope")

class FakeRequest:
    """Just enough of a Request for the route: an origin and an app state."""

    class _State:
        store = None
        agent_key = None

    def __init__(self):
        self.app = type("App", (), {"state": self._State()})()
        self.base_url = "http://gateway.test/"


def test_tool_loop(monkeypatch):
    replies = iter([
        {"role": "assistant", "tool_calls": [{"id": "1", "type": "function", "function": {
            "name": "check_refund_eligibility", "arguments": '{"order_id":"TM1001"}'}}]},
        {"role": "assistant", "content": "Eligible"}])
    calls = []

    async def fake(messages, base_url, api_key):
        calls.append((base_url, api_key))
        return next(replies)

    monkeypatch.setattr(agent, "gateway", fake)
    out = asyncio.run(agent.refund(agent.Ask(message="refund TM1001"), FakeRequest()))
    assert out == {"reply": "Eligible", "tools_used": ["check_refund_eligibility"]}
    # it calls its own origin, and it calls with a team key it made for itself
    assert calls[0][0] == "http://gateway.test"
    assert calls[0][1].startswith("tm-")


def test_the_route_calls_its_own_origin_with_a_key_it_made(monkeypatch):
    """On a deployment nothing is configured: the agent must still work.

    The old code called localhost:8000 with an empty bearer token, which is why
    the live refund route answered 502 "Gateway request failed".
    """
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.store import MemoryStore

    seen = {}

    async def fake(messages, base_url, api_key):
        seen["base"], seen["key"] = base_url, api_key
        return {"role": "assistant", "content": "Order TM1002 is older than 7 days, so it is not eligible."}

    monkeypatch.setattr(agent, "gateway", fake)
    client = TestClient(create_app(MemoryStore(1.0)))
    r = client.post("/api/agent/refund", json={"message": "refund TM1002"})
    assert r.status_code == 200, r.text
    assert "not eligible" in r.json()["reply"]
    assert seen["base"] == "http://testserver"  # its own origin, not localhost:8000
    assert seen["key"].startswith("tm-")
