"""p21 DIPBUY: calendar/clock, engine-parity rules, one decision per NY session, separate files,
fail-closed paths, enforce impossible without an EA close path, gate profile keeps account guards."""
import datetime as dt
import json
import math

import pytest

from abutron.agent import dipbuy as D

OFF_W = 7200        # FP server offset in NY winter (EST + 7h)
# 2026-12-01 15:55:30 New York (EST) = 20:55:30 UTC
NOW = dt.datetime(2026, 12, 1, 20, 55, 30, tzinfo=dt.timezone.utc).timestamp()


# ------------------------------------------------------------ calendar / clock
def test_nyse_calendar_2026():
    h = {str(x) for x in D.nyse_holidays(2026)}
    assert {"2026-01-01", "2026-04-03", "2026-07-03", "2026-11-26", "2026-12-25"} <= h
    assert D.is_half_day(dt.date(2026, 11, 27)) and D.is_half_day(dt.date(2026, 12, 24))
    assert not D.is_trading_day(dt.date(2026, 11, 26)) and D.is_trading_day(dt.date(2026, 12, 1))
    assert not D.is_half_day(dt.date(2026, 12, 1))


def test_offset_and_window_follow_new_york_dst():
    assert D.offset_ok(7200, NOW)                     # Dec: EST, server UTC+2
    jul = dt.datetime(2026, 7, 1, 19, 55, 10, tzinfo=dt.timezone.utc).timestamp()   # 15:55 EDT
    assert D.offset_ok(10800, jul) and not D.offset_ok(7200, jul)
    assert D.in_window(NOW) and D.in_window(jul)
    # 15:55 NY is 22:55 SAST in NY winter but 21:55 SAST in NY summer
    assert not D.in_window(NOW - 60) and not D.in_window(NOW + 4 * 60)


# ------------------------------------------------------------ rules
def _f(**kw):
    base = dict(close=100.0, high=101.0, low=99.0, n=300, rsi2=50.0, sma200=90.0, sma5=100.0,
                atr20=2.0, ibs=0.5)
    base.update(kw)
    return base


def test_entries():
    assert D.mr1_entry(_f(rsi2=9.9)) and not D.mr1_entry(_f(rsi2=10.0))
    assert not D.mr1_entry(_f(rsi2=5.0, sma200=101.0))      # below SMA200
    assert not D.mr1_entry(_f(rsi2=5.0, n=150))             # not enough history
    assert D.mr2_entry(_f(ibs=0.19)) and not D.mr2_entry(_f(ibs=0.2))


def test_exits_order_stop_rule_time():
    pos = {"stop": 94.0}
    assert D.exit_due("MR1", pos, _f(low=93.9, close=101, sma5=100), 1) == "STOP"
    assert D.exit_due("MR1", pos, _f(close=100.5, sma5=100.0), 1) == "CLOSE_GT_SMA5"
    assert D.exit_due("MR1", pos, _f(close=99.0, sma5=100.0), 9) is None
    assert D.exit_due("MR1", pos, _f(close=99.0, sma5=100.0), 10) == "TIME_10"
    assert D.exit_due("MR2", {"stop": 0}, _f(), 0) is None
    assert D.exit_due("MR2", {"stop": 0}, _f(), 1) == "NEXT_CLOSE"


def test_rsi2_matches_wilder_reference():
    c = [10, 11, 10.5, 9, 8, 8.5, 7, 6.5]
    r = D.rsi2(c)
    up = dn = None
    for i in range(1, len(c)):
        u, d = max(c[i] - c[i - 1], 0), max(c[i - 1] - c[i], 0)
        up = u if up is None else up + 0.5 * (u - up)
        dn = d if dn is None else dn + 0.5 * (d - dn)
    assert r[-1] == pytest.approx(100 - 100 / (1 + up / dn))
    assert math.isnan(r[0])


def _hist(n=260, start=100.0):
    return [(start + i * 0.1, start + i * 0.1 + 1, start + i * 0.1 - 1, start + i * 0.1) for i in range(n)]


