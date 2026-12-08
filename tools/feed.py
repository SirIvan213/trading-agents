"""Alpaca market-data feeds (#271, #21): which feed a request may name, and what a refusal on
the SIP feed means.

The configured feed is limits.market_data_feed (tools/config.py: "sip" or "iex", default
"sip"). The fetchers (tools.scan.fetch_snapshots, tools.bars.fetch_bars) accept only the
feeds in REQUEST_FEEDS and raise ValueError for anything else, so no caller can send an
unchecked feed string to Alpaca (#21).

Fail safe: a feed is never swapped for another. When Alpaca refuses a SIP request (HTTP 401 or
403: the Algo Trader Plus subscription lapsed, or the keys are not entitled to real-time SIP),
the request fails like any other: the scan comes back empty and an order is refused for having
no quote. sip_refusal() gives the words for the alert that says why.
"""
from __future__ import annotations

import re

# What a fetcher may send as `feed` (#21). The config chooses only among
# tools.config.MARKET_DATA_FEEDS; "delayed_sip" (15-minute delayed SIP) is allowed for the
# read-only tools.
REQUEST_FEEDS = ("sip", "iex", "delayed_sip")
SIP = "sip"
IEX = "iex"

# Every alert about a refused SIP request contains this phrase (run_day looks for it).
SIP_LAPSE_HINT = "the SIP subscription may have lapsed"

_REFUSED = re.compile(r"\bHTTP 40[13]\b")


def check_request_feed(feed: object) -> str:
    """`feed` when it is one of REQUEST_FEEDS; ValueError otherwise (#21)."""
    if not isinstance(feed, str) or feed not in REQUEST_FEEDS:
        raise ValueError(f"feed must be one of {', '.join(REQUEST_FEEDS)}, got {feed!r}")
    return feed


def sip_refusal(exc: BaseException, feed: object) -> str | None:
    """The alert text when `exc` is Alpaca refusing a request on the SIP feed (HTTP 401 or
    403, as tools.http words it); None for any other error or feed. It never contains the
    exception's own text beyond the status code (tools.http messages carry only the URL path)."""
    if feed != SIP:
        return None
    m = _REFUSED.search(str(exc))
    if m is None:
        return None
    return (f"Alpaca refused real-time SIP market data ({m.group(0)}): {SIP_LAPSE_HINT}, or "
            "the keys are not entitled to it. There is no IEX fallback: the scan finds no "
            "candidates and every order is refused for having no quote. Check the "
            "subscription, then run python -m pipeline.check_sip during market hours.")
