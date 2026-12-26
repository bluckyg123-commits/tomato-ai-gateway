"""Semantic cache: a repeated question costs nothing the second time.

Four rules matter more than the hit rate, and each one is a way a cache can
serve a wrong answer:

1. Per team. The team's key hash is part of every lookup and every insert.
2. Per embedding model. The model name is in the key, because two models put
   the same text in different coordinate systems and mixing them compares
   nonsense.
3. Only replay what is safe: non-stream, no tools, low temperature, a 200 with
   content.
4. Nothing lives forever. Every entry has a TTL, so an answer that was right
   last month is not served today, and a cached reply cannot outlive the facts
   it was based on.
5. Output shape is part of the key. Two requests that ask for a different
   `max_tokens`, `response_format`, `stop` list or sampling parameter can get
   different text from the same prompt, so they never share a hit.
6. A hit is validated before it is served. If the caller asked for JSON, a
   cached reply that no longer parses, or no longer carries the required keys,
   is a miss and not a hit.
7. Numbers and identifiers must match exactly. Two prompts can sit a hair apart
   in embedding space and still mean different things, because one says order
   8841 and the other says order 8842. Every number and ID-like token is
   extracted and compared; any difference is a miss. This is the rule that stops
   a semantic cache from answering the wrong customer's question confidently.

The embedding call is behind `Embedder`, so tests use a stub and production
calls Gemini. A cache that cannot answer is a miss, never an error.

The embedding model is `gemini-embedding-2`, checked against Google's docs on
2026-12-26: `text-embedding-004` is shut down, embedding-2 is the stable
replacement, it accepts `outputDimensionality` between 128 and 3072, and it
normalises a truncated vector for us. We ask for 768 explicitly rather than
taking the 3072 default, because the pgvector column is 768 wide and a silent
change of width would turn every lookup into a miss instead of an error.
`gemini-embedding-2` does not accept `taskType`; sending it is an error, so we
do not.

UNVERIFIED WITHOUT A KEY: the request shape below is written from the docs and
is covered by a test against a fake transport, not by a real call. The first
real call with a Gemini key proves the model id and the width.
"""
import hashlib
import json
import math
import os
import re
import time

import httpx

DEFAULT_MAX_DISTANCE = 0.08  # cosine distance; ~0.92 similarity
DEFAULT_TTL_SECONDS = 3600
DEFAULT_DIM = 768
DEFAULT_EMBED_MODEL = "gemini-embedding-2"  # text-embedding-004 is shut down
MAX_TEMPERATURE = 0.3


def settings() -> tuple[float, int]:
    """Threshold and TTL from the environment, with sane defaults."""
    try:
        distance = float(os.getenv("CACHE_MAX_DISTANCE", DEFAULT_MAX_DISTANCE))
    except ValueError:
        distance = DEFAULT_MAX_DISTANCE
    try:
        ttl = int(os.getenv("CACHE_TTL_SECONDS", DEFAULT_TTL_SECONDS))
    except ValueError:
        ttl = DEFAULT_TTL_SECONDS
    return max(0.0, min(1.0, distance)), max(1, ttl)


def cache_text(messages: list) -> str:
    """What the cache is keyed on: the whole conversation, not just the last turn."""
    parts = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content)
        parts.append(f"{message.get('role', '')}: {content}")
    return "\n".join(parts)


def cacheable(body: dict, payload: dict | None = None) -> bool:
    """Whether this request and reply may be cached and replayed at all."""
    if body.get("stream") or body.get("tools") or body.get("tool_choice"):
        return False
    temperature = body.get("temperature")
    if isinstance(temperature, (int, float)) and temperature > MAX_TEMPERATURE:
        return False
    if payload is not None:
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return False
        if not isinstance(content, str) or not content:
            return False
    return True


# Everything in a request that changes the shape of the answer rather than its
# meaning. A hit is only a hit if all of it matches.
OUTPUT_SHAPING = (
    "response_format", "max_tokens", "max_completion_tokens", "stop", "top_p", "n",
    "seed", "presence_penalty", "frequency_penalty", "logprobs", "top_logprobs",
    "parallel_tool_calls",
)

NUMBER = re.compile(r"\d[\d,.]*")
IDENT = re.compile(r"\b[A-Z0-9][A-Z0-9_/-]{1,}\b")


