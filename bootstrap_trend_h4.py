"""Seed /var/lib/abutron-trend-h4/<acct>/H4_<sym>.json from the demo terminal's M1 history cache (READ-ONLY),
then overlay the current V307 H4 export (V307 wins) and report parity. Never writes to the terminal dir.
Usage: python bootstrap_trend_h4.py <acct> <terminal_dir> [--dry]"""
import glob, json, os, sys, time, datetime as dt
import numpy as np
sys.path.insert(0, "/opt/abutron-v9-fp13-p20-trend-h4-20261201/src")
from abutron.agent import trend_h4 as T

SYMS = ["XTIUSD", "XAUUSD.r", "EURUSD.r", "GBPUSD.r", "AUDUSD.r", "NZDUSD.r", "USDCHF.r", "USDJPY.r",
        "US30", "US100", "US500", "GER40", "BTCUSD"]
FMT = np.dtype([('t','<i8'),('o','<f8'),('h','<f8'),('l','<f8'),('c','<f8'),('v','<i8'),('sp','<i4'),('rv','<i4')])

def parse_hcc(path, LO, HI):
    with open(path, 'rb') as fh:
        b = fh.read()
    rows = {}
    for a in range(4):
        n = (len(b)-a)//4
        x = np.frombuffer(b, dtype='<u4', count=n, offset=a).astype(np.int64)
        t = x[:-1] | (x[1:] << 32)
        ok = (t >= LO) & (t < HI) & (t % 60 == 0)
        k = np.nonzero(ok)[0]
        k = k[k + 15 < len(t)]
        good = ok[k+15] & (t[k+15] > t[k]) & (t[k+15] - t[k] <= 3600)
        prv = np.zeros(len(k), bool); m = k >= 15
        prv[m] = ok[k[m]-15] & (t[k[m]-15] < t[k[m]]) & (t[k[m]] - t[k[m]-15] <= 3600)
        for kk in k[good | prv]:
            off = a + 4*kk
            if off + 60 > len(b): continue
            r = np.frombuffer(b, dtype=FMT, count=1, offset=off)[0]
            o, h, l, c = float(r['o']), float(r['h']), float(r['l']), float(r['c'])
            if not (np.isfinite([o,h,l,c]).all() and o > 0 and l <= min(o,c) <= max(o,c) <= h and h < 10*l and r['v'] >= 0 and r['sp'] >= 0):
                continue
            rows[int(r['t'])] = (o, h, l, c)
    return rows