def test_decide_symbol_mr1_mr2_stack_then_exit_no_same_day_reentry():
    h = _hist()
    last = h[-1][3]
    drop = [(last, last, last - 6, last - 5.8)]           # sharp dip, closes near the low
    book = {}
    ent, ex, f = D.decide_symbol("US30", h + drop, "2026-12-01", book, spread=1.0)
    assert {e["arm"] for e in ent} == {"MR1", "MR2"} and ex == []
    assert ent[0]["R_points"] == pytest.approx(2 * f["atr20"])
    for e in ent:
        book.setdefault("US30", {})[e["arm"]] = {"entry_date": "2026-12-01", "entry_price": e["price"],
                                                "stop": e["price"] - e["stop_dist"], "R_points": e["R_points"]}
    up = [(last - 5.8, last + 2, last - 5.9, last + 1.5)]   # rebound above SMA5, IBS high
    ent2, ex2, _ = D.decide_symbol("US30", h + drop + up, "2026-12-02", book, spread=1.0)
    assert {x["arm"]: x["reason"] for x in ex2} == {"MR1": "CLOSE_GT_SMA5", "MR2": "NEXT_CLOSE"}
    assert ent2 == [] and book["US30"] == {}


def test_no_reentry_on_exit_day_even_if_signal():
    h = _hist()
    last = h[-1][3]
    book = {"US30": {"MR2": {"entry_date": "2026-11-30", "entry_price": last, "stop": 0, "R_points": 4}}}
    weak = [(last, last + 1, last - 3, last - 2.9)]           # IBS < 0.2 again
    ent, ex, _ = D.decide_symbol("US30", h + weak, "2026-12-01", book, spread=1.0)
    assert [x["arm"] for x in ex] == ["MR2"] and all(e["arm"] != "MR2" for e in ent)


def test_spread_guard():
    h = _hist()
    last = h[-1][3]
    ent, _, f = D.decide_symbol("US30", h + [(last, last, last - 6, last - 5.8)], "2026-12-01", {}, spread=6.1)
    assert ent == [] and f["skip"] == "SPREAD_GT_3X_NORMAL"


# ------------------------------------------------------------ full pass with a fake V307 export
class FakeAdapter:
    files = ""


def _v307_text(sym, now_utc, off, n_days=8, dip=True):
    """H1 rows 09:00..15:00 NY for the last n_days sessions + today's H1 09..14 and M5 15:00..15:50."""
    rows = []
    today = D.ny_clock(now_utc).date()
    days, d = [], today - dt.timedelta(days=1)
    while len(days) < n_days:
        if D.is_trading_day(d) and not D.is_half_day(d):
            days.append(d)
        d -= dt.timedelta(days=1)
    days = sorted(days)
    px = 50000.0
    def ts(day, hh, mm=0):
        ny = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=D.NY_TZ)
        return int(ny.timestamp()) + off
    for day in days:
        for hh in range(9, 16):
            rows.append((sym, "H1", ts(day, hh), px, px + 50, px - 50, px + 10)); px += 10
    for hh in range(9, 15):
        lo = px - 65 if dip else px - 50
        rows.append((sym, "H1", ts(today, hh), px, px + 20, lo, px - (60 if dip else -5))); px -= (60 if dip else -5)
    for mm in range(0, 55, 5):
        rows.append((sym, "M5", ts(today, 15, mm), px, px + 5, px - 5, px - (5 if dip else -1))); px -= (5 if dip else -1)
    lines = ["ABUTRON_FP_BARS_V1", "N", "HB", "S", "L", "DEMO", str(int(now_utc))]
    for sym_, tf, t, o, h, l, c in rows:
        lines.append("\t".join([sym_, sym_, tf, str(t), str(o), str(max(o, h, c)), str(min(o, l, c)), str(c)]))
    lines.append("END\t" + str(len(lines) - 7))
    return "\n".join(lines), px


def _seed_store(store_dir, sym, today, n=240, base=40000.0):
    days, d = {}, today - dt.timedelta(days=20)
    while len(days) < n:
        if D.is_trading_day(d):
            p = base + len(days) * 20
            days[d.isoformat()] = [p, p + 60, p - 60, p + 10, "H4"]
        d -= dt.timedelta(days=1)
    D.DailyStore(store_dir).save(sym, days)


def _env(tmp_path, monkeypatch, mode="shadow"):
    monkeypatch.setenv("ABUTRON_DIPBUY_MODE", mode)
    monkeypatch.setenv("ABUTRON_DIPBUY_STORE", str(tmp_path / "store"))
    monkeypatch.setenv("ABUTRON_DIPBUY_SYMBOLS", "US30")
    monkeypatch.delenv("ABUTRON_DIPBUY_EA_CAPS", raising=False)
    root = tmp_path / "data"
    root.mkdir()
    _seed_store(tmp_path / "store", "US30", D.ny_clock(NOW).date())
    return root


