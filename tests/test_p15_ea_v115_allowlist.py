"""p15 (2026-11-27, owner approved): ApexNativeWriter v1.15 (planned-RR TP re-anchor)."""
import hashlib
import re
from pathlib import Path

from abutron.agent import crm_native_binding as b

REL = Path("/usr/local/lib/abutron-fp-writer-fpdemo-v115rr")
NEW = "71504af2d1f3c84ccb992f9de412e4ad783550d35afd3349f0c02427bbc6e5e7"
OLD = "5f7d5a7c5084ae21a66c94808f6a6af3524ebe07c776f11c8edef49bb018e42a"


def test_constant_matches_release_binary():
    assert b.FP_DEMO_V115_EX5_SHA == NEW
    assert hashlib.sha256((REL / "ApexNativeWriter.ex5").read_bytes()).hexdigest() == NEW


def test_v114_still_allowed_and_v115_added_for_fp_demos_only():
    src = Path(b.__file__).read_text()
    assert b.FP_DEMO_V114_EX5_SHA == OLD
    block = src[src.index('if self.account_suffix in ("0512", "1622", "1636", "2582"):'):]
    block = block[:block.index("if self.expected_ea_sha")]
    assert "FP_DEMO_V114_EX5_SHA" in block and "FP_DEMO_V115_EX5_SHA" in block
    assert NEW not in b.FP_DEMO_DIAGNOSTIC_EX5_SHAS


def test_ack_copies_accept_both_builds():
    d = Path("/opt/apex-client-mt5-fpack-v115-20261127/fpmarkets-execution")
    for n in ("fp_demo_activation_ack.py", "fp_demo_activation_ack_1622.py",
              "fp_demo_activation_ack_1636.py", "fp_demo_activation_ack_2582.py"):
        s = (d / n).read_text()
        assert s.count(OLD) == 1 and s.count(NEW) == 1, n
        orig = Path("/opt/apex-client-mt5/fpmarkets-execution") / n
        assert s.replace(', "%s"' % NEW, "") == orig.read_text(), n


def test_handoff_copy_stages_v115_with_hash_check():
    s = Path("/opt/apex-client-mt5-handoff-v115-20261127/worker_feed_v8_fp_handoff.py").read_text()
    assert 'writer=Path("/usr/local/lib/abutron-fp-writer-fpdemo-v115rr/ApexNativeWriter.ex5")' in s
    assert 'exp_sha="%s"' % NEW in s
    assert "FP_V9_WRITER_RELEASE_MISMATCH" in s


def test_mq5_only_changes_tp_multiple():
    new = (REL / "ApexNativeWriter.mq5").read_text()
    old = Path("/usr/local/lib/abutron-fp-writer-fpdemo-v114/ApexNativeWriter.mq5").read_text()
    assert "double tpDist = 2.0 * slDist;" in old and "double tpDist = 2.0 * slDist;" not in new
    assert "PlannedRewardRisk(dirn, planTrigger, sendPrice, planSL, planTP) * slDist" in new
    # SL re-anchor lines unchanged
    for line in ("double rawSL = (dirn == \"BUY\") ? (anchorPrice - slDist) : (anchorPrice + slDist);",
                 "double slDist = (planTrigger > 0.0) ? MathAbs(planTrigger - planSL)"):
        assert line in old and line in new
    assert re.search(r'#property version\s+"1.15"', new)


def planned_rr(dirn, trig, send, sl, tp):
    """Python mirror of the MQL5 PlannedRewardRisk() for behaviour tests."""
    ref = trig if trig > 0 else send
    if not (ref > 0 and sl > 0 and tp > 0):
        return 2.0
    if dirn == "BUY":
        s, t = ref - sl, tp - ref
    elif dirn == "SELL":
        s, t = sl - ref, ref - tp
    else:
        return 2.0
    if s <= 0 or t <= 0:
        return 2.0
    rr = round(t / s * 20.0) / 20.0
    return rr if 1.5 <= rr <= 5.0 else 2.0


def test_planned_rr_mirror():
    assert planned_rr("BUY", 100.0, 100.2, 98.5, 104.5) == 3.0
    assert planned_rr("SELL", 25000.0, 0, 25030.0, 24910.0) == 3.0
    assert planned_rr("BUY", 100.0, 0, 99.0, 102.0) == 2.0
    assert planned_rr("BUY", 100.0, 0, 99.0, 101.0) == 2.0      # 1.0 < 1.5 -> fail-safe
    assert planned_rr("BUY", 100.0, 0, 99.0, 107.0) == 2.0      # 7.0 > 5 -> fail-safe
    assert planned_rr("BUY", 100.0, 0, 101.0, 103.0) == 2.0     # wrong side
    assert planned_rr("SELL", 100.0, 0, 99.0, 97.0) == 2.0      # wrong side
    assert planned_rr("BUY", 0, 0, 99.0, 103.0) == 2.0          # no reference
    assert planned_rr("XX", 100.0, 0, 99.0, 103.0) == 2.0
    assert planned_rr("BUY", 100.0, 0, 98.999, 103.0) == 3.0    # tick quantisation absorbed
    assert planned_rr("BUY", 100.0, 0, 99.0, 102.5) == 2.5
