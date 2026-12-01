from abutron.agent.entry_quality_gate import trend_align_decision, mirror_candidate

def bars(closes, start=1_800_000_000, step=300):
    return [(start + i * step, c, c + 1, c - 1, c) for i, c in enumerate(closes)]

def test_keep_when_aligned():
    m5 = bars([100 + i for i in range(30)])
    assert trend_align_decision("BUY", m5, None)["action"] == "KEEP"

def test_flip_when_opposing_clear_trend():
    m5 = bars([100 + i for i in range(30)])
    r = trend_align_decision("SELL", m5, None)
    assert r["action"] == "FLIP" and r["to"] == "BUY"

def test_hold_when_htf_opposes():
    m5 = bars([100 + i for i in range(30)])
    m15 = [(1_799_000_000 + i * 900, 300 - 2 * i, 301 - 2 * i, 298 - 2 * i - 1, 300 - 2 * i - 1) for i in range(80)]
    r = trend_align_decision("SELL", m5, m15)
    assert r["htf_m15"] == "DOWN" and r["action"] == "HOLD"

def test_keep_when_trend_unclear():
    m5 = bars([100 + (i % 2) for i in range(30)])
    assert trend_align_decision("SELL", m5, None)["action"] == "KEEP"

def test_mirror():
    c = mirror_candidate({"direction": "SELL", "price": 100.0, "stop_loss": 103.0, "take_profit": 91.0}, "BUY")
    assert c["direction"] == "BUY" and c["stop_loss"] == 97.0 and c["take_profit"] == 109.0
    assert c["trend_follow"]["flipped_from"] == "SELL"
