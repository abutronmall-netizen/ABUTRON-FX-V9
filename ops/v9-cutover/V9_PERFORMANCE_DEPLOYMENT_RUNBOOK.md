# V9 Performance-Update Deployment Runbook

**Branch:** `arena/a097f5f5-abutron-fx-v9`  
**Head:** `cc5e98a`  
**Status:** Code tested (1077 passed, 4 skipped, 0 failures) — **NOT yet deployed to production host**

This runbook covers deploying the performance optimizations and the
backtest/test tooling to the Ubuntu + Wine + MT5 host. It follows the
existing `ops/v9-cutover/` conventions.

**Scope:** Source deployment only. No LIVE trading settings are changed.
All existing account bindings, risk settings, and the LIVE OFF state are
preserved. The user runs this manually on the host.

---

## 1. What changed

### Performance hot-path fixes

| File | Change | Impact |
|---|---|---|
| `src/abutron/main.py` | `engine_tick()` and `dispatch_loop()` now process accounts concurrently via `ThreadPoolExecutor` (8 workers). Brain decision passes serialized under `_brain_lock`. | I/O-bound feed reads overlap across accounts; one slow account no longer stalls the whole pipeline. |
| `src/abutron/db.py` | SQLite WAL mode + `synchronous=NORMAL` + `temp_store=MEMORY` + 64MB page cache. Batch write methods (`add_candidates_batch`, `set_candidate_states_batch`, `add_receipts_batch`, `add_ledger_batch`). Batch candidate load (`get_candidates_batch`). | Eliminates per-write fsync stalls; one commit for N writes; N+1 query pattern removed. |
| `src/abutron/execution/dispatcher.py` | `dispatch_account()` and `_block_for_incomplete_exposure()` use batch candidate loads + batch state updates. | Single query instead of N per-candidate loads. |
| `src/abutron/brain/signals.py` | `_ema_series`, `_rsi_series`, `_adx_series` use `scipy.signal.lfilter` (C-speed IIR filtering) with Python fallback. `OrderFlowEngine` cached at module level. ADX `UnboundLocalError` bug fixed. | Indicator computation moves from Python loop to C; eliminates per-call engine allocation. |
| `src/abutron/config.py` | New `BRAIN_MC_ENABLED` flag (default `true`). | Can disable MC dropout for live trading where uncertainty is reported but never gated. |
| `src/abutron/apex/engine.py` | Respects `BRAIN_MC_ENABLED` — sets `mc_samples=1` when disabled. | Skips 16× stochastic forward passes per prediction per ensemble member. |

### New tooling

| File | Purpose |
|---|---|
| `scripts/run_week_backtest_200.py` | One-week backtest with $200 equity using synthetic M5 data. |
| `scripts/run_live_demo_test.py` | Live DEMO test runner that consumes **real MT5-exported** candle data (JSON or CSV). |

---

## 2. Pre-deployment checks (on the host)

Run these before touching any production files:

```bash
# 1. Confirm current service state
systemctl list-units --type=service --state=active | grep abutron

# 2. Record current EX5 SHA-256 pins (for rollback reference)
sha256sum /opt/abutron-v9-native-runtime/mql5/*.ex5 2>/dev/null || true

# 3. Confirm LIVE accounts are OFF
#    (Check via the portal or CRM — no LIVE settings should change)

# 4. Verify current production source revision
cd /opt/abutron-v9-native-runtime 2>/dev/null && git rev-parse HEAD || echo "Not a git checkout"

# 5. Check available disk space
df -h /opt /var/lib/abutron
```

---

## 3. Deployment steps

### Step A — Stage the updated source

```bash
# On the Ubuntu host, clone or pull the branch to a staging directory
cd /opt
git clone https://github.com/abutronmall-netizen/ABUTRON-FX-V9.git abutron-v9-perf-stage
cd abutron-v9-perf-stage
git checkout arena/a097f5f5-abutron-fx-v9
git pull origin arena/a097f5f5-abutron-fx-v9

# Verify the head commit
git rev-parse HEAD   # should be cc5e98a
```

### Step B — Run the test suite on the staged source

```bash
cd /opt/abutron-v9-perf-stage

# Install dependencies if needed
pip install --break-system-packages sqlalchemy fastapi uvicorn requests numpy pytest

# Run the full suite
PYTHONPATH=src python3 -m pytest tests/ --tb=short -q

# Expected: 1077 passed, 4 skipped, 0 failures
```

### Step C — Run the $200 one-week backtest (synthetic data)

```bash
cd /opt/abutron-v9-perf-stage
PYTHONPATH=src python3 scripts/run_week_backtest_200.py

# Expected output: results table + JSON report at data/results/week_backtest_200.json
```

### Step D — Run the live DEMO test (real MT5 data)