def output_key(body: dict) -> str:
    """The output-shaping half of the key, canonical so dict order cannot matter."""
    picked = {k: body.get(k) for k in OUTPUT_SHAPING if k in body}
    return json.dumps(picked, sort_keys=True, default=str)


def model_key(body: dict, embed_model: str) -> str:
    """Everything that changes what a hit means, in one string."""
    model = str(body.get("model") or "")
    temperature = body.get("temperature")
    return f"{embed_model}|{model}|{temperature}|{output_key(body)}"


def signature(text: str) -> list[str]:
    """Numbers and ID-like tokens, sorted, for exact comparison.

    A number is any run of digits with optional thousands separators and dots.
    An identifier is an uppercase token that contains at least one digit, such as
    ORD-8841, INV/2291 or A1234; a token of letters alone is an ordinary word
    ("OK", "PDF") and comparing those would turn every hit into a miss.
    """
    tokens: set[str] = set()
    for match in NUMBER.finditer(text):
        tokens.add("n:" + match.group(0).rstrip(".,"))
    for match in IDENT.finditer(text):
        token = match.group(0)
        if any(char.isdigit() for char in token):
            tokens.add("i:" + token)
    return sorted(tokens)


def _content(payload: dict) -> str | None:
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    return content if isinstance(content, str) else None


def schema_ok(body: dict, payload: dict) -> bool:
    """Whether a cached reply still satisfies the schema this request asked for."""
    spec = body.get("response_format")
    if not isinstance(spec, dict) or not spec:
        return True
    kind = str(spec.get("type") or "")
    if kind not in ("json_object", "json_schema"):
        return True
    content = _content(payload)
    if content is None:
        return False
    try:
        parsed = json.loads(content)
    except ValueError:
        return False
    if kind == "json_object":
        return True
    if not isinstance(parsed, dict):
        return False
    schema = ((spec.get("json_schema") or {}).get("schema") or {})
    required = schema.get("required") or []
    return all(key in parsed for key in required)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 1.0
    return 1.0 - dot / (na * nb)


def _literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vector) + "]"


class GeminiEmbedder:
    """Gemini's embedding endpoint. One text in, one vector out."""

    def __init__(self, api_key: str, model: str = DEFAULT_EMBED_MODEL, base_url: str | None = None,
                 dim: int = DEFAULT_DIM, client: httpx.AsyncClient | None = None):
        self.api_key = api_key
        self.model = model
        self.dim = dim
        self.base_url = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(10, connect=3))

    def body(self, text: str) -> dict:
        """The request we send. Width is asked for, never inherited from a default."""
        return {
            "model": f"models/{self.model}",
            "content": {"parts": [{"text": text}]},
            "outputDimensionality": self.dim,
        }

    async def embed(self, text: str) -> list[float]:
        r = await self.client.post(
            f"{self.base_url}/models/{self.model}:embedContent",
            headers={"x-goog-api-key": self.api_key},
            json=self.body(text),
        )
        r.raise_for_status()
        vector = [float(v) for v in r.json()["embedding"]["values"]]
        if len(vector) != self.dim:
            raise ValueError(f"embedding width {len(vector)} does not match the requested {self.dim}")
        return vector


class MemoryCache:
    """Per-process cache. Used by the tests and by a single-worker run."""

    def __init__(self, max_distance: float = DEFAULT_MAX_DISTANCE, ttl_seconds: int = DEFAULT_TTL_SECONDS,
                 limit: int = 500):
        self.max_distance = max_distance
        self.ttl_seconds = ttl_seconds
        self.limit = limit
        self._rows: dict[tuple[str, str], list[tuple[list[float], dict, float, list[str]]]] = {}

    def _live(self, key: tuple[str, str], now: float) -> list[tuple[list[float], dict, float, list[str]]]:
        rows = [row for row in self._rows.get(key, []) if row[2] > now]
        if rows:
            self._rows[key] = rows
        else:
            self._rows.pop(key, None)
        return rows

    async def lookup(self, team: str, key: str, vector: list[float], sig: list[str] | None = None,
                     validator=None) -> dict | None:
        best, best_distance = None, self.max_distance
        for candidate, payload, _expires, stored_sig in self._live((team, key), time.time()):
            if sig is not None and list(stored_sig or []) != list(sig):
                continue
            if validator is not None and not validator(payload):
                continue
            distance = _cosine(candidate, vector)
            if distance <= best_distance:
                best, best_distance = payload, distance
        return best

    async def store(self, team: str, key: str, vector: list[float], payload: dict,
                    sig: list[str] | None = None) -> None:
        rows = self._rows.setdefault((team, key), [])
        rows.append((vector, payload, time.time() + self.ttl_seconds, list(sig or [])))
        del rows[:-self.limit]


