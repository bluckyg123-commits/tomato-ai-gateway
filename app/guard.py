import re

PATTERNS = [
    ("EMAIL", r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    ("PHONE", r"(?<!\d)(?:\+?91[ -]?|0)?[6-9]\d{4}[ -]?\d{5}(?!\d)"),
    ("AADHAAR", r"(?<!\d)[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?!\d)"),
    ("PAN", r"(?i)\b[A-Z]{5}\d{4}[A-Z]\b"),
]

def redact(v):
    if isinstance(v, str):
        for label, rx in PATTERNS:
            v = re.sub(rx, f"[{label}]", v)
        return v
    if isinstance(v, list):
        return [redact(x) for x in v]
    if isinstance(v, dict):
        return {k: redact(x) for k, x in v.items()}
    return v

def blocked(messages, topics):
    text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user").lower()
    return any(t.lower() in text for t in topics)
