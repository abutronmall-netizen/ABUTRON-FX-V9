#!/bin/bash
# DRAFT standalone revert (APPLY also writes /root/backups/p21-dipbuy-<ts>/REVERT).
# Removes the p21 DIPBUY drop-in so the services fall back to the p20 TREND_H4_V6 drop-in.
# Leaves code dir and dipbuy-* data files (inert). Never touches terminals, EA, positions, CRM.
set -euo pipefail
DROPIN_NAME=zzzzzzzzzzzzzzzzzzzzz-p21-dipbuy-20261201.conf
ACCTS=("$@"); [ ${#ACCTS[@]} -gt 0 ] || ACCTS=(0512 1622 1636 2582)
for a in "${ACCTS[@]}"; do
  case " 0512 1622 1636 2582 " in *" $a "*) ;; *) echo "REFUSED: $a"; exit 3 ;; esac
  rm -f "/etc/systemd/system/abutron-v9-production-fp-$a.service.d/$DROPIN_NAME"
done
systemctl daemon-reload
for a in "${ACCTS[@]}"; do systemctl show abutron-v9-production-fp-$a.service -p WorkingDirectory; done
