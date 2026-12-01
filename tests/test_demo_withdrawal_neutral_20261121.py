import datetime as dt
import importlib.machinery
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest
from abutron.risk.owner_native_authority import NativeOwnerRiskError

def observed_demo_headroom(group, registered, limit):
    path="/opt/abutron-v9-demo-risk-20261121/src/abutron/risk/owner_native_authority.cashflow-candidate.py"
    loader=importlib.machinery.SourceFileLoader("withdrawal_authority_candidate", path)
    spec=importlib.util.spec_from_loader(loader.name,loader)
    x=importlib.util.module_from_spec(spec)
    loader.exec_module(x)
    return x.observed_demo_headroom(group,registered,limit)

def stage():
    path="/opt/abutron-v9-native-runtime/native_owner_risk_publisher.cashflow-candidate.py"
    loader=importlib.machinery.SourceFileLoader("native_withdrawal_candidate", path)
    spec=importlib.util.spec_from_loader(loader.name,loader)
    x=importlib.util.module_from_spec(spec)
    loader.exec_module(x)
    x.historical_demo_peak=lambda root,owner,suffixes:0
    return x

def report(epoch, equity, include_live=False):
    group={"connections":[{"environment":"DEMO","account_masked":"••••2582",
              "current_open_exposure_reconciled":True,
              "snapshot":{"equity_usd":equity,"balance_usd":equity}}]}
    if include_live:
        group["connections"].append({
              "environment":"LIVE","account_masked":"••••9392",
              "current_open_exposure_reconciled":True,
              "snapshot":{"equity_usd":90000.0,"balance_usd":90000.0}})
    return {"checked_utc":dt.datetime.fromtimestamp(epoch,dt.timezone.utc).isoformat(),
            "owners":{"owner123":group}}

def auth_headroom(group):
    reg={e["account_masked"][-4:]:{"environment":e["environment"]}
         for e in group["connections"]}
    return observed_demo_headroom(group,reg,30.0)

def test_funding_neutral_excludes_verified_withdrawal_and_deposit_across_days(tmp_path):
    m=stage()
    t=1795288000
    m.verified_demo_external_cashflow=lambda group,anchor,report_time:[]
    d0=report(t,10000,True)
    m.publish_demo_peaks(d0,tmp_path)
    assert d0["owners"]["owner123"]["demo_observed_drawdown"]["peak_equity_cents"]==1_000_000
    assert d0["owners"]["owner123"]["demo_observed_drawdown"]["cashflow_adjustment_verified"]
    events=[("2582","FP Markets","123456",t+50,-400_000,"native-sha-1")]
    m.verified_demo_external_cashflow=lambda group,anchor,report_time:events
    d1=report(t+100,6000,True)
    m.publish_demo_peaks(d1,tmp_path)
    observed=d1["owners"]["owner123"]["demo_observed_drawdown"]
    assert observed["current_equity_cents"]==600_000
    assert observed["verified_withdrawals_cents"]==400_000
    assert observed["cashflow_adjusted_current_equity_cents"]==1_000_000
    assert observed["drawdown_pct"]==0.0
    assert observed["raw_observed_drawdown_pct"]==40.0
    assert auth_headroom(d1["owners"]["owner123"])==3000.
    # Repeated broker export and restart do not award the withdrawal twice.
    m.publish_demo_peaks(d1,tmp_path)
    assert d1["owners"]["owner123"]["demo_observed_drawdown"]["verified_external_event_count"]==1
    # Carry persisted anchor and offset across calendar days, neutralize a deposit.
    events.append(("2582","FP Markets","789011",t+200,200_000,"native-sha-2"))
    d2=report(t+86400,8000,True)
    m.publish_demo_peaks(d2,tmp_path)
    obs=d2["owners"]["owner123"]["demo_observed_drawdown"]
    assert obs["verified_external_net_cents"]==-200_000
    assert obs["cashflow_adjusted_current_equity_cents"]==1_000_000
    assert obs["drawdown_pct"]==0.0
    with sqlite3.connect(tmp_path/"demo-owner-observed-peaks.sqlite3") as db:
        assert db.execute("select count(*) from verified_demo_external_cashflow").fetchone()[0]==2

def test_invalid_source_grants_no_withdrawal_credit(tmp_path):
    m=stage()
    t=1795288000
    m.verified_demo_external_cashflow=lambda group,anchor,report_time:[]
    m.publish_demo_peaks(report(t,10000),tmp_path)
    def unavailable(group,anchor,report_time):
        raise ValueError("BROKER_PROOF_UNVERIFIED")
    m.verified_demo_external_cashflow=unavailable
    d=report(t+100,6000)
    m.publish_demo_peaks(d,tmp_path)
    x=d["owners"]["owner123"]["demo_observed_drawdown"]
    assert x["cashflow_adjustment_verified"] is False
    assert x["drawdown_pct"]==40.0
    with pytest.raises(ValueError,match="DRAWDOWN_REACHED"):
        auth_headroom(d["owners"]["owner123"])

def test_verified_adjustment_still_rejects_more_than_30_percent_loss(tmp_path):
    m=stage(); t=1795288000
    m.verified_demo_external_cashflow=lambda group,anchor,report_time:[]
    m.publish_demo_peaks(report(t,10000),tmp_path)
    m.verified_demo_external_cashflow=lambda group,anchor,report_time:[
        ("2582","FP Markets","2222",t+10,-400_000,"native-sha")]
    d=report(t+100,2900) # adjusted equity 6900, real loss 31%
    m.publish_demo_peaks(d,tmp_path)
    assert d["owners"]["owner123"]["demo_observed_drawdown"]["drawdown_pct"]==31.
    with pytest.raises(ValueError,match="DRAWDOWN_REACHED"):
        auth_headroom(d["owners"]["owner123"])

def test_ticket_conflict_cannot_recredit(tmp_path):
    m=stage();t=1795288000
    m.verified_demo_external_cashflow=lambda group,anchor,report_time:[]
    m.publish_demo_peaks(report(t,10000),tmp_path)
    m.verified_demo_external_cashflow=lambda group,anchor,report_time:[
        ("2582","FP Markets","12222",t+10,-10000,"source-a")]
    m.publish_demo_peaks(report(t+50,9900),tmp_path)
    m.verified_demo_external_cashflow=lambda group,anchor,report_time:[
        ("2582","FP Markets","12222",t+10,-20000,"source-b")]
    d=report(t+60,9900)
    m.publish_demo_peaks(d,tmp_path)
    assert d["owners"]["owner123"]["demo_observed_drawdown"]["cashflow_adjustment_verified"] is False
    with sqlite3.connect(tmp_path/"demo-owner-observed-peaks.sqlite3") as db:
        assert db.execute("select sum(amount_cents) from verified_demo_external_cashflow").fetchone()[0]==-10000
