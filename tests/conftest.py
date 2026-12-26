"""Suite-wide environment, set before any test module imports the app.

`app.providers` builds its provider table from the environment at import time.
That makes import order load-bearing: a module that relied on another module's
environment passed in the full suite and failed when it ran alone, and a test
with a hardcoded timestamp passed until the clock walked past its window.

conftest is imported before any test module, so everything here is in place
before the first `from app... import`. Each module can still override what it
needs with monkeypatch; nothing here is a substitute for a module stating its own
requirements.
"""
import os

os.environ.setdefault("EVAL_HOOKS", "true")
os.environ.setdefault("GROQ_BASE_URL", "http://groq")
os.environ.setdefault("GROQ_API_KEY", "test-key")
os.environ.setdefault("GROQ_MODEL", "openai/gpt-oss-120b")
os.environ.setdefault("GEMINI_BASE_URL", "http://gemini")
os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("GEMINI_MODEL", "gemini-3.5-flash-lite")
os.environ.pop("DATABASE_URL", None)
os.environ.pop("REDIS_URL", None)
os.environ.pop("ADMIN_KEY", None)
