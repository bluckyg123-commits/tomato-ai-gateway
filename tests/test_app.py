"""Tests for the gateway. No real provider is ever contacted.

Every provider call goes through Stub, an httpx transport that answers the way
a provider would: JSON, HTML, an SSE stream, an SSE stream that dies, or a
stream whose first frame is an error.
"""
import asyncio
import hashlib
import json
import os

import httpx
import pytest

os.environ.update(
    EVAL_HOOKS="true",
    GROQ_BASE_URL="http://groq",
    GROQ_API_KEY="test-key",
    GEMINI_BASE_URL="http://gemini",
    GEMINI_API_KEY="test-key",
    GROQ_MODEL="a",
    GEMINI_MODEL="b",
    GROQ_PRICE="0.5",
    GEMINI_PRICE="1",
    GROQ_LATENCY="1",
    GEMINI_LATENCY="2",
    GROQ_QUALITY="1",
    GEMINI_QUALITY="2",
)

from fastapi.testclient import TestClient  # noqa: E402

from app import providers as pv  # noqa: E402
from app.main import app  # noqa: E402
from app.cache import MemoryCache, cache_text, model_key, signature  # noqa: E402
from app.store import MemoryStore  # noqa: E402

STATE = {"modes": {}, "tokens": 10, "delay": 0.0, "seen": [], "content": None, "contents": []}


def frame(payload) -> str:
    return "data: " + json.dumps(payload) + "\n\n"


def content_frame(text="Hi") -> str:
    return frame({"choices": [{"delta": {"content": text}}]})


def usage_frame(tokens) -> str:
    return frame({"choices": [], "usage": {"total_tokens": tokens}})


class Stream(httpx.AsyncByteStream):
    def __init__(self, chunks, boom=False):
        self.chunks = chunks
        self.boom = boom

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk.encode()
        if self.boom:
            raise httpx.ReadError("upstream connection dropped")