class PgCache:
    """Cache in Postgres with pgvector. Exact scan: no ivfflat index yet."""

    SCHEMA = """
    CREATE EXTENSION IF NOT EXISTS vector;
    CREATE TABLE IF NOT EXISTS cache_entries (
        id         bigserial PRIMARY KEY,
        team       text NOT NULL,
        model_key  text NOT NULL,
        embedding  vector(%d) NOT NULL,
        payload    jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        expires_at timestamptz NOT NULL DEFAULT now() + interval '1 hour'
    );
    CREATE INDEX IF NOT EXISTS cache_entries_team ON cache_entries (team, model_key);
    CREATE INDEX IF NOT EXISTS cache_entries_expiry ON cache_entries (expires_at);
    """

    def __init__(self, pool, dim: int = DEFAULT_DIM, max_distance: float = DEFAULT_MAX_DISTANCE,
                 ttl_seconds: int = DEFAULT_TTL_SECONDS):
        self.pool = pool
        self.dim = dim
        self.max_distance = max_distance
        self.ttl_seconds = ttl_seconds
        self.ready = False

    async def start(self) -> None:
        if not self.ready:
            await self.pool.execute(self.SCHEMA % self.dim)
            self.ready = True

    async def lookup(self, team: str, key: str, vector: list[float], sig: list[str] | None = None,
                     validator=None) -> dict | None:
        if len(vector) != self.dim:
            return None
        # A few candidates, not one: the nearest entry may fail the signature or
        # the schema check, and the next one may be a legitimate hit.
        rows = await self.pool.fetch(
            """SELECT payload, embedding <=> $1::vector AS distance
                 FROM cache_entries
                WHERE team = $2 AND model_key = $3 AND expires_at > now()
                ORDER BY distance LIMIT 5""",
            _literal(vector), team, key,
        )
        for row in rows:
            if row["distance"] > self.max_distance:
                break
            stored = row["payload"]
            stored = json.loads(stored) if isinstance(stored, str) else stored
            if not isinstance(stored, dict) or "payload" not in stored:
                continue  # written by an older build, without a signature: not a hit
            if sig is not None and list(stored.get("sig") or []) != list(sig):
                continue
            payload = stored["payload"]
            if validator is not None and not validator(payload):
                continue
            return payload
        return None

    async def store(self, team: str, key: str, vector: list[float], payload: dict,
                    sig: list[str] | None = None) -> None:
        if len(vector) != self.dim:
            return
        await self.pool.execute(
            """INSERT INTO cache_entries (team, model_key, embedding, payload, expires_at)
               VALUES ($1, $2, $3::vector, $4::jsonb, now() + ($5 || ' seconds')::interval)""",
            team, key, _literal(vector), json.dumps({"payload": payload, "sig": list(sig or [])}),
            str(self.ttl_seconds),
        )
        # Expired rows are invisible to lookups either way; this keeps the table
        # from growing without bound on a long-running deploy.
        await self.pool.execute("DELETE FROM cache_entries WHERE expires_at < now() - interval '1 day'")


def embed_dim() -> int:
    """Width from the environment, with the schema's width as the default."""
    try:
        dim = int(os.getenv("EMBED_DIM", DEFAULT_DIM))
    except ValueError:
        return DEFAULT_DIM
    return dim if 128 <= dim <= 3072 else DEFAULT_DIM  # embedding-2's documented range


def build_embedder() -> "GeminiEmbedder | None":
    """The embedder, if the flag and the key are both there."""
    if os.getenv("SEMANTIC_CACHE") != "true":
        return None
    key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        return None
    return GeminiEmbedder(key, os.getenv("EMBED_MODEL") or DEFAULT_EMBED_MODEL,
                          os.getenv("GEMINI_BASE_URL_EMBED"), dim=embed_dim())


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]
