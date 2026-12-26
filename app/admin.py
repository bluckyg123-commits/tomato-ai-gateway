"""Admin protection for the eval surface.

One environment variable, `ADMIN_KEY`. When it is set, every `/api/eval` route
needs it: the `X-Admin-Key` header, or `?admin_key=` for a page a browser opens
by navigation, which is how the dashboard page is reached and a navigation
cannot carry a header.

When it is unset, behaviour is what it was before: the eval surface is open.
That is right for the tests and for a local run, and wrong for anything with a
public URL, so `DEPLOY.md` tells the operator to set it.

No working key is written in this repo. The README documents the variable and
shows a demo value that is labelled as a demo, because a real key in a public
README is a published key.
"""
import hmac
import os

from fastapi import Request
from fastapi.responses import JSONResponse

HEADER = "x-admin-key"
QUERY = "admin_key"
PREFIX = "/api/eval"


def configured() -> str:
    return (os.getenv("ADMIN_KEY") or "").strip()


def supplied(request: Request) -> str:
    """Exactly what was sent: a stray space is a different string, not a match."""
    return request.headers.get(HEADER) or request.query_params.get(QUERY) or ""


def denied(request: Request) -> JSONResponse | None:
    """None when the request may pass, a 401 response when it may not."""
    key = configured()
    if not key:
        return None
    given = supplied(request)
    # Constant-time compare: a byte-by-byte match would leak the key's shape.
    if given and hmac.compare_digest(given, key):
        return None
    return JSONResponse({"error": {"message": "Admin key required", "type": "admin_key_required",
                                   "code": "admin_key_required"}}, 401)


def gate(app) -> None:
    """Apply the gate to /api/eval and nothing else."""

    @app.middleware("http")
    async def admin_gate(request: Request, call_next):
        if request.url.path.startswith(PREFIX):
            refusal = denied(request)
            if refusal is not None:
                return refusal
        return await call_next(request)
