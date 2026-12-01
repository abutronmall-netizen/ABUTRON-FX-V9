"""Phase 8 (2026-11-26): watch-only oil, FX late block, CORE/FX group limits, shadow windows."""
import datetime as dt
import json

import pytest

from abutron.agent import entry_quality_gate as g

T0 = 1795600000 - 1795600000 % 300
FX = ("EURUSD.r", "GBPUSD.r", "USDJPY.r", "AUDUSD.r", "USDCHF.r", "NZDUSD.r")
CORE = ("XAUUSD.r", "BTCUSD", "US30", "US100", "US500", "GER40")


def bars(closes, step=300, rng=2.0, start=T0):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append((start + i * step, prev, max(prev, c) + rng / 2, min(prev, c) - rng / 2, c))
        prev = c
    return out


UP = bars([3500 + i for i in range(30)])
UP15 = bars([3500 + 3 * i for i in range(20)], step=900, rng=6.0)


def sast(h, m=0):
    """UTC epoch for 2026-11-26 h:m SAST."""
    return dt.datetime(2026, 11, 26, h, m, tzinfo=dt.timezone(dt.timedelta(hours=2))).timestamp()


def env(**kw):
    e = {"ABUTRON_EQ_MODE": "enforce", "ABUTRON_FX_SYMBOLS": ",".join(FX),
         "ABUTRON_WATCH_ONLY_SYMBOLS": "XTIUSD", "ABUTRON_EQ_FX_BLOCK_HOURS": "1",
         "ABUTRON_EQ_FX_BLOCK_START": "19:00", "ABUTRON_EQ_FX_BLOCK_END": "24:00",
         "ABUTRON_EQ_GROUP_LIMITS": "1", "ABUTRON_EQ_CORE_SYMBOLS": ",".join(CORE),
         "ABUTRON_EQ_CORE_MAX_CONCURRENT": "4", "ABUTRON_EQ_CORE_COOLDOWN_MIN": "15",
         "ABUTRON_EQ_FX_MAX_CONCURRENT": "2", "ABUTRON_EQ_SYMBOL_COOLDOWN_MIN": "30",
         "ABUTRON_EQ_MAX_CONCURRENT": "6",
         "ABUTRON_EQ_SHADOW_WINDOWS": ("gold_13_14=XAUUSD.r@13:00-14:00;"
                                       "core_16_17=XAUUSD.r,BTCUSD,US30,US100,US500,GER40@16:00-17:00;"
                                       "btc_19_24=BTCUSD@19:00-24:00")}
    e.update(kw)
    return e


def C(**kw):
    return g.GateConfig.from_env(env(**kw))


def acct(now_utc, open_syms=(), entries=()):
    now_s = now_utc + 7200
    return g.AccountState(now_server=now_s, closed=[], open_pairs=[(s, "BUY") for s in open_syms],
                          sod_balance=100000.0, today_realised=0.0,
                          entries=[dict(sym=s, side="BUY", t=now_s - mins * 60) for s, mins in entries],
                          n_open=len(open_syms), open_syms=list(open_syms))


def ev(sym, now, a=None, cfg=None, side="BUY"):
    cfg = cfg or C()
    return g.evaluate(sym, side, UP, UP15, a if a is not None else acct(now), cfg, now_utc=now)


def test_defaults_off_unchanged():
    c = g.GateConfig.from_env({})
    assert c.watch_only_symbols == () and not c.fx_block_hours and not c.group_limits
    assert c.shadow_windows == () and c.core_cooldown_min < 0


def test_config_parsing():
    c = C()
    assert c.watch_only_symbols == ("XTIUSD",)
    assert c.core_max_concurrent == 4 and c.fx_max_concurrent == 2 and c.core_cooldown_min == 15
    assert [w[0] for w in c.shadow_windows] == ["gold_13_14", "core_16_17", "btc_19_24"]
    assert g.parse_shadow_windows("bad;x=Y@1:00;ok=A,B@01:00-02:00") == (("ok", ("A", "B"), "01:00", "02:00"),)


def test_watch_only_oil_always_blocked():
    d = ev("XTIUSD", sast(10))
    assert not d.allow and "WATCH_ONLY_SYMBOL" in d.reasons


@pytest.mark.parametrize("h,m,blocked", [(18, 59, False), (19, 0, True), (21, 30, True),
                                          (23, 59, True), (0, 0, False), (10, 0, False)])
def test_fx_late_block_window(h, m, blocked):
    d = ev("EURUSD.r", sast(h, m))
    assert ("FX_LATE_SESSION_BLOCK" in d.reasons) is blocked


def test_fx_block_does_not_touch_core():
    assert "FX_LATE_SESSION_BLOCK" not in ev("US30", sast(20)).reasons
    assert "FX_LATE_SESSION_BLOCK" not in ev("XAUUSD.r", sast(21)).reasons


