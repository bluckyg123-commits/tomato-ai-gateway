"""JSON-schema enforcement for structured-output requests.

Providers mostly return clean JSON when asked. When they do not, the failure is
usually mechanical: a markdown fence, a sentence of preamble, a trailing comma,
smart quotes. The gateway parses what it can, validates against the schema the
client asked for, and makes exactly one repair attempt before failing loudly.

Nothing here changes the request shape: it reads the OpenAI-compatible
`response_format` field and leaves it alone on the way to the provider.
"""
import json
import re

FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def wanted(body: dict) -> dict | None:
    """The schema this request asked for, or None."""
    spec = body.get("response_format")
    if not isinstance(spec, dict):
        return None
    kind = spec.get("type")
    if kind == "json_object":
        return {"type": "json_object"}
    if kind == "json_schema":
        inner = spec.get("json_schema")
        schema = inner.get("schema") if isinstance(inner, dict) else None
        if isinstance(schema, dict):
            return {"type": "json_schema", "schema": schema, "name": str(inner.get("name") or "response")}
    return None


def _tidy(text: str) -> str:
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    text = re.sub(r",\s*([}\]])", r"\1", text)  # trailing commas
    return text


def extract(text) -> tuple[object, bool]:
    """Best-effort JSON out of a model reply. Returns (value, was_cleaned)."""
    if not isinstance(text, str):
        return None, False
    raw = text.strip()
    candidates: list[str] = []
    fenced = FENCE.search(raw)
    if fenced:
        candidates.append(fenced.group(1).strip())
    candidates.append(raw)
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = raw.find(opener), raw.rfind(closer)
        if 0 <= start < end:
            candidates.append(raw[start:end + 1])
    for candidate in candidates:
        for attempt in (candidate, _tidy(candidate)):
            try:
                return json.loads(attempt), attempt != raw
            except ValueError:
                continue
    return None, False


def validate(value, spec: dict) -> str | None:
    """None when valid, otherwise a short human-readable reason."""
    if spec["type"] == "json_object":
        return None
    try:
        import jsonschema
    except ImportError:  # validation is best-effort if the library is absent
        return None
    try:
        jsonschema.validate(value, spec["schema"])
    except jsonschema.ValidationError as exc:
        where = "/".join(str(p) for p in exc.absolute_path) or "root"
        return f"{exc.message} (at {where})"
    except Exception as exc:  # a malformed schema is the caller's problem, not a crash
        return f"schema could not be applied: {type(exc).__name__}"
    return None


def content_of(payload: dict) -> str | None:
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    return content if isinstance(content, str) else None


def check(payload: dict, spec: dict) -> tuple[dict, str, str]:
    """Validate and, if needed, clean one provider reply.

    Returns (payload, state, error) where state is ok, repaired or failed. On
    ok and repaired the payload's content is replaced with canonical JSON.
    """
    content = content_of(payload)
    if content is None:
        return payload, "failed", "response had no message content"
    value, cleaned = extract(content)
    if value is None:
        return payload, "failed", "response was not JSON"
    error = validate(value, spec)
    if error is not None:
        return payload, "failed", error
    payload["choices"][0]["message"]["content"] = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return payload, ("repaired" if cleaned else "ok"), ""


def repair_turn(error: str, spec: dict) -> dict:
    """The extra turn that asks the model to fix its own reply. Used once."""
    name = spec.get("name", "response")
    return {
        "role": "system",
        "content": (
            f"Your previous reply was rejected: {error}. "
            f"Reply with only the JSON value that matches the schema {name}, "
            "with no prose before or after it and no code fences."
        ),
    }
