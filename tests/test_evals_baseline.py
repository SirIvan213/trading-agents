"""B0, the rules-only baseline (#334 section 2, Phase 6 PR 4). Small synthetic bars and
journal copies; the network is blocked and nothing is fetched."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

import evals.baseline as b0
from evals.barcache import MINUTE, NY, OPEN, Bar, BarCache
from evals.costs import CONFIG_DIR, EXAMPLE_NAME, load_fees
from tests.evals_helpers import write_copy
from tools.config import load_limits

D = Decimal
EXAMPLE = CONFIG_DIR / EXAMPLE_NAME
TUE = date(2026, 12, 29)
EARLY = date(2026, 11, 27)


def limits():
    """The example limits: entry window 09:45-15:30, flat-by 15:55, max loss 50.00, max
    position 3000.00, 3 trades and 1 open position a day, slippage 0.10%."""
    return load_limits()


def fees():
    return load_fees(EXAMPLE)[0]


def ny(day: date, hhmm: str, second: int = 0) -> datetime:
    return datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(),
                            tzinfo=NY).replace(second=second)


def raw(when: datetime, o, h, low, c, v: int = 1000) -> dict:
    return {"t": when.astimezone(UTC).isoformat().replace("+00:00", "Z"), "o": str(o),
            "h": str(h), "l": str(low), "c": str(c), "v": v}


def flat(day: date, hhmm: str, price, n: int = 1) -> list[dict]:
    t0 = ny(day, hhmm)
    return [raw(t0 + timedelta(minutes=i), price, price, price, price) for i in range(n)]


def bar(day: date, hhmm: str, o, h, low, c) -> dict:
    return raw(ny(day, hhmm), o, h, low, c)


def bars_of(rows: list[dict]) -> list[Bar]:
    from evals.barcache import parse
    return parse(rows)


def session_bars(day: date = TUE) -> list[dict]:
    """09:30-10:29: a 15-minute opening range between 99.50 and 100.50, then a steady
    climb of 0.02 a minute (a valid orb plan at 10:00, not extended)."""
    out, p = [], D("100.00")
    t0 = ny(day, "09:30")
    for i in range(60):
        if i < 15:
            c = D("100.10") if i % 2 else D("99.90")
            h = D("100.50") if i == 3 else D("100.20")
            low = D("99.50") if i == 5 else D("99.80")
            out.append(raw(t0 + timedelta(minutes=i), "100.00", h, low, c))
        else:
            out.append(raw(t0 + timedelta(minutes=i), p, p + D("0.07"), p - D("0.05"),
                           p + D("0.02")))
            p += D("0.02")
    return out


@pytest.fixture
def cache(tmp_path) -> BarCache:
    return BarCache(tmp_path / "cache")


# ---- the plan menu and the choice ----------------------------------------------------

def test_price_levels_is_the_agents_copy():
    from agents.tool_registry import price_levels as agents_levels
    summary = {"session_low": "99.505", "session_high": "101.239", "last_close": "100.3",
               "vwap": "100.0712", "opening_range": {"low": "99.5", "high": "100.5"}}
    assert b0.price_levels(summary) == agents_levels(summary)
    assert b0.price_levels({**summary, "opening_range": None, "vwap": None}) == \
        agents_levels({**summary, "opening_range": None, "vwap": None})


def test_level_tries_skip_the_entry_and_name_a_shared_price_by_its_first_level():
    levels = {"session_low": "99.50", "session_high": "101.00", "last_close": "100.30",
              "or_low": "99.50", "or_high": "101.00", "vwap": "100.30"}
    assert b0.level_tries(levels) == [("session_low", D("99.50")),
                                      ("session_high", D("101.00"))]


def test_the_menu_uses_completed_bars_only_and_the_tools_plans():
    bars = bars_of(session_bars())
    now = ny(TUE, "10:00", 3)
    plans, why = b0.menu("NVDA", bars, now, limits())
    assert why is None and plans
    assert {p["entry"] for p in plans} == {"100.30"}  # the 09:59 bar's close, not 10:00's
    orb = next(p for p in plans if p["setup"] == "orb")
    assert orb["labels"]["extended"] is False and orb["structure"] == "or_low"
    assert D(orb["reward_to_risk"]) == D(orb["labels"]["suggested_multiple"])
    pick, why = b0.choose(plans)
    assert why is None and pick["setup"] == "orb"  # ties with the session_low level: orb


def test_no_completed_bar_means_no_plan():
    bars = bars_of(session_bars())
    assert b0.menu("NVDA", bars, ny(TUE, "09:30", 30), limits()) == ([],
                                                                     "no completed bar yet")


def plan(setup="orb", structure="or_low", multiple="2", risk="1.00", extended=False,
         width=True) -> dict:
    return {"ok": True, "setup": setup, "structure": structure, "entry": "100.00",
            "stop": str(D("100.00") - D(risk)), "target": "102.00", "risk_per_share": risk,
            "reward_to_risk": multiple,
            "labels": {"extended": extended, "stop_within_max_width": width,
                       "suggested_multiple": multiple, "atr_5m_provisional": False}}


def test_every_plan_extended_or_unknown_is_a_pass():
    why = "PASS: every plan extended or its extension unknown"
    assert b0.choose([plan(extended=True), plan(extended=None)]) == (None, why)
    assert b0.choose([]) == (None, "no valid plan")


def test_the_choice_and_its_tie_breaks():
    best = plan("level", "vwap", multiple="2.5")
    assert b0.choose([plan(multiple="2"), best, plan(multiple="3", extended=True)])[0] is best
    wide = plan(multiple="2", width=False, risk="0.50")
    narrow = plan("level", "vwap", multiple="2", width=True, risk="0.90")
    assert b0.choose([wide, narrow])[0] is narrow  # stop within the max width first
    small = plan("level", "vwap", risk="0.80")
    assert b0.choose([plan(risk="0.90"), small])[0] is small  # then the smaller risk
    orb = plan()
    assert b0.choose([plan("level", "session_low"), orb])[0] is orb  # then orb
    a, z = plan("level", "or_high"), plan("level", "session_low")
    assert b0.choose([z, a])[0] is a  # then the level's name


# ---- the fill simulation -------------------------------------------------------------

def sim(rows, sent=None, limit="100.10", stop="99.00", target="102.00", day=TUE):
    return b0.simulate(bars_of(rows), sent or ny(day, "10:00", 3), D(limit), D(stop),
                       D(target), day, limits())


def test_no_fill_when_the_next_bar_stays_above_the_limit():
    rows = [bar(TUE, "10:00", 100, 100, 95, 100), bar(TUE, "10:01", 100.2, 100.5, 100.11,
                                                       100.3)]
    assert sim(rows) == (None, None)  # 10:00 started before the order: only 10:01 counts


def test_the_fill_bar_can_stop_but_not_target():
    rows = [bar(TUE, "10:01", 100, 103, 98.5, 100)] + flat(TUE, "15:55", 100)
    fill, out = sim(rows)
    assert fill.ts == ny(TUE, "10:01") and (out.reason, out.price) == ("stop", D("99.00"))
    rows = [bar(TUE, "10:01", 100, 103, 99.5, 100)] + flat(TUE, "15:55", 100.5)
    assert sim(rows)[1] == b0.Exit(ny(TUE, "15:55"), D("100.5"), "flatten")


def test_a_gap_below_the_stop_fills_at_the_open_and_a_tie_is_the_stop():
    rows = [bar(TUE, "10:01", 100, 100, 100, 100), bar(TUE, "10:02", 98.2, 98.5, 98, 98.4)]
    assert sim(rows)[1] == b0.Exit(ny(TUE, "10:02"), D("98.2"), "stop")
    rows = [bar(TUE, "10:01", 100, 100, 100, 100), bar(TUE, "10:02", 100, 103, 98.9, 101)]
    assert sim(rows)[1].reason == "stop"


def test_the_target_needs_a_trade_through_it():
    rows = [bar(TUE, "10:01", 100, 100, 100, 100), bar(TUE, "10:02", 101, 102, 101, 102),
            bar(TUE, "10:03", 102, 102.01, 101.5, 102)]
    assert sim(rows)[1] == b0.Exit(ny(TUE, "10:03"), D("102.00"), "target")


def test_the_flat_by_exit_and_an_early_close():
    rows = [bar(TUE, "10:01", 100, 100, 100, 100)] + flat(TUE, "15:54", 100.4, 3)
    assert sim(rows)[1] == b0.Exit(ny(TUE, "15:55"), D("100.4"), "flatten")
    rows = [bar(EARLY, "10:01", 100, 100, 100, 100), bar(EARLY, "12:55", 101, 101, 101, 101),
            bar(EARLY, "12:56", 99, 99, 98, 98)]  # after the early flat-by: never seen
    assert sim(rows, day=EARLY)[1] == b0.Exit(ny(EARLY, "12:55"), D("101"), "flatten")
    late = [bar(TUE, "15:56", 100, 100, 100, 100)]
    assert sim(late) == (None, None)  # the next bar is after the flat-by: no fill


# ---- cycles, picks and the day state -------------------------------------------------

def scan(when: datetime, *symbols: str, ok: bool = True) -> dict:
    return {"status": "run_day_scan", "at": when.isoformat(), "ok": ok,
            "candidates": list(symbols)}


def test_only_cycle_scans_in_the_entry_window_count():
    entries = [scan(ny(TUE, "09:40"), "PRE"), scan(ny(TUE, "09:45"), "a", "B"),
               scan(ny(TUE, "09:50"), "X", ok=False), scan(ny(TUE, "15:30"), "LATE"),
               scan(ny(date(2026, 12, 26), "10:00"), "SAT"), {"status": "run_day_scan"}]
    assert b0.cycle_scans(entries, limits()) == [(ny(TUE, "09:45"), ["A", "B"])]


def test_picks_skip_symbols_already_evaluated_and_stop_at_the_cap():
    entries = [scan(ny(TUE, "09:45"), "A", "B", "C"), scan(ny(TUE, "09:50"), "A", "C", "D"),
               scan(ny(TUE, "09:55"), "E", "F"), scan(ny(TUE + timedelta(1), "09:45"), "A")]
    p = b0.picks(entries, limits(), per_cycle=2, max_decisions=5)
    assert [(d.day, s) for d, _, s in p.evaluations] == [
        (29, "A"), (29, "B"), (29, "C"), (29, "D"), (29, "E"), (30, "A")]
    assert (p.days, p.cycles, p.capped) == (2, 4, 1)  # F: the cap


def trade_row(symbol, exited, gross, reason="target", max_loss="30.00"):
    return {"symbol": symbol, "exited_at": exited, "gross_pnl": D(gross),
            "exit_reason": reason, "max_loss": D(max_loss)}


def test_the_day_state_follows_journal_log():
    trades = [trade_row("A", ny(TUE, "10:10"), "-20.00", "stop"),
              trade_row("B", ny(TUE, "10:30"), "15.00"),
              trade_row("C", ny(TUE, "11:00"), "-5.00", "flatten", max_loss="40.00")]
    s = b0.day_state(trades, 4, ny(TUE, "10:40"))
    assert (s.trades_today, s.open_positions) == (4, 1)
    assert s.realized_loss_today == D("20.00")  # a win never offsets a loss
    assert s.risk_used_today == D("60.00")  # 20 lost + C's max loss while open
    assert s.stopped_out_symbols == frozenset({"A"})
    assert b0.day_state(trades, 4, ny(TUE, "10:10", 59)).open_positions == 3  # its bar ends


# ---- the day loop --------------------------------------------------------------------

@pytest.fixture
def fixed_plan(monkeypatch):
    """Every candidate gets the same tool plan: entry 100.00, stop 99.00, target 101.00, so
    the allowance is 0.10 and size_position gives 29 shares (the 3000.00 position cap)."""
    p = {**plan(multiple="1"), "target": "101.00", "reward_to_risk": "1.00"}
    monkeypatch.setattr(b0, "menu", lambda symbol, bars, now, limits: ([dict(p)], None))
    return p


def a_trade_day(cache, *symbols):
    for s in symbols:
        cache.save(MINUTE, s, TUE, [bar(TUE, "10:01", 100, 100.5, 100, 100.4),
                                    bar(TUE, "10:05", 100.4, 101.5, 100.3, 101.2)]
                   + flat(TUE, "15:55", 101))


def test_one_trade_its_money_and_the_one_position_limit(cache, fixed_plan):
    a_trade_day(cache, "AAA", "BBB")
    res = b0.run([scan(ny(TUE, "10:00", 3), "AAA", "BBB")], cache, limits(), fees())
    assert len(res.trades) == 1
    t = res.trades[0]
    assert (t["symbol"], t["shares"], t["fill"], t["exit_reason"], t["exit"]) == (
        "AAA", 29, D("100.10"), "target", D("101.00"))
    assert t["gross_pnl"] == D("26.10")  # 29 x (101.00 - 100.10)
    assert t["net_pnl"] == D("26.02")  # sell fees: SEC 0.07, TAF 0.01
    assert t["r_net"] == D("0.8972")  # 26.02 / (29 x 1.00)
    assert t["max_loss"] == D("31.90")  # 29 x (1.00 + 0.10)
    assert res.evaluated == {(TUE, "AAA"), (TUE, "BBB")}
    [(why, n)] = res.refused.items()
    assert n == 1 and why.startswith("risk_check:") and "open position" in why


def test_the_median_fill_is_capped_to_the_allowance(cache, fixed_plan):
    a_trade_day(cache, "AAA")
    entries = [scan(ny(TUE, "10:00", 3), "AAA")]
    for median, fill in (("0.03", "100.03"), ("0.50", "100.10"), ("-0.20", "100.00")):
        res = b0.run(entries, cache, limits(), fees(), fill=b0.MEDIAN,
                     median_slippage=D(median))
        assert res.trades[0]["fill"] == D(fill)


def test_unfilled_orders_use_the_day_s_trade_slots(cache, fixed_plan):
    for s in ("A", "B", "C", "D"):  # never trades at or below 100.10
        cache.save(MINUTE, s, TUE, flat(TUE, "10:01", 100.5, 30))
    entries = [scan(ny(TUE, "10:00", 3), "A", "B"), scan(ny(TUE, "10:05", 3), "C", "D")]
    res = b0.run(entries, cache, limits(), fees())
    assert res.trades == []
    assert res.refused["sent, no fill: the next bar did not trade at or below the limit"] == 3
    assert any("3 trades today" in why for why in res.refused)  # D: max_trades_per_day


def test_a_recorded_event_gate_is_respected_and_others_are_assumed_clear(cache, fixed_plan):
    a_trade_day(cache, "AAA", "BBB")
    entries = [scan(ny(TUE, "10:00", 3), "BBB", "AAA"),
               {"status": "no_order", "run_id": "r1", "symbol": "bbb",
                "checked_at": ny(TUE, "10:02").isoformat(),
                "gate": {"status": "EVENT", "reason": "earnings today"}}]
    res = b0.run(entries, cache, limits(), fees())
    assert res.refused == {"event gate EVENT (recorded)": 1}
    assert res.assumed_gates == 1 and [t["symbol"] for t in res.trades] == ["AAA"]


def test_missing_bars_are_listed(cache, fixed_plan):
    res = b0.run([scan(ny(TUE, "10:00", 3), "ZZZ")], cache, limits(), fees())
    assert res.missing == {(MINUTE, "ZZZ", TUE)} and res.trades == []


# ---- the report and the command ------------------------------------------------------

def agent_pass(symbol: str, when: datetime) -> dict:
    return {"status": "pass", "run_id": "0000000000000001", "symbol": symbol,
            "forced_pass": False, "checked_at": when.isoformat()}


def test_the_command_end_to_end_with_the_real_tools(tmp_path, cache, capsys):
    cache.save(MINUTE, "AAA", TUE, session_bars() + flat(TUE, "15:55", 100.9))
    entries = [{"status": "run_day_start", "at": ny(TUE, "09:00").isoformat()},
               scan(ny(TUE, "09:40"), "AAA"), scan(ny(TUE, "10:00", 3), "AAA"),
               agent_pass("AAA", ny(TUE, "10:03"))]
    path = write_copy(tmp_path / "copy", entries)
    out = tmp_path / "out" / "b0.json"
    code = b0.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root), "--json", str(out)])
    text = capsys.readouterr().out
    assert code == 0, text
    assert "B0 over 1 days, 1 cycle scans" in text and "1 evaluated" in text
    assert "on the 1 candidates both evaluated" in text  # the agents' PASS and B0's trade
    assert "AAA orb/or_low" in text
    assert out.is_file()


def test_the_command_exits_3_on_missing_bars(tmp_path, cache, capsys):
    path = write_copy(tmp_path / "copy", [scan(ny(TUE, "10:00", 3), "AAA")])
    code = b0.main(["--journal", str(path), "--config", str(EXAMPLE), "--cache",
                    str(cache.root)])
    assert code == 3 and "evals.bars --baseline --fetch" in capsys.readouterr().out


def test_the_command_refuses_bad_counts(tmp_path):
    path = write_copy(tmp_path / "copy", [])
    with pytest.raises(SystemExit):
        b0.main(["--journal", str(path), "--per-cycle", "0"])


# ---- evals.bars --baseline -----------------------------------------------------------

def test_bars_baseline_asks_for_exactly_the_candidates_b0_evaluates(tmp_path, cache, capsys):
    import evals.bars as eb
    entries = [scan(ny(TUE, "09:40"), "PRE"), scan(ny(TUE, "10:00", 3), "AAA", "BBB", "CCC"),
               scan(ny(TUE, "10:05", 3), "AAA", "DDD")]
    assert eb.baseline_needs(entries, limits()) == [
        (MINUTE, "AAA", TUE), (MINUTE, "BBB", TUE), (MINUTE, "DDD", TUE)]
    assert eb.baseline_needs(entries, limits(), per_cycle=1, max_decisions=1) == [
        (MINUTE, "AAA", TUE)]
    path = write_copy(tmp_path / "copy", entries)
    args = ["--journal", str(path), "--config", str(EXAMPLE), "--cache", str(cache.root)]
    after = datetime(2026, 12, 30, 12, 0, tzinfo=NY)
    assert eb.main(args, now=after) == 3  # SPY's files for the counted day
    assert "missing: 1Min AAA" not in capsys.readouterr().out
    assert eb.main(args + ["--baseline"], now=after) == 3
    out = capsys.readouterr().out
    assert all(f"missing: 1Min {s} 2026-12-29" in out for s in ("AAA", "BBB", "DDD"))
    assert "CCC" not in out and "PRE" not in out


# ---- the review's cases --------------------------------------------------------------

def test_the_next_bar_must_start_before_live_cancels_the_entry():
    rows = [bar(TUE, "10:07", 100, 100, 99.5, 100)] + flat(TUE, "15:55", 101)
    assert sim(rows) == (None, None)  # sent 10:00:03, cancelled unfilled at 10:01:03
    rows = [bar(TUE, "10:01", 100, 100, 99.5, 100)] + flat(TUE, "15:55", 101)
    assert sim(rows)[0] is not None


def test_a_stop_inside_the_flat_by_bar_is_never_reached():
    rows = [bar(TUE, "10:01", 100, 100, 100, 100), bar(TUE, "15:55", 100, 100, 90, 99)]
    assert sim(rows)[1] == b0.Exit(ny(TUE, "15:55"), D("99"), "flatten")


def test_no_cycle_scan_means_no_cycle(cache):
    assert b0.cycle_scans([], limits()) == []
    assert b0.cycle_scans([scan(ny(TUE, "09:40"), "PRE")], limits()) == []
    assert b0.run([], cache, limits(), fees()).trades == []


def test_a_restart_s_pre_scan_inside_the_window_is_not_a_cycle():
    entries = [scan(ny(TUE, "10:12", 5), "PRE1", "PRE2"),  # run_day started at 10:12
               scan(ny(TUE, "10:12", 40), "A", "B"), scan(ny(TUE, "10:17", 40), "C")]
    assert [c[1] for c in b0.cycle_scans(entries, limits())] == [["A", "B"], ["C"]]


def test_a_skipped_symbol_is_neither_picked_nor_an_agent_decision():
    entries = [scan(ny(TUE, "10:00", 3), "SKIP", "A", "B"),
               {"status": "skipped", "run_id": "r9", "symbol": "skip",
                "checked_at": ny(TUE, "09:50").isoformat(), "reason": "listing"}]
    assert [s for _, _, s in b0.picks(entries, limits()).evaluations] == ["A", "B"]
    assert b0.agent_candidates(entries) == set()
    # skipped during the cycle that picked it: it takes that cycle's slot, then never again
    later = [scan(ny(TUE, "10:00", 3), "SKIP", "A", "B"), scan(ny(TUE, "10:05", 3), "SKIP", "C"),
             {"status": "skipped", "run_id": "r9", "symbol": "SKIP",
              "checked_at": ny(TUE, "10:00", 9).isoformat()}]
    assert [s for _, _, s in b0.picks(later, limits()).evaluations] == ["A", "C"]


def test_the_comparison_uses_both_fills_and_leaves_out_missing_bars(tmp_path, cache,
                                                                       fixed_plan):
    from tests.evals_helpers import DAY, trade
    a_trade_day(cache, "AAA")
    agent = trade(DAY, fill="100.02", exits=[("10", "101.00", "target")], pnl="9.80",
                  symbol="AAA", entry="100.00", stop="99.00", target="101.00")
    other = trade(DAY + timedelta(minutes=10), fill="100.00",
                  exits=[("10", "99.00", "stop")], pnl="-10.00", closed_by="stop",
                  symbol="ZZZ", entry="100.00", stop="99.00", target="101.00")
    entries = [scan(ny(TUE, "10:00", 3), "AAA", "ZZZ")] + agent + other
    from evals.source import load
    from evals.trades import build
    src = load(write_copy(tmp_path / "copy", entries))
    led = build(src, fees())
    assert len(led.closed) == 2
    rep = b0.report(src.entries, led.closed, cache, limits(), fees())
    assert rep["missing"] == [(MINUTE, "ZZZ", TUE)]
    at_allow, at_median = rep["vs_agent_at_allowance"], rep["vs_agent_at_median"]
    assert at_allow["candidates"] == at_median["candidates"] == 1  # ZZZ: no bars
    assert (at_allow["agent_n"], at_allow["b0_n"]) == (1, 1)
    assert rep["median_slippage"] == D("0.01")  # the median of 0.02 and 0.00
    assert rep["trades"][0]["fill"] == D("100.10")
    assert at_median["b0_mean_r"] > at_allow["b0_mean_r"]  # a better fill for B0
    text = b0.render(rep)
    assert "B0 at the agent's median fill (like for like)" in text
    assert "B0 at the allowance (worst case for B0)" in text


def test_no_agent_fill_means_no_median_line(cache, fixed_plan):
    a_trade_day(cache, "AAA")
    rep = b0.report([scan(ny(TUE, "10:00", 3), "AAA")], [], cache, limits(), fees())
    assert rep["vs_agent_at_median"] is None
    assert "no agent fills yet" in b0.render(rep)


def test_the_command_refuses_when_trading_is_off(tmp_path, monkeypatch, capsys):
    import dataclasses
    off = dataclasses.replace(limits(), trading_enabled=False)
    monkeypatch.setattr(b0, "load_limits", lambda: off)
    path = write_copy(tmp_path / "copy", [])
    assert b0.main(["--journal", str(path), "--config", str(EXAMPLE)]) == 2
    assert "trading_enabled is not true" in capsys.readouterr().err


# ---- the flat-by exit at the bar's open: the sensitivity line (#363) -----------------

def test_the_open_basis_prices_only_a_flat_by_bar_exit_at_its_open():
    rows = [bar(TUE, "10:01", 100, 100, 100, 100), bar(TUE, "15:55", 100.2, 100.6, 100.1, 100.5)]
    args = (bars_of(rows), ny(TUE, "10:00", 3), D("100.10"), D("99.00"), D("102.00"), TUE,
            limits())
    assert b0.simulate(*args)[1] == b0.Exit(ny(TUE, "15:55"), D("100.5"), "flatten")
    assert b0.simulate(*args, OPEN)[1] == b0.Exit(ny(TUE, "15:55"), D("100.2"), "flatten")
    # no flat-by bar: the last bar's close already is the price at the flat-by, both ways
    rows = [bar(TUE, "10:01", 100, 100, 100, 100), bar(TUE, "15:54", 100.2, 100.6, 100.1, 100.5)]
    args = (bars_of(rows),) + args[1:]
    assert b0.simulate(*args, OPEN)[1] == b0.Exit(ny(TUE, "15:54"), D("100.5"), "flatten")
    # a stop is priced the same on both
    rows = [bar(TUE, "10:01", 100, 100, 100, 100), bar(TUE, "10:02", 98.2, 98.5, 98, 98.4)]
    args = (bars_of(rows),) + args[1:]
    assert b0.simulate(*args, OPEN) == b0.simulate(*args)


def test_the_report_adds_b0_with_flat_by_exits_at_the_open(cache, fixed_plan):
    cache.save(MINUTE, "AAA", TUE, [bar(TUE, "10:01", 100, 100.5, 100, 100.4),
                                    bar(TUE, "15:55", 100.3, 100.9, 100.2, 100.8)])
    rep = b0.report([scan(ny(TUE, "10:00", 3), "AAA")], [], cache, limits(), fees(),
                    resamples=50)
    f = fees()
    close = b0.money(29, D("100.00"), D("99.00"), D("100.10"), D("100.8"), TUE, f)
    at_open = b0.money(29, D("100.00"), D("99.00"), D("100.10"), D("100.3"), TUE, f)
    assert rep["trades"][0]["exit"] == D("100.8")  # the pre-registered close still counts
    assert rep["allowance"]["net_pnl"] == close[1]
    fo = rep["flat_by_open"]
    assert (fo["flatten_exits"], fo["allowance"]["net_pnl"], fo["allowance"]["mean_r"]) == (
        1, at_open[1], at_open[2])
    assert fo["vs_agent_at_median"] is None  # no agent fill, no median line
    text = b0.render(rep)
    assert "Sensitivity (#363, not used by any decision): B0's 1 exits on the flat-by bar" in text
    assert f"at the allowance: net P&L {at_open[1]}, mean R {at_open[2]}" in text
