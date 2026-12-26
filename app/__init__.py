"""Tomato AI Gateway.

Loading `.env` here, before anything reads the environment, is what makes
`cp .env.example .env` in the README actually do something. Real environment
variables still win: load_dotenv does not override what is already set, which is
what keeps the tests honest.
"""
from dotenv import load_dotenv

load_dotenv()
