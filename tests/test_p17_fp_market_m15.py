import json
import time
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_fp_native_market_m15_entry_once_per_close(monkeypatch, tmp_path):
    fx = _load("_v305fx17", ROOT / "tests" / "test_fp_v305_native_cost_import.py")
    t6 = _load("_p6fx17", ROOT / "tests" / "test_phase6_13sym_asset_classes.py")
    LOGIN, NONCE, OWNER, SERVER = fx.LOGIN, fx.NONCE, fx.OWNER, fx.SERVER
    from abutron.agent.production_fp_demo import FPNativeMarket
    folder, _, _, _, read = fx.fixture(tmp_path)
    cost = read()
    now = int(time.time())
    off = cost["broker_clock_offset_seconds"]
    sym = "XAUUSD.r"
    (folder / f"ABUTRON_FP_BARS_V305_{NONCE}.txt").write_text(
        t6._bars_text(NONCE, OWNER, SERVER, LOGIN, now, off, sym, [("M5", 300, 70)]))
    (folder / f"ABUTRON_FP_BARSX_V307_{NONCE}.txt").write_text(
        t6._bars_text(NONCE, OWNER, SERVER, LOGIN, now, off, sym,
                      [("M5", 300, 220), ("M15", 900, 200), ("H1", 3600, 150)]))
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("ABUTRON_DATA_ROOT", str(data))
    monkeypatch.setenv("ABUTRON_FP_DEEP_BARS", "1")
    monkeypatch.setenv("ABUTRON_ENTRY_TF", "M15")
    market = FPNativeMarket(folder, cost, "b" * 32, LOGIN, SERVER)
    res = market.read(connection_id="b" * 32)
    m15 = [c for c in res.candles if c.symbol == sym]
    assert len(m15) == 160 and all(c.timeframe == "M15" for c in m15)
    assert not [c for c in res.candles if c.timeframe == "M5"]
    # same M15 bar again -> nothing evaluated, no error (status stays EVALUATED)
    res2 = market.read(connection_id="b" * 32)
    assert res2.candles == [] and res2.evaluated_symbols == []
    log = [json.loads(x) for x in (data / "m15-entry-decisions.jsonl").read_text().splitlines()]
    assert [r["reason"] for r in log if r["symbol"] == sym] == ["M15_NEW_CLOSED_BAR"]
    # deep export broken -> fail closed (no M5 fallback in M15 mode)
    st = json.loads((data / "m15-entry-state.json").read_text())
    st["last_decided_open"] = {}
    (data / "m15-entry-state.json").write_text(json.dumps(st))
    (folder / f"ABUTRON_FP_BARSX_V307_{NONCE}.txt").write_text("garbage\n" * 3)
    res3 = market.read(connection_id="b" * 32)
    assert res3.candles == []
    log = [json.loads(x) for x in (data / "m15-entry-decisions.jsonl").read_text().splitlines()]
    assert log[-1]["reason"] == "M15_DEEP_EXPORT_UNAVAILABLE"
    # flag off -> unchanged M5 behaviour
    monkeypatch.setenv("ABUTRON_ENTRY_TF", "M5")
    res4 = market.read(connection_id="b" * 32)
    assert all(c.timeframe == "M5" for c in res4.candles) and res4.candles
