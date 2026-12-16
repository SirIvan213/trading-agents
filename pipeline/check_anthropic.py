"""Check that the Anthropic API key is accepted, with a request that is not billed.

    python -m pipeline.check_anthropic                 # ANTHROPIC_API_KEY from env or .env
    python -m pipeline.check_anthropic --env-file PATH
    python -m pipeline.check_anthropic --no-dotenv

Ivan runs it (ta-status runs it too). It is a real request with the real key, though free: a
Claude Code session runs it only when Ivan asks in that session.

It makes ONE request: GET /v1/models (the model list, limit 1). Listing models is free: no
tokens, no Claude call, no FMP, Alpha Vantage or Alpaca request, and it writes nothing. The
SDK's retries are off, so it is exactly one request. It prints only the HTTP status and what
it means (pipeline/api_health.py's failure classes): never the key, never the API's message
text.

What it may not tell: the model list can answer even when the account is out of credit or
over its spend limit, so "accepted" proves the key, not the balance. run_day sees those on its
first billed call, alerts at once (urgent) and stops new decisions for the day.

Exit codes: 0 the key is accepted; 5 the key or the account is refused (HTTP 401, 403, 402,
a spend limit, or the organization on hold); 2 refused before any request (bad option,
unreadable .env, no key); 3 the request failed otherwise (network, timeout, rate limit, HTTP
5xx): nothing is known about the key. 1 is left out: Python exits 1 on a crash, which must
never read as "refused".
"""
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pipeline.api_health import MEANINGS, failure_class, is_account
from pipeline.smoke_common import key_hint, load_env

OK, REFUSED, FAILED, KEY_REFUSED = 0, 2, 3, 5
TIMEOUT_S = 15.0


def _client() -> Any:
    from agents.llm import make_client  # reads ANTHROPIC_API_KEY; never prints it

    return make_client(max_retries=0).with_options(timeout=TIMEOUT_S)


def check(make: Callable[[], Any] = _client, *,
          write: Callable[[str], None] = print) -> int:
    """One GET /v1/models; prints the verdict and returns the exit code."""
    try:
        client = make()
        client.models.list(limit=1)
    except Exception as exc:  # noqa: BLE001 - classified below; its text is never printed
        cls = failure_class(exc)
        if cls is None:
            write(f"Claude API key: NOT CHECKED: the check could not run ({type(exc).__name__})")
            return FAILED
        status = getattr(exc, "status_code", None)
        where = f"HTTP {status}" if isinstance(status, int) else "no HTTP answer"
        if is_account(cls):
            write(f"Claude API key: REFUSED ({where}): {MEANINGS[cls]}. run_day's decisions "
                  "would all fail. Fix ANTHROPIC_API_KEY in .env (or the account in the "
                  "Console), then run this check again.")
            return KEY_REFUSED
        write(f"Claude API key: NOT CONFIRMED ({where}): {MEANINGS[cls]}. This says nothing "
              "about the key; try again in a few minutes.")
        return FAILED
    write("Claude API key: accepted (HTTP 200: the model list answered). This free check "
          "may not see the credit balance or the spend limit; run_day alerts on those at its "
          "first billed call.")
    return OK


def main(argv: list[str] | None = None, *, make: Callable[[], Any] = _client) -> int:
    p = argparse.ArgumentParser(prog="python -m pipeline.check_anthropic", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    env = p.add_mutually_exclusive_group()
    env.add_argument("--env-file", type=Path, default=None, metavar="PATH")
    env.add_argument("--no-dotenv", action="store_true")
    args = p.parse_args(argv)
    if load_env(args) is not None:
        return REFUSED
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        print(f"refused: ANTHROPIC_API_KEY is not set: {key_hint(args)}", file=sys.stderr)
        return REFUSED
    return check(make)


if __name__ == "__main__":
    sys.exit(main())