def drop_outliers(rows, frac=0.08, w=31):
    """Remove mis-aligned parse artefacts: any OHLC more than frac away from the rolling median close."""
    if len(rows) < w:
        return rows, 0
    ts = sorted(rows); A = np.array([rows[t] for t in ts]); c = A[:, 3]
    pad = np.pad(c, (w // 2, w // 2), mode="edge")
    med = np.median(np.lib.stride_tricks.sliding_window_view(pad, w), axis=1)
    bad = (np.abs(A - med[:, None]) > frac * med[:, None]).any(axis=1)
    rng = A[:, 1] - A[:, 2]
    rpad = np.pad(rng, (w // 2, w // 2), mode="edge")
    rmed = np.median(np.lib.stride_tricks.sliding_window_view(rpad, w), axis=1)
    # The cache carries a non-M1 summary record stamped at server midnight on session-break
    # symbols; it shows up as a 'minute' with a day-sized range. Drop those.
    ts_a = np.array(ts)
    nxt_gap = np.append(np.diff(ts_a), 10 ** 9)      # last row: no successor
    mid = (ts_a % 86400 == 0) & (nxt_gap >= 1800) & (rng > 10 * np.maximum(rmed, 1e-12))
    bad |= mid
    return {t: rows[t] for t, b in zip(ts, bad) if not b}, int(bad.sum())

def main():
    acct, term = sys.argv[1], sys.argv[2]
    dry = "--dry" in sys.argv
    files = os.path.join(term, "MQL5", "Files")
    v307s = sorted(glob.glob(os.path.join(files, "ABUTRON_FP_BARSX_V307_*.txt")), key=os.path.getmtime)
    text = open(v307s[-1], encoding="utf-8").read()
    lines = text.splitlines()
    exp_epoch = int(lines[6])
    off = 7200
    now_server = int(time.time()) + off
    v307 = T.parse_v307_h4(text, SYMS, now_server)
    digits = {}
    for line in lines[7:-1]:
        p = line.split("\t")
        if len(p) == 8 and p[2] == "H4" and p[1] in SYMS:
            digits[p[1]] = max(digits.get(p[1], 0), len(p[4].split(".")[1]) if "." in p[4] else 0)
    v305s = sorted(glob.glob(os.path.join(files, "ABUTRON_FP_BARS_V305_*.txt")), key=os.path.getmtime)
    d1ref = {}
    for line in open(v305s[-1], encoding="utf-8").read().splitlines()[7:-1]:
        p = line.split("\t")
        if len(p) == 8 and p[2] == "D1" and p[1] in SYMS:
            d1ref.setdefault(p[1], {})[int(p[3]) // 86400] = float(p[7])
    LO = int(dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc).timestamp()); HI = now_server + 86400
    store = T.BarStore(f"/var/lib/abutron-trend-h4/{acct}")
    rep = {"acct": acct, "v307_export_age_s": int(time.time()) - exp_epoch, "symbols": {}}
    for sym in SYMS:
        hist = os.path.join(term, "bases", "FPMarketsSC-Demo", "history", sym)
        m1 = {}
        for f in sorted(glob.glob(os.path.join(hist, "*.hcc"))):
            m1.update(parse_hcc(f, LO, HI))
        m1, n_out = drop_outliers(m1)
        h4 = {}
        for t in sorted(m1):
            o, h, l, c = m1[t]
            k = t // T.H4 * T.H4
            if k + T.H4 > now_server:
                continue
            if k not in h4: h4[k] = [o, h, l, c]
            else:
                b = h4[k]; b[1] = max(b[1], h); b[2] = min(b[2], l); b[3] = c
        tick = 10 ** -digits.get(sym, 5)
        vb = v307.get(sym, {})
        ov = [t for t in vb if t in h4]
        tol = tick * 1.01
        exact = sum(1 for t in ov if all(abs(x - y) <= tol for x, y in zip(h4[t], vb[t])))
        mism = [t for t in ov if t not in [] and not all(abs(x - y) <= tol for x, y in zip(h4[t], vb[t]))]
        merged = dict(h4); merged.update(vb)
        bars = [(t, *merged[t]) for t in sorted(merged)]
        d1 = T.d1_closes_from_h4(bars, bars[-1][0] + T.H4) if bars else []
        # first/last M1 dates and the signal the current store would give on the last closed bar
        sig = T.signal(bars, d1) if bars else None
        last = {}
        for b in bars:
            last[b[0] // 86400] = b[4]
        lim = (bars[-1][0] + T.H4) // 86400 if bars else 0
        ref = {k: v for k, v in d1ref.get(sym, {}).items() if k < lim}
        d1_ov = [k for k in ref if k in last]
        d1_ok = sum(1 for k in d1_ov if abs(last[k] - ref[k]) <= tol)
        rep["symbols"][sym] = {"m1_rows": len(m1), "hcc_h4": len(h4), "v307_h4": len(vb), "overlap": len(ov),
                               "parity_within_1tick": exact, "mismatch_bars": len(mism),
                               "max_abs_diff_ticks": (max(max(abs(x - y) for x, y in zip(h4[t], vb[t])) for t in mism) / tick) if mism else 0.0,
                               "m1_outliers_dropped": n_out, "d1_ref_days": len(ref), "d1_overlap": len(d1_ov), "d1_close_within_1tick": d1_ok,
                               "store_h4": len(bars), "store_d1_completed": len(d1),
                               "first_bar_server": bars[0][0] if bars else None, "last_bar_server": bars[-1][0] if bars else None,
                               "contiguous_last122": T.contiguous_ok(bars) if bars else False,
                               "signal_on_last_bar": sig}
        if not dry and bars:
            store.save(sym, merged, "bootstrap:hcc+V307")
    print(json.dumps(rep, default=str))

if __name__ == "__main__":
    main()
