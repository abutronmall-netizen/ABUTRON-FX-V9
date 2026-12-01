import json, os
from abutron.agent import m15_entry as m

NOW = 1_800_000_000 - (1_800_000_000 % 900) + 30   # 30s after an M15 close
OFF = 7200

def rows(sym="GER40", n=200, last_open=None, bad_at=None):
    last_open = last_open if last_open is not None else NOW - 30 - 900
    out = []
    for i in range(n):
        t = last_open - (n - 1 - i) * 900
        o = 100.0 + i
        h, l, c = o + 2, o - 1, o + 1
        if bad_at == i:
            h = o - 5  # invalid OHLC
        out.append("\t".join([sym, sym, "M15", str(t + OFF), str(o), str(h), str(l), str(c)]))
    out.append("\t".join([sym, sym, "M15", str(last_open + 900 + OFF), "1", "2", "0.5", "1.5"]))  # forming
    out.append("\t".join([sym, sym, "M5", str(last_open + OFF), "1", "2", "0.5", "1.5"]))
    return out

def test_new_bar_selected_and_forming_bar_excluded():
    sel, why = m.select_m15_entry(rows(), OFF, NOW, ["GER40"], {})
    assert why["GER40"] == "M15_NEW_CLOSED_BAR"
    assert len(sel["GER40"]) == 160 and sel["GER40"][-1][0] == NOW - 30 - 900

def test_once_per_close():
    st = {"last_decided_open": {"GER40": NOW - 30 - 900}}
    sel, why = m.select_m15_entry(rows(), OFF, NOW, ["GER40"], st)
    assert sel == {} and why["GER40"] == "M15_ALREADY_DECIDED"

def test_fail_closed_missing_deep():
    sel, why = m.select_m15_entry(None, OFF, NOW, ["GER40", "US30"], {})
    assert sel == {} and set(why.values()) == {"M15_DEEP_EXPORT_UNAVAILABLE"}

def test_fail_closed_stale():
    sel, why = m.select_m15_entry(rows(last_open=NOW - 30 - 4 * 900), OFF, NOW, ["GER40"], {})
    assert sel == {} and why["GER40"] == "M15_STALE"

def test_fail_closed_insufficient_and_missing_symbol():
    sel, why = m.select_m15_entry(rows(n=100), OFF, NOW, ["GER40", "US30"], {})
    assert sel == {} and why["GER40"] == "M15_INSUFFICIENT_BARS" and why["US30"] == "M15_INSUFFICIENT_BARS"

def test_fail_closed_invalid_bar():
    sel, why = m.select_m15_entry(rows(bad_at=150), OFF, NOW, ["GER40"], {})
    assert sel == {} and why["GER40"] == "M15_BAR_INVALID"

def test_env_flag_default_off(monkeypatch):
    monkeypatch.delenv("ABUTRON_ENTRY_TF", raising=False)
    assert not m.entry_tf_m15()
    monkeypatch.setenv("ABUTRON_ENTRY_TF", "M15")
    assert m.entry_tf_m15()

def test_state_roundtrip(tmp_path):
    p = str(tmp_path / "s.json")
    m.save_state(p, {"last_decided_open": {"GER40": 5}})
    assert m.load_state(p)["last_decided_open"]["GER40"] == 5
    assert m.load_state(str(tmp_path / "missing.json")) == {}
