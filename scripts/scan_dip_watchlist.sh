#!/usr/bin/env bash
# Daily dip scanner: "-4% over 5 sessions -> 15-delta put credit spread".
#
# Runs the scanner against the validated watchlist (KO, PEP, MO, KMB, JNJ,
# MRK, ABBV, MCD, WMT, CL, T, VZ, PFE, IWM, QQQ, XLK, SCHD, VWO) and prints
# a trade plan for every name currently triggering the dip rule.
#
# Examples:
#   ./scripts/scan_dip_watchlist.sh
#   ./scripts/scan_dip_watchlist.sh --alert-only
#   ./scripts/scan_dip_watchlist.sh --json > /tmp/dip_scan.json
#   ./scripts/scan_dip_watchlist.sh --threshold -3 --dte 10
#   SCAN_REGIME=0 ./scripts/scan_dip_watchlist.sh   # skip the regime block
#
# Cron (run just after the US close, weekdays only):
#   35 16 * * 1-5  /path/to/stock_hunter/scripts/scan_dip_watchlist.sh --alert-only >> /path/to/stock_hunter/logs/dip_scan.log 2>&1
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-$ROOT/venv/bin/python}"
if [[ ! -x "$PYTHON" ]]; then
  echo "error: python not found at $PYTHON (set PYTHON=... to override)" >&2
  exit 1
fi

# Regime check is on by default. Pass --no-regime (or SCAN_REGIME=0) to skip
# the extra yfinance pull when you only want the dip table.
if [[ "${SCAN_REGIME:-1}" == "0" ]]; then
  exec env PYTHONPATH=src "$PYTHON" -m stock_hunter.dip_scanner "$@"
fi
exec env PYTHONPATH=src "$PYTHON" -m stock_hunter.dip_scanner --regime "$@"