def test_full_pass_shadow_signal_files_and_once_per_session(tmp_path, monkeypatch):
    root = _env(tmp_path, monkeypatch)
    text, px = _v307_text("US30", NOW, OFF_W)
    reader = lambda ad: (text, "sha", OFF_W)
    specs = {"US30": {"bid": px, "ask": px + 1.4}}
    c, info = D.dipbuy_candidates(FakeAdapter(), specs, data_root=str(root), now=NOW, v307_reader=reader)
    assert info["symbols"]["US30"]["decision"].startswith("SIGNAL_"), info
    assert c and all(k["strategy"].startswith("DIPBUY_") and k["comment"].startswith("DIPBUY")
                     and k["magic"] in (7701001, 7701002) and k["direction"] == "BUY" for k in c)
    assert all(k["stop_loss"] < k["price"] < k["take_profit"] for k in c)
    assert (root / "dipbuy-decisions.jsonl").exists() and (root / "dipbuy-state.json").exists()
    assert not (root / "trend-h4-decisions.jsonl").exists() and not (root / "trend-h4-state.json").exists()
    c2, info2 = D.dipbuy_candidates(FakeAdapter(), specs, data_root=str(root), now=NOW + 60, v307_reader=reader)
    assert c2 == [] and info2["symbols"]["US30"]["decision"] == "ALREADY_DECIDED"


def test_outside_window_off_mode_and_offset_mismatch(tmp_path, monkeypatch):
    root = _env(tmp_path, monkeypatch)
    text, px = _v307_text("US30", NOW, OFF_W)
    specs = {"US30": {"bid": px, "ask": px + 1}}
    c, info = D.dipbuy_candidates(FakeAdapter(), specs, data_root=str(root), now=NOW - 3600,
                                  v307_reader=lambda a: (text, "s", OFF_W))
    assert c == [] and info["decision"] == "OUTSIDE_1555_NY_WINDOW"
    c, info = D.dipbuy_candidates(FakeAdapter(), specs, data_root=str(root), now=NOW,
                                  v307_reader=lambda a: (text, "s", 10800))
    assert c == [] and info["error"] == "DIPBUY_SERVER_NOT_NY_PLUS_7"
    monkeypatch.setenv("ABUTRON_DIPBUY_MODE", "off")
    c, info = D.dipbuy_candidates(FakeAdapter(), specs, data_root=str(root), now=NOW)
    assert c == [] and info["mode"] == "off"


def test_half_day_skipped(tmp_path, monkeypatch):
    root = _env(tmp_path, monkeypatch)
    half = dt.datetime(2026, 11, 27, 20, 55, 30, tzinfo=dt.timezone.utc).timestamp()
    c, info = D.dipbuy_candidates(FakeAdapter(), {"US30": {"bid": 1, "ask": 1}}, data_root=str(root), now=half,
                                  v307_reader=lambda a: ("", "s", OFF_W))
    assert c == [] and info["decision"] == "US_HALF_DAY_SKIP"


def test_missing_live_bar_fails_closed(tmp_path, monkeypatch):
    root = _env(tmp_path, monkeypatch)
    text, px = _v307_text("US30", NOW, OFF_W)
    text = "\n".join(l for l in text.splitlines() if "\tM5\t" not in l)
    text = "\n".join(text.splitlines()[:-1] + ["END\t" + str(len(text.splitlines()) - 8)])
    c, info = D.dipbuy_candidates(FakeAdapter(), {"US30": {"bid": px, "ask": px + 1}}, data_root=str(root),
                                  now=NOW, v307_reader=lambda a: (text, "s", OFF_W))
    assert c == [] and info["symbols"]["US30"]["decision"] == "FAIL_CLOSED_NO_LIVE_BAR"


def test_enforce_is_impossible_in_p21(monkeypatch):
    monkeypatch.delenv("ABUTRON_DIPBUY_EA_CAPS", raising=False)
    assert D.enforce_ready_full() == (False, "DIPBUY_EA_EXIT_PATH_MISSING")
    monkeypatch.setenv("ABUTRON_DIPBUY_EA_CAPS", "CLOSE,MAGIC")
    assert D.enforce_ready_full() == (False, "DIPBUY_CLOSE_DISPATCH_NOT_IMPLEMENTED")


