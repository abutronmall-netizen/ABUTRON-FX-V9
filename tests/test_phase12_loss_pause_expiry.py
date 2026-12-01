"""Phase 12 (2026-11-27): account loss-streak pause expiry (ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE_HOURS)."""
import datetime as dt

from abutron.agent import entry_quality_gate as g

T0 = 1795600000 - 1795600000 % 300


def bars(closes, step=300, rng=2.0, start=T0):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append((start + i * step, prev, max(prev, c) + rng / 2, min(prev, c) - rng / 2, c))
        prev = c
    return out


UP = bars([3500 + i for i in range(30)])
UP15 = bars([3500 + 3 * i for i in range(20)], step=900, rng=6.0)
NOW = dt.datetime(2026, 11, 26, 18, 0, tzinfo=dt.timezone(dt.timedelta(hours=2))).timestamp()
NOW_S = NOW + 7200
R = "ACCOUNT_LOSS_STREAK_PAUSE"


def C(**kw):
    e = {"ABUTRON_EQ_MODE": "enforce", "ABUTRON_EQ_TWO_STRIKES": "0", "ABUTRON_EQ_TREND": "0",
         "ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE": "2", "ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE_HOURS": "4"}
    e.update(kw)
    return g.GateConfig.from_env(e)


def A(closed):
    return g.AccountState(now_server=NOW_S, closed=closed, open_pairs=[], sod_balance=100000.0,
                          today_realised=sum(k["net"] for k in (closed or [])), entries=[], n_open=0,
                          open_syms=[])


def k(mins_ago, net, sym="US30", side="BUY"):
    return dict(sym=sym, side=side, t_out=NOW_S - mins_ago * 60, net=net)


def ev(closed, cfg=None, acct="x"):
    a = A(closed) if acct == "x" else acct
    return g.evaluate("GER40", "SELL", UP, UP15, a, cfg or C(), now_utc=NOW)


def test_env_parse():
    assert g.GateConfig.from_env({}).account_loss_streak_pause_hours == 0.0
    assert C().account_loss_streak_pause_hours == 4.0
    for bad in ("x", "-1", "", "nan", "inf"):
        assert C(ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE_HOURS=bad).account_loss_streak_pause_hours == 0.0


def test_within_window_blocks():
    d = ev([k(300, -100), k(239, -100)])
    assert R in d.reasons and d.counters["account_loss_streak_today"] == 2
    assert d.counters["account_loss_streak_resume_in_min"] == 1.0


def test_expired_after_4h_allows():
    d = ev([k(500, -100), k(240, -100)])
    assert R not in d.reasons
    assert d.counters["account_loss_streak_today"] == 0
    assert d.counters["account_loss_streak_pause_expiries_today"] == 1


def test_expiry_measured_from_most_recent_loss():
    # a third loss inside the pause (position opened earlier) extends the window
    d = ev([k(400, -1), k(300, -1), k(100, -1)])  # without extension it would expire 60 min ago
    assert R in d.reasons and d.counters["account_loss_streak_today"] == 3


def test_reset_after_expiry_then_one_loss_allows():
    d = ev([k(700, -1), k(650, -1), k(30, -1)])
    assert R not in d.reasons and d.counters["account_loss_streak_today"] == 1


def test_reset_after_expiry_then_two_losses_pause_again():
    d = ev([k(700, -1), k(650, -1), k(60, -1), k(20, -1)])
    assert R in d.reasons and d.counters["account_loss_streak_today"] == 2
    assert d.counters["account_loss_streak_pause_expiries_today"] == 1


def test_win_still_resets():
    d = ev([k(90, -100), k(60, -100), k(10, 5)])
    assert R not in d.reasons and d.counters["account_loss_streak_today"] == 0


def test_unset_hours_is_old_all_day_behaviour():
    cfg = C(ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE_HOURS="0")
    d = ev([k(700, -1), k(650, -1)], cfg=cfg)
    assert R in d.reasons and d.counters["account_loss_streak_today"] == 2
    assert "account_loss_streak_pause_hours" not in d.counters
    e = {"ABUTRON_EQ_MODE": "enforce", "ABUTRON_EQ_TWO_STRIKES": "0", "ABUTRON_EQ_TREND": "0",
         "ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE": "2"}
    assert R in ev([k(700, -1), k(650, -1)], cfg=g.GateConfig.from_env(e)).reasons


def test_hours_without_pause_is_off():
    cfg = C(ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE="0")
    assert R not in ev([k(30, -1), k(10, -1)], cfg=cfg).reasons


def test_fail_open_missing_and_bad_rows():
    assert R not in ev([], acct=None).reasons
    a = A([])
    a.closed = [dict(sym="US30", side="BUY", t_out="bad", net=-1), k(10, -1), k(5, -1)]
    assert R not in ev(None, acct=a).reasons


def test_helpers_backward_compatible():
    assert g.account_loss_streak([k(700, -1), k(650, -1)], NOW_S) == 2
    assert g.account_loss_streak([k(700, -1), k(650, -1)], NOW_S, 2, 4 * 3600) == 0
    st = g.account_loss_streak_state([k(300, -1), k(200, -1)], NOW_S, 2, 4 * 3600)
    assert st["streak"] == 2 and st["resume_server"] == NOW_S - 200 * 60 + 4 * 3600
