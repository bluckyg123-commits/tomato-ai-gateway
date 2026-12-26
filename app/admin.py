"""Admin protection for the eval surface.

One environment variable, `ADMIN_KEY`. When it is set, `/api/eval` needs it: the
`X-Admin-Key` header, or `?admin_key=` for a page a browser opens by navigation,
which is how the dashboard page is reached and a navigation cannot carry a header.

Three read-only routes are open to anyone: the dashboard page, the trace summary
it reads, and the provider list. A visitor, a judge included, can look at how the
gateway is behaving without being handed a key. Everything that creates, runs or
changes something stays gated: creating a team, registering or promoting a
prompt, running an eval. The exemption is by method and path, not a prefix, so a
new route is private until someone adds it here on purpose.

When it is unset, behaviour is what it was before: the eval surface is open.
That is right for the tests and for a local run, and wrong for anything with a
public URL, so `DEPLOY.md` tells the operator to set it.

No working key is written in this repo. The README documents the variable and
shows a demo value that is labelled as a demo, because a real key in a public
README is a published key.
"""
import hmac

from fastapi import Request
from fastapi.responses import JSONResponse

from . import env

HEADER = "x-admin-key"
QUERY = "admin_key"
PREFIX = "/api/eval"

# Read-only routes a stranger may open. Method and path, never a prefix: a POST
# to the same path is still refused, and a route added later is private by default.
PUBLIC_READS = frozenset({
    ("GET", "/api/eval/dashboard"),
    ("GET", "/api/eval/traces/summary"),
    ("GET", "/api/eval/providers"),
    # the control page is inert HTML: no data, no key, nothing to leak. Every
    # call it makes goes to a gated route, so opening it grants nothing.
    ("GET", "/api/eval/control"),
})


def configured() -> str:
    return env.read("ADMIN_KEY")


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
        path = request.url.path
        if path.startswith(PREFIX) and (request.method, path) not in PUBLIC_READS:
            refusal = denied(request)
            if refusal is not None:
                return refusal
        return await call_next(request)
