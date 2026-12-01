import sqlite3
from abutron.agent import va_bias as va

DAY = 20419  # a server day index
def t0(day): return day * 86400 - va.OFFSET

def make_archive(tmp_path, sym, day, n=100, base=25000.0):
    p = tmp_path / "a.sqlite3"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE closed_m5 (account TEXT, symbol TEXT, broker_symbol TEXT, start_time_utc INTEGER, open REAL, high REAL, low REAL, close REAL, broker_time_raw INTEGER, source_sha256 TEXT, first_seen_utc TEXT)")
    for acct in ("0512", "1622"):   # duplicates across accounts must be deduped
        for i in range(n):
            px = base + (i % 10)
            c.execute("INSERT INTO closed_m5 VALUES (?,?,?,?,?,?,?,?,?,?,?)", (acct, sym, sym, t0(day) + 300 * i, px, px + 1, px - 1, px, 0, "x", "x"))
    c.commit(); c.close()
    return str(p)

ENV = {"ABUTRON_VA_BIAS": "1", "ABUTRON_VA_SOURCE": "M5_TPO_ARCHIVE"}

def test_profile_basic():
    bars = [(0, 10, 11, 9, 10)] * 5 + [(0, 20, 21, 19, 20)]
    lv = va.profile(bars, [1.0] * 6, 1.0)
    assert lv["VAL"] <= lv["POC"] <= lv["VAH"] and lv["PDH"] == 21 and lv["PDL"] == 9
    assert 9 <= lv["POC"] <= 12

def test_server_day_boundary():
    assert va.server_day(t0(DAY)) == DAY and va.server_day(t0(DAY) - 1) == DAY - 1

def test_allow_hold_rules(tmp_path):
    a = make_archive(tmp_path, "GER40", DAY)
    now = t0(DAY + 1) + 3600
    lv = va.decide("GER40", "BUY", 30000.0, now, ENV, a)
    assert lv["action"] == "ALLOW" and lv["reason"] == "VA_BIAS_ALLOW_BUY" and lv["bars"] == 100
    assert va.decide("GER40", "SELL", 30000.0, now, ENV, a)["reason"] == "VA_BIAS_AGAINST_BUY"
    assert va.decide("GER40", "SELL", 20000.0, now, ENV, a)["action"] == "ALLOW"
    mid = (lv["VAH"] + lv["VAL"]) / 2
    assert va.decide("GER40", "BUY", mid, now, ENV, a)["reason"] == "VA_BIAS_INSIDE_VA"

def test_fail_closed(tmp_path):
    a = make_archive(tmp_path, "GER40", DAY)
    now = t0(DAY + 1) + 3600
    assert va.decide("GER40", "BUY", 30000.0, now, {"ABUTRON_VA_SOURCE": "M1_TICKVOL"}, a)["reason"] == "VA_BIAS_DATA_MISSING_M1TV_FEED_DIR"
    assert va.decide("GER40", "BUY", None, now, ENV, a)["action"] == "HOLD"
    assert va.decide("GER40", "BUY", 30000.0, now, ENV, str(tmp_path / "missing.sqlite3"))["reason"] == "VA_BIAS_DATA_MISSING_ARCHIVE"
    assert va.decide("XAUUSD.r", "BUY", 3000.0, now, ENV, a)["reason"] == "VA_BIAS_NO_BIN_FOR_SYMBOL"
    stale = t0(DAY + 6) + 3600
    assert va.decide("GER40", "BUY", 30000.0, stale, ENV, a)["reason"] == "VA_BIAS_DATA_MISSING_PRIOR_DAY"
    few = make_archive(tmp_path / "..", "US30", DAY, n=30) if False else None
    assert va.decide("GER40", "BUY", 30000.0, t0(DAY) + 3600, ENV, a)["reason"] == "VA_BIAS_DATA_MISSING_PRIOR_DAY"  # today's own bars never used

def test_insufficient_bars(tmp_path):
    a = make_archive(tmp_path, "US30", DAY, n=30)
    assert va.decide("US30", "BUY", 99999.0, t0(DAY + 1) + 60, ENV, a)["reason"] == "VA_BIAS_DATA_MISSING_PRIOR_DAY"

def test_hooks_present():
    import inspect
    from abutron.agent import runtime, entry_quality_gate
    assert "agentic.va_bias_hold" in inspect.getsource(runtime)
    assert hasattr(entry_quality_gate.EntryQualityGate, "va_bias")


def write_m1tv(d, sym, day, n=400, export=None, end=True, offset=7200):
    lines = ["ABUTRON_FP_M1TV_V1", str(offset), str(int(export)), "4320"]
    for i in range(n):
        ts = t0(day) + 60 * i + offset
        px = 25000.0 + (i % 20)
        lines.append("\t".join([sym, str(ts), str(px), str(px + 1), str(px - 1), str(px), str(10 + i % 7)]))
    if end: lines.append("END")
    p = d / va.M1TV_FILE; p.write_text("\n".join(lines) + "\n"); return p

def test_m1tv_source(tmp_path):
    import os
    now = t0(DAY + 1) + 3600
    p = write_m1tv(tmp_path, "GER40", DAY, export=now - 10)
    os.utime(p, (now - 10, now - 10))
    env = {"ABUTRON_VA_SOURCE": "M1_TICKVOL", "ABUTRON_FP_FEED_FILES": str(tmp_path)}
    r = va.decide("GER40", "BUY", 30000.0, now, env)
    assert r["action"] == "ALLOW" and r["bars"] == 400 and r["prior_server_day"] == DAY
    assert va.decide("GER40", "BUY", (r["VAH"] + r["VAL"]) / 2, now, env)["reason"] == "VA_BIAS_INSIDE_VA"
    # stale export stamp / stale mtime / missing END / missing file -> HOLD
    assert va.decide("GER40", "BUY", 30000.0, now + 1000, env)["action"] == "HOLD"
    p = write_m1tv(tmp_path, "GER40", DAY, export=now - 10, end=False); os.utime(p, (now - 10, now - 10))
    assert va.decide("GER40", "BUY", 30000.0, now, env)["reason"] == "VA_BIAS_M1TV_MALFORMED"
    p.unlink()
    assert va.decide("GER40", "BUY", 30000.0, now, env)["reason"] == "VA_BIAS_DATA_MISSING_M1TV_FILE"

def test_m1tv_matches_profile(tmp_path):
    import os
    now = t0(DAY + 1) + 600
    p = write_m1tv(tmp_path, "GER40", DAY, export=now - 5); os.utime(p, (now - 5, now - 5))
    env = {"ABUTRON_VA_SOURCE": "M1_TICKVOL", "ABUTRON_FP_FEED_FILES": str(tmp_path)}
    day, bars, w, why = va.m1tv_prior_day("GER40", now, str(tmp_path))
    ref = va.profile(bars, w, 2.0)
    r = va.decide("GER40", "SELL", 1.0, now, env)
    assert why == "OK" and all(abs(r[k] - ref[k]) < 1e-9 for k in ("VAH", "VAL", "POC"))
