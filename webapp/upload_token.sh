#!/usr/bin/env bash
# Mint (or rotate) an on-prem store's upload token: what its POS machine sends as
# "Authorization: Bearer <token>" to POST /api/upload/<store>. Prints the upload URL and the token
# once; put both in the uploader's config on that machine. Rotating stops the old token working.
#   webapp/upload_token.sh wheatons           # new token for wheatons (replaces any old one)
#   webapp/upload_token.sh wheatons --revoke  # wheatons can no longer upload
#   webapp/upload_token.sh --list             # which stores have a token
# Needs webapp/deploy.sh to have run once since uploads were added (it creates the secret and wires it in).
set -euo pipefail
cd "$(dirname "$0")"
source config.sh

current() { gcloud secrets versions access latest --secret "$UPLOAD_TOKENS_NAME" --project "$PROJECT"; }

if [[ "${1:-}" == "--list" ]]; then
  current | python3 -c "import json, sys; print('\n'.join(sorted(json.load(sys.stdin))) or '(none)')"
  exit 0
fi
STORE="${1:?usage: webapp/upload_token.sh <store id> [--revoke] | --list}"
ACTION="${2:-mint}"

# only on-prem stores take uploads
python3 - "$STORE" <<'EOF'
import sys, tomllib
stores = {s["id"]: s for s in tomllib.load(open("../stores.toml", "rb"))["store"]}
s = stores.get(sys.argv[1])
if not s or s.get("tier") != "on-prem":
    sys.exit(f"{sys.argv[1]!r} is not an on-prem store in stores.toml (on-prem: "
             f"{', '.join(k for k, v in stores.items() if v.get('tier') == 'on-prem') or 'none'})")
EOF

TOKEN=""
[[ "$ACTION" == --revoke ]] || TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(32), end='')")
current | STORE="$STORE" TOKEN="$TOKEN" python3 -c '
import json, os, sys
t = json.load(sys.stdin)
if os.environ["TOKEN"]:
    t[os.environ["STORE"]] = os.environ["TOKEN"]
else:
    t.pop(os.environ["STORE"], None)
print(json.dumps(t), end="")' | gcloud secrets versions add "$UPLOAD_TOKENS_NAME" --project "$PROJECT" --data-file=- >/dev/null

# the service reads the secret at startup: roll a new revision so the change takes effect now
gcloud run services update "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --update-secrets "UPLOAD_TOKENS=${UPLOAD_TOKENS_NAME}:latest" --quiet >/dev/null

if [[ -z "$TOKEN" ]]; then
  echo "revoked: $STORE can no longer upload"
else
  URL=$(gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" --format 'value(status.url)')
  echo "upload URL: $URL/api/upload/$STORE"
  echo "token:      $TOKEN"
  echo "(shown once -- it is a credential; anyone holding it can send data for $STORE)"
fi