def test_core_group_allows_four_concurrent():
    now = sast(10)
    d = ev("US30", now, acct(now, open_syms=["XAUUSD.r", "BTCUSD", "GER40"]))
    assert d.allow, d.reasons
    assert d.counters["group"] == "CORE" and d.counters["group_open_incl_inflight"] == 3
    d = ev("US30", now, acct(now, open_syms=["XAUUSD.r", "BTCUSD", "GER40", "US100"]))
    assert "MAX_CONCURRENT_CORE_GROUP" in d.reasons


def test_fx_positions_do_not_eat_core_slots_and_fx_capped_at_two():
    now = sast(10)
    a = acct(now, open_syms=["EURUSD.r", "GBPUSD.r", "XAUUSD.r", "BTCUSD", "GER40"])
    assert ev("US30", now, a).allow
    d = ev("USDJPY.r", now, a)
    assert "MAX_CONCURRENT_FX_GROUP" in d.reasons
    assert ev("USDJPY.r", now, acct(now, open_syms=["EURUSD.r", "US30"])).allow


def test_overall_cap_still_applies():
    now = sast(10)
    a = acct(now, open_syms=["EURUSD.r", "GBPUSD.r", "XAUUSD.r", "BTCUSD", "GER40", "US100"])
    d = ev("US30", now, a)
    assert "MAX_CONCURRENT_POSITIONS" in d.reasons and "MAX_CONCURRENT_CORE_GROUP" in d.reasons


def test_core_cooldown_15_fx_cooldown_30():
    now = sast(10)
    d = ev("XAUUSD.r", now, acct(now, entries=[("XAUUSD.r", 10)]))
    assert "SYMBOL_COOLDOWN" in d.reasons and d.counters["cooldown_min_applied"] == 15
    assert "SYMBOL_COOLDOWN" not in ev("XAUUSD.r", now, acct(now, entries=[("XAUUSD.r", 16)])).reasons
    d = ev("EURUSD.r", now, acct(now, entries=[("EURUSD.r", 20)]))
    assert "SYMBOL_COOLDOWN" in d.reasons and d.counters["cooldown_min_applied"] == 30
    assert "SYMBOL_COOLDOWN" not in ev("EURUSD.r", now, acct(now, entries=[("EURUSD.r", 31)])).reasons


def test_shadow_windows_log_only_never_block():
    d = ev("XAUUSD.r", sast(13, 30))
    assert d.shadow_windows == ["gold_13_14"] and d.allow
    d = ev("GER40", sast(16, 10))
    assert d.shadow_windows == ["core_16_17"] and d.allow
    d = ev("BTCUSD", sast(22))
    assert d.shadow_windows == ["btc_19_24"] and d.allow
    assert ev("BTCUSD", sast(12)).shadow_windows == []
    assert ev("EURUSD.r", sast(16, 10)).shadow_windows == []


class _Gate(g.EntryQualityGate):
    def __init__(self, cfg, root):
        super().__init__(cfg, connection_id="35b8abcd", feed_dir="", data_root=str(root))
        self._hist = {"offset": 7200, "balance": 100000.0, "deals": [], "positions": [],
                      "pending_orders": 0, "now_server": self.clock() + 7200,
                      "export_utc": int(self.clock())}
        self._bars = {}


def test_check_watch_only_blocks_even_in_shadow(tmp_path):
    gate = _Gate(C(ABUTRON_EQ_MODE="shadow"), tmp_path)
    block, dec, mode = gate.check({"symbol": "XTIUSD", "direction": "BUY", "candidate_id": "c1"})
    assert block and mode == "shadow" and "WATCH_ONLY_SYMBOL" in dec.reasons
    gate.watch_only_hold({"symbol": "XTIUSD", "direction": "SELL", "candidate_id": "c2"})
    rows = [json.loads(x) for x in (tmp_path / "entry-quality-decisions.jsonl").read_text().splitlines()]
    assert rows[-1]["event"] == "WATCH_ONLY_HOLD" and rows[-1]["blocked"] is True
    assert "mt5_login" not in json.dumps(rows)


def test_check_writes_shadow_window_jsonl(tmp_path, monkeypatch):
    gate = _Gate(C(), tmp_path)
    monkeypatch.setattr(g, "evaluate", lambda *a, **k: g.Decision(allow=True, shadow_windows=["btc_19_24"]))
    block, dec, _ = gate.check({"symbol": "BTCUSD", "direction": "BUY", "candidate_id": "c3"})
    assert not block
    rec = json.loads((tmp_path / "time-window-shadow.jsonl").read_text().splitlines()[-1])
    assert rec["shadow_only"] and rec["windows"] == ["btc_19_24"] and rec["would_have_been_ordered"]


def test_account_state_open_syms_from_history():
    h = {"offset": 7200, "balance": 1.0, "deals": [], "now_server": T0 + 7200,
         "positions": [{"pos": "1", "sym": "US30", "side": "BUY"}]}
    st = g.account_state_from_history(h, new_entries=[{"sym": "BTCUSD", "side": "SELL", "t": T0 + 7200}])
    assert st.open_syms == ["US30", "BTCUSD"]
