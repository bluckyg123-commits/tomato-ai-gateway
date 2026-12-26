"""Refund agent. Every LLM call goes through the gateway over HTTP."""
import json, os, sqlite3
import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

db = sqlite3.connect(":memory:", check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("CREATE TABLE orders(id TEXT PRIMARY KEY, item TEXT, amount_inr REAL, status TEXT, days_ago INT, refunded INT)")
db.executemany("INSERT INTO orders VALUES(?,?,?,?,?,?)", [
    ("TM1001", "Paneer biryani", 320, "delivered", 1, 0),
    ("TM1002", "Margherita pizza", 450, "delivered", 12, 0),
    ("TM1003", "Masala dosa", 180, "cancelled", 2, 1),
])

def get_order(order_id):
    row = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    return dict(row) if row else {"error": "order not found"}

def check_refund_eligibility(order_id):
    o = get_order(order_id)
    if "error" in o:
        return o
    if o["refunded"]:
        return {"eligible": False, "reason": "already refunded"}
    if o["days_ago"] > 7:
        return {"eligible": False, "reason": "older than 7 days"}
    return {"eligible": True, "amount_inr": o["amount_inr"]}

TOOLS = {f.__name__: f for f in (get_order, check_refund_eligibility)}
SPECS = [{"type": "function", "function": {"name": n, "parameters": {
    "type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}} for n in TOOLS]
SYSTEM = ("You resolve Tomato refund requests. Look up the order and check eligibility with the tools. "
          "Never invent order data. You cannot issue refunds; only say whether the order is eligible.")

async def gateway(messages):
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post(os.getenv("GATEWAY_URL", "http://localhost:8000") + "/v1/chat/completions",
            headers={"Authorization": "Bearer " + os.getenv("AGENT_API_KEY", "")},
            json={"model": "auto", "messages": messages, "tools": SPECS})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]

class Ask(BaseModel):
    message: str

router = APIRouter()

@router.post("/api/agent/refund")
async def refund(ask: Ask):
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": ask.message}]
    used = []
    try:
        for _ in range(5):
            reply = await gateway(messages)
            messages.append(reply)
            if not reply.get("tool_calls"):
                return {"reply": reply.get("content"), "tools_used": used}
            for call in reply["tool_calls"]:
                name = call["function"]["name"]
                try:
                    result = TOOLS[name](**json.loads(call["function"]["arguments"]))
                except (KeyError, TypeError, ValueError):
                    result = {"error": "invalid tool call"}
                used.append(name)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)})
    except httpx.HTTPError:
        raise HTTPException(502, "Gateway request failed")
    raise HTTPException(502, "Agent did not finish")
