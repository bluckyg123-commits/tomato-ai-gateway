"""Refund agent. Every LLM call goes through the gateway over HTTP."""
import hashlib, json, os, secrets, sqlite3
import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from . import env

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

async def gateway(messages, base_url: str, api_key: str):
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post(base_url.rstrip("/") + "/v1/chat/completions",
            headers={"Authorization": "Bearer " + api_key},
            json={"model": "auto", "messages": messages, "tools": SPECS})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]


def gateway_base(request) -> str:
    """Where the agent should call. Its own origin unless told otherwise.

    The old default was localhost:8000, which is right on a laptop and wrong on
    any deployment: the agent answered 502 "Gateway request failed" on the live
    service because it was calling a port nothing listens on. The request knows
    its own origin, so that is the default now.
    """
    return env.read("GATEWAY_URL") or str(request.base_url).rstrip("/")


async def store_for(request):
    """The store this process is using, the same one the chat route uses."""
    store = getattr(request.app.state, "store", None)
    if store is None:
        from .main import build_store
        from . import providers as pv

        store = request.app.state.store = build_store(pv.max_price())
        await store.start()
    return store


async def team_key(request, store) -> str:
    """The team the agent calls as.

    A team key is needed to call the gateway, so without AGENT_API_KEY the agent
    registers one for itself, once per process, with a small budget. That makes
    the route work on a deployment that sets nothing, and an operator who wants
    the agent on a team of its own can set AGENT_API_KEY and get exactly that.
    """
    configured = env.read("AGENT_API_KEY")
    if configured:
        return configured
    existing = getattr(request.app.state, "agent_key", None)
    if existing:
        return existing
    key = "tm-" + secrets.token_urlsafe(24)
    budget = float(env.read("AGENT_BUDGET_INR") or 100)
    await store.put_team(hashlib.sha256(key.encode()).hexdigest(),
                         {"rpm": 60, "budget_inr": budget, "token_budget": None,
                          "blocked_topics": [], "policy": "cheapest"})
    request.app.state.agent_key = key
    return key

class Ask(BaseModel):
    message: str

router = APIRouter()

@router.post("/api/agent/refund")
async def refund(ask: Ask, request: Request):
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": ask.message}]
    used = []
    base_url = gateway_base(request)
    api_key = await team_key(request, await store_for(request))
    try:
        for _ in range(5):
            reply = await gateway(messages, base_url, api_key)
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