Export one week of M5 candles from MT5 (Tools → Strategy Tester, or the
ApexMarketFeedV3 EA's Files output), then:

```bash
cd /opt/abutron-v9-perf-stage

# JSON export (preferred)
PYTHONPATH=src python3 scripts/run_live_demo_test.py \
    --data /path/to/mt5_export.json \
    --equity 200

# CSV export
PYTHONPATH=src python3 scripts/run_live_demo_test.py \
    --data /path/to/candles.csv \
    --equity 200 \
    --symbol EURUSD

# To disable MC dropout for a faster, production-like run:
PYTHONPATH=src python3 scripts/run_live_demo_test.py \
    --data /path/to/mt5_export.json \
    --equity 200 \
    --mc-samples 1
```

Report is saved to `data/results/live_demo_test_<timestamp>.json`.

### Step E — Deploy source to production runtime

**Only proceed if Steps B–D pass.** Back up existing files first:

```bash
# Create a timestamped backup of the current production source
TS=$(date +%Y%m%dT%H%M%SZ)
BACKUP=/var/backups/v9-perf-update-${TS}
mkdir -p "$BACKUP"
cp -r /opt/abutron-v9-native-runtime/src "$BACKUP/src"
cp -r /opt/abutron-v9-native-runtime/scripts "$BACKUP/scripts" 2>/dev/null || true
echo "Backup created at $BACKUP"

# Copy the updated source files (only the changed files)
cp -r /opt/abutron-v9-perf-stage/src/abutron/* \
      /opt/abutron-v9-native-runtime/src/abutron/

# Copy the new scripts
cp /opt/abutron-v9-perf-stage/scripts/run_week_backtest_200.py \
   /opt/abutron-v9-native-runtime/scripts/
cp /opt/abutron-v9-perf-stage/scripts/run_live_demo_test.py \
   /opt/abutron-v9-native-runtime/scripts/

# Preserve file ownership
chown -R abutron:abutron /opt/abutron-v9-native-runtime/src/abutron/
chown -R abutron:abutron /opt/abutron-v9-native-runtime/scripts/
```

### Step F — Restart services

Restart the V9 runtime services to pick up the updated source:

```bash
# Restart the main runtime (engine tick + dispatch + portal)
systemctl restart abutron-v9-production-6207.service

# Restart the session manager if it loads the updated modules
systemctl restart abutron-client-mt5-manager.service

# Check service status
systemctl status abutron-v9-production-6207.service --no-pager
systemctl status abutron-client-mt5-manager.service --no-pager

# Verify the portal is responding
curl -s -o /dev/null -w "%{http_code}" https://localhost:8000/ 2>/dev/null || true
```

### Step G — Post-deployment verification

```bash
# 1. Check the engine is ticking (watch the event log)
tail -f /var/lib/abutron/v9/events.jsonl | grep engine.tick

# 2. Verify MT5 terminals are still CONNECTED
#    (Check via the session manager status or portal)

# 3. Confirm LIVE accounts remain OFF
#    (Check via the portal or CRM — no LIVE settings should have changed)

# 4. Run a quick backtest from the production source
cd /opt/abutron-v9-native-runtime
PYTHONPATH=src python3 scripts/run_week_backtest_200.py
```

---

## 4. Rollback

If anything goes wrong after deployment:

```bash
# 1. Stop the V9 services
systemctl stop abutron-v9-production-6207.service
systemctl stop abutron-client-mt5-manager.service

# 2. Restore from backup (use the timestamp from Step E)
BACKUP=/var/backups/v9-perf-update-<timestamp>
rm -rf /opt/abutron-v9-native-runtime/src/abutron
cp -r "$BACKUP/src/abutron" /opt/abutron-v9-native-runtime/src/
chown -R abutron:abutron /opt/abutron-v9-native-runtime/src/abutron/

# 3. Restart services
systemctl restart abutron-v9-production-6207.service
systemctl restart abutron-client-mt5-manager.service

# 4. Verify services are back to normal
systemctl status abutron-v9-production-6207.service --no-pager
```

---

## 5. Performance tuning (optional)

After deployment, you can tune the new config flags via environment
variables in the systemd unit or a `.env` file:

| Variable | Default | Description |
|---|---|---|
| `ABUTRON_BRAIN_MC_ENABLED` | `true` | Set to `false` to disable MC dropout (skips 16× forward passes per prediction). Decisions are identical; only reported uncertainty is less granular. Recommended for live trading. |
| `ABUTRON_BRAIN_MC_SAMPLES` | `16` | Number of MC dropout samples. Only used when `BRAIN_MC_ENABLED=true`. |
| `ABUTRON_ENGINE_TICK` | `30` | Engine tick interval in seconds. |
| `ABUTRON_DATA_ROOT` | `data` | Data root for engine DB, event log, and brain files. |

**To enable MC dropout off for live trading:**

```bash
# In the systemd unit or environment
export ABUTRON_BRAIN_MC_ENABLED=false
systemctl daemon-reload
systemctl restart abutron-v9-production-6207.service
```

---

## 6. What this deployment does NOT do

- **Does not change LIVE trading settings** — LIVE accounts remain OFF.
- **Does not change risk parameters** — per-trade risk, portfolio cap, and trailing settings are unchanged.
- **Does not recompile MQL5 EA binaries** — the existing EX5 SHA-256 pins remain valid.
- **Does not touch broker account bindings or secrets** — all account isolation is preserved.
- **Does not increase retry counts** — no retry-count changes.
- **Does not deploy anonymized source** — only the actual updated source files are copied.

---

## 7. Evidence to collect after deployment

- [ ] Test suite output (1077 passed, 4 skipped, 0 failures)
- [ ] $200 one-week backtest report (`data/results/week_backtest_200.json`)
- [ ] Live DEMO test report with real MT5 data (`data/results/live_demo_test_*.json`)
- [ ] Service status output after restart
- [ ] Event log tail showing engine ticks
- [ ] MT5 terminal heartbeat status (CONNECTED)
- [ ] LIVE account OFF confirmation