class Stub(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        host = request.url.host
        body = json.loads(request.content or b"{}")
        STATE["seen"].append({"host": host, "body": body})
        if STATE["delay"]:
            await asyncio.sleep(STATE["delay"])
        mode = STATE["modes"].get(host, "ok")
        stream = bool(body.get("stream"))
        if mode == "html":
            return httpx.Response(200, content=b"<html>gateway says no</html>", headers={"content-type": "text/html"})
        if mode == "sse_error_first":
            return httpx.Response(200, stream=Stream([frame({"error": {"message": "model overloaded"}})]),
                                  headers={"content-type": "text/event-stream"})
        if mode == "sse_break":
            return httpx.Response(200, stream=Stream([content_frame("Hel")], boom=True),
                                  headers={"content-type": "text/event-stream"})
        if stream:
            return httpx.Response(200, stream=Stream([content_frame(), usage_frame(STATE["tokens"])]),
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=reply_body())


def reply_body() -> dict:
    """A provider reply, optionally carrying a chosen message content."""
    content = STATE["contents"].pop(0) if STATE["contents"] else STATE["content"]
    if content is None:
        return {"choices": [], "usage": {"total_tokens": STATE["tokens"]}}
    return {"choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"total_tokens": STATE["tokens"]}}


@pytest.fixture(autouse=True)
def fresh():
    STATE.update(modes={}, tokens=10, delay=0.0, seen=[], content=None, contents=[])
    pv.client = httpx.AsyncClient(transport=Stub())
    pv.breakers = pv.MemoryBreakers()
    app.state.store = MemoryStore(pv.max_price())
    app.state.cache = None
    app.state.embedder = None
    app.state.cache_ready = True  # keep get_store from building its own
    yield


c = TestClient(app)


def new_key(**cfg) -> str:
    r = c.post("/api/eval/team", json=cfg)
    assert r.status_code == 200, r.text
    return r.json()["api_key"]


def ask(key, text="hi", **kwargs):
    headers = {"Authorization": f"Bearer {key}", **kwargs.pop("headers", {})}
    return c.post("/v1/chat/completions", headers=headers,
                  json={"model": "auto", "messages": [{"role": "user", "content": text}], **kwargs})


def team_state(key: str):
    """The memory store's record for one team. Reading internals is fine in a test."""
    return app.state.store._teams[hashlib.sha256(key.encode()).hexdigest()]


# --- behaviour that must not regress -------------------------------------

def test_chaos_fallback():
    r = ask(new_key(), headers={"X-Tomato-Chaos": "fail-provider=groq"})
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "gemini"
    assert r.headers["x-tomato-fallbacks"] == "groq"


def test_redaction():
    ask(new_key(), "a@b.com +91 9876543210 2345 6789 0123 ABCDE1234F")
    sent = json.dumps(STATE["seen"][-1]["body"])
    assert all(x in sent for x in ["[EMAIL]", "[PHONE]", "[AADHAAR]", "[PAN]"])


def test_limits_and_policy():
    h = new_key(rpm=1)
    assert ask(h).status_code == 200
    assert ask(h).status_code == 429
    assert ask(new_key(budget_inr=0)).status_code == 429
    assert ask(new_key(blocked_topics=["politics"]), "Politics?").status_code == 400


def test_breaker():
    b = pv.Breaker()
    for _ in range(3):
        b.record(False)
    assert not b.allow()
    b.opened -= 31
    assert b.allow() and not b.allow()
    b.record(True)
    assert b.allow()


# --- bug 1: a bad policy name must be a 400, never a 500 -----------------

def test_unknown_policy_rejected_at_team_creation():
    r = c.post("/api/eval/team", json={"policy": "cheapestest"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_policy"


def test_unknown_policy_on_an_existing_team_is_a_400():
    key = new_key()
    team_state(key)["cfg"]["policy"] = "cheapestest"  # as if written by an older build
    r = ask(key)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_policy"


# --- bug 2: a non-JSON provider reply must not take the request down ------

def test_non_json_reply_falls_back_to_next_provider():
    STATE["modes"] = {"groq": "html"}
    r = ask(new_key())
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "gemini"


def test_non_json_reply_from_every_provider_is_a_503():
    STATE["modes"] = {"groq": "html", "gemini": "html"}
    r = ask(new_key())
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "providers_unavailable"


# --- bug 3: budget must hold under concurrency ---------------------------

def test_budget_holds_under_concurrency():
    STATE.update(tokens=900, delay=0.2)  # 900 tokens at 0.5 INR/1K = 0.45 INR each
    key = new_key(budget_inr=1.5)

    async def burst():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            async def one():
                return await client.post("/v1/chat/completions",
                                         headers={"Authorization": f"Bearer {key}"},
                                         json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
            return await asyncio.gather(*[one() for _ in range(8)])

    responses = asyncio.run(burst())
    ok = [r for r in responses if r.status_code == 200]
    assert len(ok) == 1, [r.status_code for r in responses]
    assert all(r.status_code in (200, 429) for r in responses)
    state = team_state(key)
    assert state["spent_inr"] <= 1.5
    assert state["reserved_inr"] == 0 and state["reserved_tokens"] == 0


def test_reservation_is_released_when_the_call_fails():
    STATE["modes"] = {"groq": "html", "gemini": "html"}
    key = new_key(budget_inr=1.5)
    assert ask(key).status_code == 503
    state = team_state(key)
    assert state["reserved_inr"] == 0 and state["reserved_tokens"] == 0
    assert state["spent_inr"] == 0
    STATE["modes"] = {}
    assert ask(key).status_code == 200  # the failed call did not eat the budget


def test_token_budget():
    STATE["tokens"] = 900
    key = new_key(token_budget=1200)
    assert ask(key).status_code == 200
    r = ask(key)
    assert r.status_code == 429 and r.json()["error"]["code"] == "token_budget_exceeded"


# --- streams -------------------------------------------------------------

def test_stream_passes_through_and_charges_once():
    key = new_key()
    r = ask(key, stream=True)
    assert r.status_code == 200
    assert "data:" in r.text
    assert team_state(key)["spent_tokens"] == 10


def test_mid_stream_failure_ends_with_an_error_event():
    STATE["modes"] = {"groq": "sse_break"}
    key = new_key()
    r = ask(key, stream=True)
    assert r.status_code == 200
    assert "Hel" in r.text                     # what did arrive was passed through
    assert "upstream_stream_error" in r.text   # and the end is explicit
    assert r.text.strip().endswith("data: [DONE]")
    assert team_state(key)["reserved_inr"] == 0


def test_error_first_frame_falls_back_before_anything_is_sent():
    STATE["modes"] = {"groq": "sse_error_first"}
    r = ask(new_key(), stream=True)
    assert r.status_code == 200
    assert r.headers["x-tomato-provider"] == "gemini"
    assert "model overloaded" not in r.text


# --- M5: JSON-schema enforcement and repair ------------------------------

PERSON = {
    "type": "json_schema",
    "json_schema": {
        "name": "person",
        "schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
            "required": ["name", "age"],
            "additionalProperties": False,
        },
    },
}


def test_fenced_json_is_repaired():
    STATE["content"] = 'Here you go:\n```json\n{"name": "Asha", "age": 31,}\n```\n'
    r = ask(new_key(), response_format=PERSON)
    assert r.status_code == 200
    assert r.headers["x-tomato-schema"] == "repaired"
    assert json.loads(r.json()["choices"][0]["message"]["content"]) == {"name": "Asha", "age": 31}


def test_clean_json_passes_untouched():
    STATE["content"] = '{"name": "Asha", "age": 31}'
    r = ask(new_key(), response_format=PERSON)
    assert r.status_code == 200
    assert r.headers["x-tomato-schema"] == "ok"


def test_one_repair_turn_is_made():
    STATE["contents"] = ["I think the person is Asha, aged 31.", '{"name": "Asha", "age": 31}']
    r = ask(new_key(), response_format=PERSON)
    assert r.status_code == 200
    assert r.headers["x-tomato-schema"] == "ok"
    assert len(STATE["seen"]) == 2  # the bad reply, then the repair turn
    assert any("rejected" in m["content"] for m in STATE["seen"][1]["body"]["messages"])


def test_schema_failure_is_loud_not_silent():
    STATE["contents"] = ["not json", "still not json"]
    r = ask(new_key(), response_format=PERSON)
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "schema_validation_failed"


def test_missing_field_triggers_repair():
    STATE["contents"] = ['{"name": "Asha"}', '{"name": "Asha", "age": 31}']
    r = ask(new_key(), response_format=PERSON)
    assert r.status_code == 200
    assert json.loads(r.json()["choices"][0]["message"]["content"])["age"] == 31


def test_stream_with_schema_says_it_is_not_validated():
    r = ask(new_key(), stream=True, response_format=PERSON)
    assert r.status_code == 200
    assert r.headers["x-tomato-schema"] == "skipped-stream"


def test_no_response_format_means_no_schema_work():
    STATE["content"] = "just a sentence"
    r = ask(new_key())
    assert r.status_code == 200
    assert "x-tomato-schema" not in r.headers


# --- M4: semantic cache ------------------------------------------------

class StubEmbedder:
    """Deterministic stand-in for Gemini embeddings: same text, same vector."""

    model = "stub-embed"

    async def embed(self, text):
        return [b / 255 for b in hashlib.sha256(text.encode()).digest()[:8]]


def enable_cache(ttl_seconds=60):
    app.state.cache = MemoryCache(ttl_seconds=ttl_seconds)
    app.state.embedder = StubEmbedder()
    STATE["content"] = "a cached answer"  # a reply with no content is never cacheable


def test_cache_hit_skips_the_provider():
    enable_cache()
    key = new_key()
    first = ask(key, "what is a token")
    second = ask(key, "what is a token")
    assert first.status_code == 200 and second.status_code == 200
    assert first.headers["x-tomato-cache"] == "miss"
    assert second.headers["x-tomato-cache"] == "hit"
    assert len(STATE["seen"]) == 1          # the provider was called once
    assert team_state(key)["spent_tokens"] == 10  # and the hit cost nothing
    assert second.json()["usage"]["total_tokens"] == 0  # the reply is old, this request was free


def test_cache_is_per_team():
    enable_cache()
    a, b = new_key(), new_key()
    ask(a, "what is a token")
    second = ask(b, "what is a token")
    assert second.headers["x-tomato-cache"] == "miss"
    assert len(STATE["seen"]) == 2


def test_cache_skips_streams_and_tools():
    enable_cache()
    key = new_key()
    streamed = ask(key, "hi", stream=True)
    assert "x-tomato-cache" not in streamed.headers
    tooled = ask(key, "hi", tools=[{"type": "function", "function": {"name": "f"}}])
    assert "x-tomato-cache" not in tooled.headers


def test_cache_skips_hot_temperature():
    enable_cache()
    key = new_key()
    first = ask(key, "hi", temperature=0.9)
    second = ask(key, "hi", temperature=0.9)
    assert "x-tomato-cache" not in first.headers
    assert "x-tomato-cache" not in second.headers
    assert len(STATE["seen"]) == 2


def test_cache_expires_so_a_stale_answer_is_not_served():
    enable_cache()
    key = new_key()
    ask(key, "what is a token")
    # as if the TTL had passed
    for rows in app.state.cache._rows.values():
        rows[0] = (rows[0][0], rows[0][1], 0.0)
    second = ask(key, "what is a token")
    assert second.headers["x-tomato-cache"] == "miss"
    assert len(STATE["seen"]) == 2


def test_cache_off_by_default():
    key = new_key()
    ask(key, "hi")
    assert "x-tomato-cache" not in ask(key, "hi").headers


# --- the cache may never serve an answer to a different question ----------

class StubEmbedder:
    """Every text looks identical to this: the worst case for a semantic cache."""

    model = "stub-embed"
    dim = 4

    async def embed(self, text):
        return [1.0, 0.0, 0.0, 0.0]


def with_cache(distance=0.5):
    app.state.cache = MemoryCache(max_distance=distance, ttl_seconds=60)
    app.state.embedder = StubEmbedder()
    app.state.cache_ready = True


def test_a_different_order_number_is_never_a_cache_hit():
    with_cache()
    STATE["content"] = "it shipped"          # a reply worth caching
    key = new_key()
    first = ask(key, "where is order 8841")
    assert first.headers.get("x-tomato-cache") == "miss"
    second = ask(key, "where is order 8842")  # same embedding, different number
    assert second.headers.get("x-tomato-cache") == "miss"
    assert len(STATE["seen"]) == 2            # both went to a provider
    third = ask(key, "where is order 8841")   # the same question really is a hit
    assert third.headers.get("x-tomato-cache") == "hit"
    assert len(STATE["seen"]) == 2


def test_a_cached_reply_that_fails_the_requested_schema_is_a_miss():
    with_cache()
    key = new_key()
    body = {"response_format": {"type": "json_schema",
                                "json_schema": {"name": "r", "schema": {"required": ["total"]}}}}
    request_body = {"model": "auto", "messages": [{"role": "user", "content": "where is order 8841"}], **body}
    text = cache_text(request_body["messages"])
    # as if a prose reply for this exact prompt had been cached earlier
    asyncio.run(
        app.state.cache.store(hashlib.sha256(key.encode()).hexdigest(),
                              model_key(request_body, "stub-embed"), [1.0, 0.0, 0.0, 0.0],
                              {"choices": [{"message": {"content": "about twelve"}}]},
                              signature(text)))
    r = ask(key, "where is order 8841", **body)
    assert r.headers.get("x-tomato-cache") != "hit"   # the stale shape was not served


def test_a_different_response_format_is_not_a_hit():
    with_cache()
    STATE["content"] = "hi"
    key = new_key()
    assert ask(key, "same words").headers.get("x-tomato-cache") == "miss"
    r = ask(key, "same words", response_format={"type": "json_object"})
    assert r.headers.get("x-tomato-cache") != "hit"   # a different shape is not the same request
    assert len(STATE["seen"]) >= 2


# --- a chat call may opt into a registered prompt -------------------------

def test_a_chat_call_can_use_the_active_prompt_version():
    key = new_key()
    h = {"Authorization": f"Bearer {key}"}
    for version, template in (("v1", "v1 says {input}"), ("v2", "v2 says {input}")):
        assert c.post("/api/eval/prompts", headers=h,
                      json={"name": "greet", "version": version, "template": template}).status_code == 200
    r = c.post("/v1/chat/completions", headers=h,
               json={"model": "auto", "prompt": "greet", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    assert STATE["seen"][-1]["body"]["messages"][-1]["content"] == "v1 says hi"
    assert "prompt" not in STATE["seen"][-1]["body"]     # the extra field never reaches a provider

    assert c.post("/api/eval/prompts/greet/promote", headers=h,
                  json={"version": "v2", "force": True}).status_code == 200
    c.post("/v1/chat/completions", headers=h,
           json={"model": "auto", "prompt": "greet", "messages": [{"role": "user", "content": "hi"}]})
    assert STATE["seen"][-1]["body"]["messages"][-1]["content"] == "v2 says hi"   # promotion took effect


def test_an_unknown_prompt_is_a_404_and_no_provider_is_called():
    key = new_key()
    before = len(STATE["seen"])
    r = c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
               json={"model": "auto", "prompt": "nope", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "unknown_prompt"
    assert len(STATE["seen"]) == before


def test_without_the_prompt_field_the_messages_are_untouched():
    key = new_key()
    c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
           json={"model": "auto", "messages": [{"role": "user", "content": "plain"}]})
    assert STATE["seen"][-1]["body"]["messages"][-1]["content"] == "plain"
