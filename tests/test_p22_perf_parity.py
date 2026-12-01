"""p22 review tests: vectorised indicators must equal the p20 recursions; WAL + idempotency hold."""
import numpy as np
import pytest

from abutron.brain import signals as s


def _ema_ref(x, p):
    out = np.zeros_like(x, dtype=float)
    if len(x) < p:
        return out
    k = 2.0 / (p + 1.0); e = float(np.mean(x[:p])); out[p - 1] = e
    for i in range(p, len(x)):
        e = k * float(x[i]) + (1.0 - k) * e; out[i] = e
    return out


def _rsi_ref(x, p=14):
    out = np.full(len(x), 50.0)
    if len(x) <= p:
        return out
    g = np.maximum(np.diff(x), 0.0); l = np.maximum(-np.diff(x), 0.0)
    ag = float(np.mean(g[:p])); al = float(np.mean(l[:p]))
    for i in range(p, len(g)):
        ag = (ag * (p - 1) + float(g[i])) / p; al = (al * (p - 1) + float(l[i])) / p
        out[i + 1] = 100.0 if al <= 1e-12 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def _adx_ref(h, l, c, tr, p=14):
    n = len(c); dx = np.zeros(n)
    if n <= p + 1:
        return dx
    pdm = np.maximum(h[1:] - h[:-1], 0.0); mdm = np.maximum(l[:-1] - l[1:], 0.0)
    plus = np.where((pdm > mdm) & (pdm > 0), pdm, 0.0); minus = np.where((mdm > pdm) & (mdm > 0), mdm, 0.0)
    st = float(np.mean(tr[1:p + 1])); sp = float(np.mean(plus[:p])); sm = float(np.mean(minus[:p]))
    for i in range(p, len(plus)):
        st = (float(tr[i + 1]) + (p - 1) * st) / p; sp = (float(plus[i]) + (p - 1) * sp) / p
        sm = (float(minus[i]) + (p - 1) * sm) / p
        pdi = 100.0 * sp / (st + 1e-12); mdi = 100.0 * sm / (st + 1e-12)
        dx[i + 1] = 100.0 * abs(pdi - mdi) / (pdi + mdi + 1e-12)
    adx = np.zeros(n)
    if n >= p * 2:
        adx[p * 2 - 1] = float(np.mean(dx[p:p * 2]))
        for i in range(p * 2, n):
            adx[i] = (1.0 / p) * dx[i] + (1.0 - 1.0 / p) * adx[i - 1]
    return adx


@pytest.mark.parametrize("seed", range(25))
def test_indicators_match_p20_recursion(seed):
    rng = np.random.default_rng(seed)
    n = int(rng.integers(1, 500))
    c = 100 + np.cumsum(rng.normal(0, 0.3, n))
    if seed % 5 == 0 and n > 30:
        c[10:30] = c[10]          # flat run: zero losses -> RSI 100 branch
    h = c + rng.random(n) * 0.4; l = c - rng.random(n) * 0.4
    tr = np.maximum(h - l, np.abs(h - np.r_[c[:1], c[:-1]]))
    for p in (2, 5, 14, 20, 55, 200):
        np.testing.assert_allclose(s._ema_series(c, p), _ema_ref(c, p), rtol=0, atol=1e-9)
    np.testing.assert_allclose(s._rsi_series(c, 14), _rsi_ref(c, 14), rtol=0, atol=1e-9)
    np.testing.assert_allclose(s._rsi_series(c, 2), _rsi_ref(c, 2), rtol=0, atol=1e-9)
    np.testing.assert_allclose(s._adx_series(h, l, c, tr, 14), _adx_ref(h, l, c, tr, 14), rtol=0, atol=1e-9)


def test_engine_db_wal_and_replay_key_idempotent(tmp_path):
    import sqlite3
    from abutron.db import EngineDB
    edb = EngineDB(str(tmp_path / "engine.db"))
    assert sqlite3.connect(str(tmp_path / "engine.db")).execute("pragma journal_mode").fetchone()[0] == "wal"
    base = dict(connection_id="A", owner_id="o", broker="fp", symbol="US30", timeframe="H4",
                bar_open="t", replay_key="A|US30|t", direction="BUY", execution_state="RESERVED")
    assert edb.add_candidate(dict(base, candidate_id="c1")) is True
    assert edb.add_candidate(dict(base, candidate_id="c2")) is False
    assert edb.add_candidates_batch([dict(base, candidate_id="c3")]) == []
    got = edb.get_candidates_batch(["c1", "c2", "missing"])
    assert list(got) == ["c1"]
    edb.set_candidate_states_batch([{"candidate_id": "c1", "state": "ACK", "reason_code": "X"}])
    assert edb.get_candidate("c1")["execution_state"] == "ACK"
