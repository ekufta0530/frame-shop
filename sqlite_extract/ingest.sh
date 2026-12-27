#!/usr/bin/env bash
# Pick up the on-prem store's latest LifeSaver upload -- from the shared Drive
# folder (manual uploads) or the website's upload inbox (the POS machine's
# POST /api/upload/<store>), whichever is newer -- and, if it is new and passes
# the checks, publish it as the live lifesaver.sqlite (which the website reads).
# See sqlite_extract/ingest.py for what "new" and "passes" mean.
#
#   DRIVE_FOLDER_ID=... DRIVE_TOKEN=$(gcloud auth print-access-token ...) sqlite_extract/ingest.sh
#
# Without DRIVE_FOLDER_ID only the inbox is checked. INBOX=off skips the inbox.
#
# STORE_ID picks the on-prem store (default wheatons). Its live DB is its `data` in stores.toml
# (override with LIVE); everything else sits next to it, in BASE:
#   $BASE/lifesaver.sqlite              live DB
#   $BASE/archive/lifesaver-<ts>.sqlite the live DB each publish replaced
#   $BASE/raw/<ts>/*.dbf                the source tables each publish was built from
#   $BASE/ingest/state.json             last upload processed + outcome
#   gs://$DATA_BUCKET/uploads/<store>/  the inbox: API uploads, written by the website
# Wheaton's BASE is the bucket root; newer stores use gs://$DATA_BUCKET/stores/<id>.
#
# Sets published=true|false in $GITHUB_OUTPUT. Exits non-zero when an upload
# is rejected (once per upload -- state.json remembers it).
# Needs: gcloud auth with write access to the bucket. FORCE=true reprocesses.

set -euo pipefail

DATA_BUCKET="${DATA_BUCKET:-frame-shop-511616-lifesaver-data}"
STORE_ID="${STORE_ID:-wheatons}"
INBOX="${INBOX:-gs://$DATA_BUCKET/uploads/$STORE_ID/}"
SOURCE_ARGS=()
if [ -n "${DRIVE_FOLDER_ID:-}" ]; then
  : "${DRIVE_TOKEN:?set DRIVE_TOKEN (drive.readonly access token)}"
  SOURCE_ARGS+=(--folder "$DRIVE_FOLDER_ID")
fi
if [ "$INBOX" != off ]; then
  GCS_TOKEN="${GCS_TOKEN:-$(gcloud auth print-access-token)}"
  export GCS_TOKEN
  SOURCE_ARGS+=(--inbox "$INBOX")
fi
[ ${#SOURCE_ARGS[@]} -gt 0 ] || { echo "nothing to check: set DRIVE_FOLDER_ID and/or leave INBOX on" >&2; exit 1; }
if [ -z "${LIVE:-}" ]; then
  LIVE="$(STORE_ID="$STORE_ID" python -c '
import os, sys
from core.stores import load_stores
sid = os.environ["STORE_ID"]
s = next((s for s in load_stores() if s.id == sid), None)
if not s or not s.on_prem or not s.data.startswith("gs://"):
    sys.exit(f"{sid!r} is not an on-prem store with gs:// data in stores.toml")
print(s.data)
')"
fi
BASE="${LIVE%/*}"
STATE="$BASE/ingest/state.json"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
FORCE_ARG=()
[ "${FORCE:-false}" = true ] && FORCE_ARG=(--force)
published=false

if ! gcloud storage cp "$STATE" "$WORK/state.json" 2>/dev/null; then
  echo "{}" > "$WORK/state.json"
fi

echo "==> $STORE_ID: look for a new upload (Drive folder: ${DRIVE_FOLDER_ID:-none}; inbox: $INBOX)"
python -m sqlite_extract.ingest check "${SOURCE_ARGS[@]}" \
  --state "$WORK/state.json" --candidate "$WORK/candidate.json" ${FORCE_ARG[@]+"${FORCE_ARG[@]}"}
if [ ! -f "$WORK/candidate.json" ]; then
  echo "published=$published" >> "${GITHUB_OUTPUT:-/dev/null}"
  exit 0
fi

echo "==> build + check lifesaver.sqlite"
CURRENT_ARG=()
if gcloud storage cp "$LIVE" "$WORK/live.sqlite"; then
  CURRENT_ARG=(--current "$WORK/live.sqlite")
fi
rc=0
python -m sqlite_extract.ingest run --candidate "$WORK/candidate.json" \
  --state "$WORK/state.json" --work "$WORK/out" ${CURRENT_ARG[@]+"${CURRENT_ARG[@]}"} ${FORCE_ARG[@]+"${FORCE_ARG[@]}"} || rc=$?

if [ "$rc" -eq 0 ] && [ -f "$WORK/out/lifesaver.sqlite" ]; then
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  echo "==> publish to $LIVE"
  gcloud storage cp "$WORK/out/raw/*" "$BASE/raw/$ts/"
  if [ ${#CURRENT_ARG[@]} -gt 0 ]; then
    gcloud storage cp "$LIVE" "$BASE/archive/lifesaver-$ts.sqlite"
  fi
  gcloud storage cp "$WORK/out/lifesaver.sqlite" "$LIVE"
  published=true
fi

# last, so a failed publish above leaves state alone and the next run retries
gcloud storage cp "$WORK/state.json" "$STATE"
echo "published=$published" >> "${GITHUB_OUTPUT:-/dev/null}"
exit "$rc"
