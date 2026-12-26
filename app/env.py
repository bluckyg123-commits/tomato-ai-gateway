"""Environment values, read defensively.

Everything an operator types into a hosting dashboard is read through here.
A value pasted with a trailing newline, a stray space or a pair of quotes is an
ordinary mistake, and it must not be able to turn a working service into a
broken one: `httpx` refuses to put a header value containing a newline or a
trailing space on the wire, so an unstripped key fails inside this process
before the request is ever sent, and the failure looks like the provider's
fault rather than a paste.

`read()` trims whitespace, removes one matching pair of surrounding quotes, and
trims again. Anything left empty is treated by every caller as unset, so a
variable that is present but blank does not count as configuration.
"""
import os

QUOTES = ("'", '"')
TRUTHY = ("true", "1", "yes", "on")


def read(name: str) -> str:
    """The cleaned value of an environment variable, "" when it is unset."""
    value = os.getenv(name)
    if value is None:
        return ""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in QUOTES:
        value = value[1:-1].strip()
    return value


def flag(name: str) -> bool:
    """A switch: on for true/1/yes/on in any case, off for anything else."""
    return read(name).lower() in TRUTHY
