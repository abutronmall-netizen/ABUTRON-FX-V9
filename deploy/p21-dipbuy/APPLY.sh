#!/bin/bash
# DRAFT - DO NOT RUN without David's explicit approval of THIS change.
# Installs p21 DIPBUY in SHADOW on FP demos only. No terminal/EA/chart/position/CRM changes.
# Usage: bash APPLY.sh [--daemon-reload] 0512 [1622 1636 2582]
#   Without --daemon-reload the drop-ins are written but systemd keeps the old config (dry install).
set -euo pipefail
umask 077
# Overlay = only the p21 files (dipbuy.py, runtime.py, entry_quality_gate.py, test, deploy/p21-dipbuy).
# p21 = exact copy of the server's p20 tree + overlay, so nothing else (data/, binaries) can drift.
TAR=/root/staging/p21-dipbuy-overlay-20261201.tar.gz
TAR_SHA_EXPECTED="@TAR_SHA256@"
SRC=/opt/abutron-v9-fp13-p20-trend-h4-20261201
BASE_RUNTIME_SHA=cc8526daf6d777e51c3d909f8029bccd5dfa9b607b18c8042c088f35ee47f234
BASE_GATE_SHA=0208948e7e50714ddb0b3146973293869ccf83d68445fb53fb34ab2ec9b7dc9d
DEST=/opt/abutron-v9-fp13-p21-dipbuy-20261201
PY=/opt/abutron-v9-brain/.venv-a88f373/bin/python
DROPIN_NAME=zzzzzzzzzzzzzzzzzzzzz-p21-dipbuy-20261201.conf    # 21 z: sorts after the p20 trend drop-in (20 z)
ALLOWED="0512 1622 1636 2582"
RELOAD=0
ACCTS=()
for a in "$@"; do
  case "$a" in --daemon-reload) RELOAD=1 ;; *) ACCTS+=("$a") ;; esac
done
[ ${#ACCTS[@]} -gt 0 ] || { echo "usage: APPLY.sh [--daemon-reload] <acct>..."; exit 2; }
for a in "${ACCTS[@]}"; do
  [[ " $ALLOWED " == *" $a "* ]] || { echo "REFUSED: $a is not one of the four FP demos"; exit 3; }
  [ "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("environment",""))' /var/lib/abutron-v9-production-fp-$a/native-cost-report.json)" = "DEMO" ] \
    || { echo "REFUSED: $a cost report is not DEMO"; exit 3; }
  [ -d /etc/systemd/system/abutron-v9-production-fp-$a.service.d ] || { echo "REFUSED: no drop-in dir for $a"; exit 3; }
done
echo "$TAR_SHA_EXPECTED  $TAR" | sha256sum -c -
TS=$(date -u +%Y%m%dT%H%M%SZ)
B=/root/backups/p21-dipbuy-$TS
mkdir -p "$B"
# ---- backup (MANIFEST / SHA256SUMS / REVERT) before any change
for a in "${ACCTS[@]}"; do
  D=/etc/systemd/system/abutron-v9-production-fp-$a.service.d
  mkdir -p "$B/$a/dropins"
  cp -a "$D"/. "$B/$a/dropins/"
  systemctl show abutron-v9-production-fp-$a.service -p Environment -p WorkingDirectory > "$B/$a/systemctl-show.before.txt"
done
{
  echo "p21 DIPBUY shadow install $TS (UTC) accounts: ${ACCTS[*]}"
  echo "code: $DEST = cp -a $SRC + overlay $TAR sha256 $TAR_SHA_EXPECTED"
  echo "drop-in: /etc/systemd/system/abutron-v9-production-fp-<acct>.service.d/$DROPIN_NAME"
  echo "daemon-reload: $RELOAD"
  echo "untouched: terminals, EA v1.16, charts, positions, CRM switches/ACKs, live accounts, trend drop-in"
} > "$B/MANIFEST"
cat > "$B/REVERT" <<REV
#!/bin/bash
# Reverts p21 DIPBUY: removes the p21 drop-in -> services fall back to the p20 trend drop-in. Code dir + dipbuy files are inert and kept.
set -euo pipefail
ACCTS=("\$@"); [ \${#ACCTS[@]} -gt 0 ] || ACCTS=(${ACCTS[*]})
for a in "\${ACCTS[@]}"; do
  rm -f /etc/systemd/system/abutron-v9-production-fp-\$a.service.d/$DROPIN_NAME
done
systemctl daemon-reload
for a in "\${ACCTS[@]}"; do systemctl show abutron-v9-production-fp-\$a.service -p WorkingDirectory; done
REV
chmod 700 "$B/REVERT"
# ---- code (new directory; nothing points at it until the drop-in)
if [ -e "$DEST" ]; then echo "REFUSED: $DEST exists"; exit 4; fi
echo "$BASE_RUNTIME_SHA  $SRC/src/abutron/agent/runtime.py" | sha256sum -c - || { echo "REFUSED: p20 runtime.py changed since the patch"; exit 4; }
echo "$BASE_GATE_SHA  $SRC/src/abutron/agent/entry_quality_gate.py" | sha256sum -c - || { echo "REFUSED: p20 gate changed since the patch"; exit 4; }
cp -a "$SRC" "$DEST"
find "$DEST" -name __pycache__ -prune -exec rm -rf {} +
tar xzf "$TAR" -C "$DEST"
( cd "$DEST" && sha256sum -c deploy/p21-dipbuy/OVERLAY.SHA256SUMS ) || { echo "OVERLAY CHECK FAILED"; exit 4; }
( cd "$DEST" && PYTHONPATH=src "$PY" -m pytest -q -p no:cacheprovider tests/test_dipbuy_p21.py tests/test_trend_h4.py -k "not test_one_candidate_per_bar_then_already_decided" ) \
  || { echo "TESTS FAILED - code left in $DEST, no drop-in written"; exit 5; }
# ---- drop-ins
for a in "${ACCTS[@]}"; do
  sed "s/@ACCT@/$a/g" "$DEST/deploy/p21-dipbuy/dropin-TEMPLATE.conf" > "/etc/systemd/system/abutron-v9-production-fp-$a.service.d/$DROPIN_NAME"
  cp -a "/etc/systemd/system/abutron-v9-production-fp-$a.service.d/$DROPIN_NAME" "$B/$a/dropin-installed.conf"
done
( cd "$B" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS )
if [ "$RELOAD" = 1 ]; then
  systemctl daemon-reload
  for a in "${ACCTS[@]}"; do
    systemctl show abutron-v9-production-fp-$a.service -p Environment | tr ' ' '\n' | grep -E "ABUTRON_(DIPBUY|STRATEGY|TF_MODE)" || true
  done
fi
echo "done. backup: $B   revert: bash $B/REVERT ${ACCTS[*]}"
