"""A stand-in provider for load tests. Not part of the gateway.

Speaks just enough of the OpenAI chat-completions shape to exercise the real
hot path over real HTTP: JSON replies, SSE streams, usage, optional latency and
an optional failure rate. Nothing here is used in production and nothing here
pretends to be a real model.

    FAKE_LATENCY_MS=80 FAKE_TOKENS=300 FAKE_FAIL_RATE=0 \
    python -m uvicorn tools.fake_provider:app --port 8090
"""
import asyncio
import hashlib
import json
import os
import random

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="fake provider")

LATENCY_MS = int(os.getenv("FAKE_LATENCY_MS", "80"))
FAIL_RATE = float(os.getenv("FAKE_FAIL_RATE", "0"))
TOKENS = int(os.getenv("FAKE_TOKENS", "300"))
NAME = os.getenv("FAKE_NAME", "fake")


def usage() -> dict:
    completion = TOKENS // 3
    return {"prompt_tokens": TOKENS - completion, "completion_tokens": completion, "total_tokens": TOKENS}


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    await asyncio.sleep(LATENCY_MS / 1000)
    if FAIL_RATE and random.random() < FAIL_RATE:
        return JSONResponse({"error": {"message": f"{NAME} exploded"}}, 500)

    if body.get("stream"):
        async def frames():
            for i in range(3):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": f"tok{i} "}}]}) + "\n\n"
                await asyncio.sleep(LATENCY_MS / 3000)
            yield "data: " + json.dumps({"choices": [], "usage": usage()}) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(frames(), media_type="text/event-stream")

    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "model": body.get("model"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": f"{NAME} answer"},
                     "finish_reason": "stop"}],
        "usage": usage(),
    }


EMBED_DIM = int(os.getenv("FAKE_EMBED_DIM", "768"))


def _vector(text: str, dim: int = EMBED_DIM) -> list[float]:
    """Deterministic pseudo-embedding: same text, same vector, no model needed."""
    out: list[float] = []
    seed = text.encode()
    while len(out) < dim:
        seed = hashlib.sha256(seed).digest()
        out.extend((b - 128) / 128 for b in seed)
    return out[:dim]


@app.post("/v1beta/models/{model}:embedContent")
async def embed(model: str, request: Request):
    body = await request.json()
    parts = ((body.get("content") or {}).get("parts") or [{}])
    text = "".join(str(part.get("text", "")) for part in parts)
    return {"embedding": {"values": _vector(text)}}
