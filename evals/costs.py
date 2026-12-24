"""Trading costs for scoring (#334 section 2): the SEC Section 31 fee and FINRA's Trading
Activity Fee on sells. Alpaca charges no commission. Rates come from config (evals.json, or
the committed evals.example.json, with the source and as-of date of each), never from code.

Each fee is rounded UP to the cent, per sell (each exit fill), so a cost is never
understated. Display and scoring only: nothing on the trading path reads this.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

from evals.source import REPO, EvalsError, dec

CONFIG_DIR = REPO / "config"
CONFIG_NAME = "evals.json"
EXAMPLE_NAME = "evals.example.json"
CENT = Decimal("0.01")
MILLION = Decimal(1_000_000)


def up_to_cent(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_CEILING)


@dataclass(frozen=True)
class SecRate:
    start: date
    per_million: Decimal


@dataclass(frozen=True)
class TafRate:
    start: date
    per_share: Decimal
    max_per_trade: Decimal


@dataclass(frozen=True)
class FeeSchedule:
    as_of: str
    sec: tuple[SecRate, ...]
    taf: tuple[TafRate, ...]

    def _at(self, rates: tuple, day: date, what: str):  # noqa: ANN202
        found = [r for r in rates if r.start <= day]
        if not found:
            raise EvalsError(f"the config has no {what} rate for {day.isoformat()}")
        return found[-1]

    def sell_fees(self, day: date, qty: Decimal, avg_price: Decimal) -> Decimal:
        """SEC fee + FINRA TAF for one sell of `qty` shares at `avg_price` on `day`."""
        sec = self._at(self.sec, day, "SEC Section 31")
        taf = self._at(self.taf, day, "FINRA TAF")
        sec_fee = up_to_cent(qty * avg_price * sec.per_million / MILLION)
        taf_fee = min(up_to_cent(qty * taf.per_share), taf.max_per_trade)
        return sec_fee + taf_fee


def _rate(value: object, what: str) -> Decimal:
    d = dec(value)
    if d is None or d < 0:
        raise EvalsError(f"{what} must be a number at or above 0")
    return d


def _start(row: dict, what: str) -> date:
    try:
        return date.fromisoformat(str(row.get("from")))
    except ValueError:
        raise EvalsError(f"{what} needs a 'from' date (YYYY-MM-DD)") from None


def parse_fees(config: dict) -> FeeSchedule:
    """The fee schedule in a parsed evals config. Raises EvalsError when it is incomplete."""
    fees = config.get("fees") if isinstance(config, dict) else None
    if not isinstance(fees, dict):
        raise EvalsError("the evals config has no 'fees'")
    sec_rows, taf_rows = fees.get("sec_section31"), fees.get("finra_taf")
    if not isinstance(sec_rows, list) or not sec_rows or not isinstance(taf_rows, list) \
            or not taf_rows or not all(isinstance(r, dict) for r in sec_rows + taf_rows):
        raise EvalsError("the evals config needs 'sec_section31' and 'finra_taf' rate lists")
    sec = tuple(sorted((SecRate(_start(r, "sec_section31"),
                                _rate(r.get("per_million"), "per_million"))
                        for r in sec_rows), key=lambda r: r.start))
    taf = tuple(sorted((TafRate(_start(r, "finra_taf"), _rate(r.get("per_share"), "per_share"),
                                _rate(r.get("max_per_trade"), "max_per_trade"))
                        for r in taf_rows), key=lambda r: r.start))
    if len({r.start for r in sec}) != len(sec) or len({r.start for r in taf}) != len(taf):
        raise EvalsError("two fee rates start on the same date")
    return FeeSchedule(str(fees.get("as_of") or "unknown"), sec, taf)


def config_path(path: Path | None = None) -> tuple[Path, str | None]:
    """The evals config to read and a note when it is the committed example."""
    if path is not None:
        return Path(path), None
    local = CONFIG_DIR / CONFIG_NAME
    if local.is_file():
        return local, None
    return CONFIG_DIR / EXAMPLE_NAME, (f"costs from config/{EXAMPLE_NAME} (no config/"
                                        f"{CONFIG_NAME})")


def read_config(path: Path | None = None) -> tuple[dict, str | None]:
    where, note = config_path(path)
    try:
        return json.loads(Path(where).read_text(encoding="utf-8")), note
    except FileNotFoundError:
        raise EvalsError(f"no evals config at {where}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EvalsError(f"the evals config cannot be read ({type(exc).__name__})") from None


def load_fees(path: Path | None = None) -> tuple[FeeSchedule, str | None]:
    config, note = read_config(path)
    fees = parse_fees(config)
    if note:
        note += f", fee rates as of {fees.as_of}"
    return fees, note


# ---- Claude and data costs (#334 decision 4: cost coverage) ---------------------------

PRICE_KINDS = {"input_tokens": "input", "output_tokens": "output",
               "cache_creation_input_tokens": "cache_write",
               "cache_read_input_tokens": "cache_read"}


@dataclass(frozen=True)
class Costs:
    """The monthly data fee and the Claude price table (USD per million tokens by model
    and kind), with its as-of date. Never hard-coded: config/evals.json or the example."""
    data_per_month: Decimal
    prices_as_of: str
    prices: dict[str, dict[str, Decimal]]

    def tokens_cost(self, by_model: dict[str, dict[str, int]]) -> tuple[Decimal, list[str]]:
        """(the USD cost of `by_model` tokens, the models the table has no price for: their
        tokens are left out, so the cost is then a lower bound)."""
        total, unknown = Decimal(0), []
        for model, kinds in by_model.items():
            table = self.prices.get(model)
            if table is None:
                unknown.append(model)
                continue
            for kind, n in kinds.items():
                total += Decimal(n) * table[PRICE_KINDS[kind]] / MILLION
        return total, sorted(unknown)


def parse_costs(config: dict) -> Costs:
    data = config.get("data") if isinstance(config, dict) else None
    prices = config.get("claude_prices") if isinstance(config, dict) else None
    if not isinstance(data, dict) or not isinstance(prices, dict) \
            or not isinstance(prices.get("usd_per_million"), dict) \
            or not prices["usd_per_million"]:
        raise EvalsError("the evals config needs 'data' and 'claude_prices'")
    table: dict[str, dict[str, Decimal]] = {}
    for model, row in prices["usd_per_million"].items():
        if not isinstance(row, dict) or set(row) != set(PRICE_KINDS.values()):
            raise EvalsError(f"the price of {str(model)[:40]} needs exactly "
                             + ", ".join(PRICE_KINDS.values()))
        table[str(model)] = {k: _rate(v, f"{model} {k}") for k, v in row.items()}
    return Costs(_rate(data.get("usd_per_month"), "usd_per_month"),
                 str(prices.get("as_of") or "unknown"), table)


def load_costs(path: Path | None = None) -> tuple[Costs, str | None]:
    config, note = read_config(path)
    costs = parse_costs(config)
    if note:
        note += f", Claude prices as of {costs.prices_as_of}"
    return costs, note
