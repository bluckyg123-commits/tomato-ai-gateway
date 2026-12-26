"""Sizing a request's cost before it runs.

Kept separate from the store so both backends size a request the same way.
"""
import json

from .providers import DEFAULT_MAX_TOKENS

PROMPT_SAFETY = 1.3  # headroom on the chars/4 prompt estimate


def estimate_prompt_tokens(body: dict) -> int:
    """Cheap, conservative guess at prompt size. No tokenizer, on purpose."""
    text = json.dumps(body.get("messages") or []) + json.dumps(body.get("tools") or [])
    return max(1, int(len(text) / 4 * PROMPT_SAFETY))


def estimate_cost(body: dict, price_per_1k: float) -> tuple[int, float]:
    """(tokens to reserve, INR to reserve) for one call."""
    max_tokens = body.get("max_tokens")
    if not isinstance(max_tokens, int) or max_tokens <= 0:
        max_tokens = DEFAULT_MAX_TOKENS
    tokens = estimate_prompt_tokens(body) + max_tokens
    return tokens, tokens / 1000 * price_per_1k


class Reservation:
    """Money and tokens held for one in-flight call. Settled exactly once."""

    __slots__ = ("id", "key_hash", "inr", "tokens", "settled")

    def __init__(self, key_hash: str, inr: float, tokens: int, rid: str | None = None):
        self.id = rid
        self.key_hash = key_hash
        self.inr = inr
        self.tokens = tokens
        self.settled = False
