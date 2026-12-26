import hashlib
import httpx
import pytest
from fastapi.testclient import TestClient

from app import providers as pv
from app.main import create_app
from app.store import MemoryStore

# Every module stands on its own: the provider table is built at import time, so
# a module that relies on another one's environment is a module that fails when
# it runs first. See the note in tests/conftest.py.


class Hang(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise httpx.ReadTimeout("t")
        yield b""


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("EVAL_HOOKS", "true")
    monkeypatch.delenv("REDIS_URL", raising=False)
    for price, name in enumerate(pv.PROVIDERS, 1):
        for k, v in {"base_url": f"http://{name}", "model": name, "price": float(price),
                     "api_key": "test-key"}.items():
            monkeypatch.setitem(pv.PROVIDERS[name], k, v)
    monkeypatch.setattr(pv, "breakers", pv.MemoryBreakers())

    def make(handler):
        monkeypatch.setattr(pv, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        store = MemoryStore(2.0)
        client = TestClient(create_app(store))
        key = client.post("/api/eval/team", json={}).json()["api_key"]
        client.headers["Authorization"] = "Bearer " + key
        return client, store, hashlib.sha256(key.encode()).hexdigest()
    return make


def test_timeout_before_first_frame_falls_back(setup):
    def handler(req):
        if req.url.host == "groq":
            return httpx.Response(200, stream=Hang())
        return httpx.Response(200, content=b'data: {"choices":[]}\n\ndata: [DONE]\n\n')
    client, _, _ = setup(handler)
    r = client.post("/v1/chat/completions", json={"model": "auto", "stream": True,
                    "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "gemini"


def test_failed_schema_is_still_charged(setup):
    client, store, key = setup(lambda req: httpx.Response(200, json={
        "choices": [{"message": {"content": "nope"}}], "usage": {"total_tokens": 500}}))
    r = client.post("/v1/chat/completions", json={"model": "auto", "messages": [{"role": "user", "content": "hi"}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "x",
            "schema": {"type": "object", "required": ["a"]}}}})
    assert r.status_code == 502
    assert store._teams[key]["spent_tokens"] == 1000
