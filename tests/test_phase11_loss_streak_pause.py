"""Phase 11 (2026-11-26): account loss-streak pause."""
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


def C(**kw):
    e = {"ABUTRON_EQ_MODE": "enforce", "ABUTRON_EQ_TWO_STRIKES": "0", "ABUTRON_EQ_TREND": "0"}
    e.update(kw)
    return g.GateConfig.from_env(e)


def A(closed):
    return g.AccountState(now_server=NOW_S, closed=closed, open_pairs=[], sod_balance=100000.0,
                          today_realised=sum(k["net"] for k in closed), entries=[], n_open=0,
                          open_syms=[])


def k(mins_ago, net, sym="US30", side="BUY"):
    return dict(sym=sym, side=side, t_out=NOW_S - mins_ago * 60, net=net)


def ev(closed, cfg=None, sym="GER40", side="SELL", acct="x"):
    a = A(closed) if acct == "x" else acct
    return g.evaluate(sym, side, UP, UP15, a, cfg or C(ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE="2"), now_utc=NOW)


R = "ACCOUNT_LOSS_STREAK_PAUSE"


def test_off_by_default():
    assert g.GateConfig.from_env({}).account_loss_streak_pause == 0
    d = ev([k(30, -100), k(10, -100)], cfg=C())
    assert R not in d.reasons


def test_two_losses_any_symbol_side_block():
    d = ev([k(30, -100, "US100", "BUY"), k(10, -50, "BTCUSD", "SELL")])
    assert R in d.reasons
    assert d.counters["account_loss_streak_today"] == 2


def test_one_loss_allows():
    d = ev([k(60, 200), k(10, -50)])
    assert R not in d.reasons and d.counters["account_loss_streak_today"] == 1


def test_win_resumes():
    d = ev([k(90, -100), k(60, -100), k(10, 5)])
    assert R not in d.reasons and d.counters["account_loss_streak_today"] == 0


def test_zero_net_ignored():
    d = ev([k(90, -100), k(60, 0.0), k(10, -10)])
    assert R in d.reasons


def test_order_by_close_time_not_list_order():
    d = ev([k(10, -10), k(90, 50), k(60, -100)])
    assert R in d.reasons
    d = ev([k(10, 50), k(90, -10), k(60, -100)])
    assert R not in d.reasons


def test_yesterday_losses_do_not_count():
    d = ev([k(60 * 24, -100), k(60 * 23, -100), k(10, -50)])
    assert R not in d.reasons and d.counters["account_loss_streak_today"] == 1


def test_future_close_ignored():
    d = ev([k(30, -100), k(-5, -100)])
    assert R not in d.reasons


def test_threshold_three():
    cfg = C(ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE="3")
    assert R not in ev([k(30, -1), k(10, -1)], cfg=cfg).reasons
    assert R in ev([k(50, -1), k(30, -1), k(10, -1)], cfg=cfg).reasons


def test_bad_env_is_off():
    assert C(ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE="x").account_loss_streak_pause == 0
    assert C(ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE="-2").account_loss_streak_pause == 0


def test_fail_open_on_missing_account():
    d = ev([], acct=None)
    assert R not in d.reasons


def test_fail_open_on_bad_rows():
    a = A([])
    a.closed = [dict(sym="US30", side="BUY", t_out="bad", net=-1), k(10, -1)]
    d = ev(None, acct=a)
    assert R not in d.reasons


def test_helper_direct():
    assert g.account_loss_streak([k(20, -1), k(10, -2)], NOW_S) == 2
    assert g.account_loss_streak([], NOW_S) == 0
    assert g.account_loss_streak(None, NOW_S) == 0
