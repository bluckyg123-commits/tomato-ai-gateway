import asyncio
from app import agent

def test_eligibility():
    assert agent.check_refund_eligibility("TM1001")["eligible"]
    assert not agent.check_refund_eligibility("TM1002")["eligible"]
    assert not agent.check_refund_eligibility("TM1003")["eligible"]
    assert "error" in agent.check_refund_eligibility("nope")

def test_tool_loop(monkeypatch):
    replies = iter([
        {"role": "assistant", "tool_calls": [{"id": "1", "type": "function", "function": {
            "name": "check_refund_eligibility", "arguments": '{"order_id":"TM1001"}'}}]},
        {"role": "assistant", "content": "Eligible"}])
    async def fake(messages):
        return next(replies)
    monkeypatch.setattr(agent, "gateway", fake)
    out = asyncio.run(agent.refund(agent.Ask(message="refund TM1001")))
    assert out == {"reply": "Eligible", "tools_used": ["check_refund_eligibility"]}