def test_sizing_never_above_effective_cap(monkeypatch):
    monkeypatch.delenv("ABUTRON_DIPBUY_RISK_PER_R_PCT", raising=False)
    assert D.sizing_pct({"stop_R": 1.5}, 0.002, 0.75) == (pytest.approx(0.0015), True)
    assert D.sizing_pct({"stop_R": 1.5}, 0.01) == (pytest.approx(0.0075), False)
    monkeypatch.setenv("ABUTRON_DIPBUY_RISK_PER_R_PCT", "5")     # out of bounds -> 0.5 %
    assert D.sizing_pct({"stop_R": 1.5}, 0.01)[0] == pytest.approx(0.0075)


def test_drop_unsent_removes_enforce_book_entry_only(tmp_path):
    p = tmp_path / "dipbuy-state.json"
    p.write_text(json.dumps({"book": {"US30": {"MR1": {"candidate_id": "x"}}}}))
    D.drop_unsent(str(tmp_path), {"dipbuy_mode": "shadow", "symbol": "US30", "dipbuy_arm": "MR1", "candidate_id": "x"}, "r")
    assert "MR1" in json.loads(p.read_text())["book"]["US30"]
    D.drop_unsent(str(tmp_path), {"dipbuy_mode": "enforce", "symbol": "US30", "dipbuy_arm": "MR1", "candidate_id": "x"}, "r")
    assert json.loads(p.read_text())["book"]["US30"] == {}


# ------------------------------------------------------------ gate profile
import importlib.util as _ilu
import pathlib as _pl
_spec = _ilu.spec_from_file_location("_eqg_t2", _pl.Path(__file__).with_name("test_entry_quality_gate.py"))
_eqg = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_eqg)


def test_gate_dipbuy_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("ABUTRON_DIPBUY_SYMBOLS", "XAUUSD.r")
    gate = _eqg._gate(tmp_path, "enforce", positions=[_eqg.POS], arm=False)
    gate.cfg.watch_only_symbols = ("XAUUSD.r", "EURUSD.r")
    # brain candidate: watch-only + same-side-open block it
    block, dec, _ = gate.check({"symbol": "XAUUSD.r", "direction": "BUY"})
    assert block and "WATCH_ONLY_SYMBOL" in dec.reasons
    # DIPBUY on its own symbol: watch-only of the other strategies dropped, account guard kept
    block, dec, _ = gate.check({"symbol": "XAUUSD.r", "direction": "BUY", "strategy": "DIPBUY_MR2"})
    assert block and dec.reasons == ["SAME_SYMBOL_SIDE_ALREADY_OPEN"]
    # ...relaxed only when the open position is DIPBUY's other arm
    block, dec, _ = gate.check({"symbol": "XAUUSD.r", "direction": "BUY", "strategy": "DIPBUY_MR2",
                                "dipbuy_stack_ok": True})
    assert not block and dec.allow
    # not a DIPBUY symbol -> still watch-only
    block, dec, _ = gate.check({"symbol": "EURUSD.r", "direction": "BUY", "strategy": "DIPBUY_MR1"})
    assert block and "WATCH_ONLY_SYMBOL" in dec.reasons


# ------------------------------------------------------------ runtime wiring (shadow / enforce)
from abutron.agent import runtime as RT


class _Ev:
    def __init__(self):
        self.ev = []

    def append(self, e):
        self.ev.append(e)


def _evd(e):
    return e if isinstance(e, dict) else getattr(e, "__dict__", {})


class _DB:
    def __init__(self):
        self.added = []
        self.event_log = _Ev()

    def add_candidate(self, row):
        self.added.append(row)
        return True


def _us30_spec():
    return {"symbol": "US30", "bid": 50000.0, "ask": 50001.4, "tick_age_ms": 500, "tick_size": 0.01,
            "point": 0.01, "min_lots": 0.01, "max_lots": 200.0, "volume_step": 0.01,
            "stops_level_points": 0, "freeze_level_points": 0, "broker_tick_value_loss": 0.01,
            "pnl_probe_displacement_ticks": 1000, "buy_probe_native_ordercalcprofit_usd": -0.1,
            "sell_probe_native_ordercalcprofit_usd": -0.1}


def _rt(monkeypatch, mode):
    db = _DB()
    monkeypatch.setattr(RT, "engine_db", db)
    monkeypatch.setattr(RT, "_load_account", lambda cid: {
        "connection_id": cid, "broker": "FP Markets", "environment": "demo", "effective_on": 1,
        "equity": 100000.0, "per_trade_risk_pct": 0.2, "mt5_login": 1, "server": "S"})
    monkeypatch.setattr(RT, "run_shadow_decision_pass", lambda *a, **k: {"candidates": [], "decision_mode": "X"})
    monkeypatch.setenv("ABUTRON_DIPBUY_MODE", mode)
    monkeypatch.setenv("ABUTRON_WATCH_ONLY_SYMBOLS", "US30,BTCUSD")
    monkeypatch.setenv("ABUTRON_RISK_FRACTION_FLAT", "0.75")
    monkeypatch.delenv("ABUTRON_ENTRY_QUALITY_GATE", raising=False)
    monkeypatch.delenv("ABUTRON_STRATEGY", raising=False)
    monkeypatch.delenv("ABUTRON_DIPBUY_EA_CAPS", raising=False)
    cand = {"symbol": "US30", "direction": "BUY", "conviction": 1.0, "candidate_id": "c1",
            "timeframe": "D1CASH", "bar_open": "2026-12-01T15:55-NY:MR1", "price": 50001.4,
            "stop_loss": 50001.4 - 2400, "take_profit": 50001.4 + 12000, "risk_fraction": 1.0,
            "agent_votes": {}, "strategy": "DIPBUY_MR1", "dipbuy_arm": "MR1", "magic": 7701001,
            "comment": "DIPBUY_MR1", "rr": 5.0, "stop_dist": 2400.0, "R_points": 1600.0, "stop_R": 1.5,
            "dipbuy_mode": mode}
    monkeypatch.setattr(D, "dipbuy_candidates", lambda ad, specs: ([dict(cand)], {"decision": "T"}))
    monkeypatch.setattr(D, "drop_unsent", lambda *a, **k: None)
    log = _Ev()
    res = RT._run_native_agentic_pass("cid", broker="FP Markets", engine=object(), adapter=object(),
                                      dispatcher=object(), event_log=log,
                                      native_specs={"US30": _us30_spec()}, owner_open_risk_usd=0.0,
                                      owner_equity_usd=100000.0)
    return res, db, [_evd(e) for e in log.ev], log


def _types(evs):
    return [str(e.get("event_type") or e.get("type") or e.get("kind") or "") for e in evs]


def test_runtime_shadow_sizes_but_never_persists(monkeypatch):
    res, db, evs, log = _rt(monkeypatch, "shadow")
    assert db.added == []
    flat = json.dumps([e for e in evs], default=str)
    assert "agentic.dipbuy_shadow" in flat and "DIPBUY_MR1_SHADOW" in flat
    assert "WATCH_ONLY_SYMBOL" not in flat                       # DIPBUY trades US30 despite trend watch-only
    sh = [e for e in evs if "agentic.dipbuy_shadow" in json.dumps(e, default=str)][0]
    payload = sh.get("payload") or {}
    # 0.2 % CRM cap x 0.75 flat = 0.15 % of 100k = $150 max stop risk (spec wants 0.75 %)
    assert payload["capped_by_crm"] is True and payload["stop_risk_usd"] <= 150.0 + 1e-6
    assert payload["magic"] == 7701001 and payload["comment"] == "DIPBUY_MR1"


def test_runtime_enforce_blocks_without_exit_path(monkeypatch):
    res, db, evs, log = _rt(monkeypatch, "enforce")
    assert db.added == []
    flat = json.dumps(evs, default=str)
    assert "agentic.dipbuy_blocked" in flat and "DIPBUY_EA_EXIT_PATH_MISSING" in flat


def test_seed_from_h4_maps_ny_summer_and_winter_bars():
    """Regression (p21 seed bug): history must map with server = NY+7 at all times, not today's offset."""
    import datetime as _dt
    from abutron.agent import dipbuy as _d
    bars = []
    for day in (_dt.date(2026, 7, 15), _dt.date(2026, 12, 2)):     # NY summer + NY winter
        for srv_h in (16, 20):                                      # 09:00 / 13:00 NY
            t = int(_dt.datetime(day.year, day.month, day.day, srv_h, tzinfo=_dt.timezone.utc).timestamp())
            bars.append((t, 1.0, 2.0, 0.5, 1.5))
    for off in (7200, 10800):
        out = _d.seed_from_h4(bars, off)
        assert sorted(out) == ["2026-07-15", "2026-12-02"], (off, sorted(out))
