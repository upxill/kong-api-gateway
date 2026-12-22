#!/usr/bin/env bash
# Looks up the IDs of what already exists and writes ids.auto.tfvars. Changes nothing online.
# Needs DECK_KONNECT_TOKEN and an Azure CLI session (az login).
set -euo pipefail
cd "$(dirname "$0")"

APP_ID="f23750c7-ecd1-4ab7-b9cd-18b340dd67eb"
API="${DECK_KONNECT_ADDR:-https://us.api.konghq.com}"
: "${DECK_KONNECT_TOKEN:?Set DECK_KONNECT_TOKEN first}"

control_plane_id() {
  local reply
  if ! reply=$(printf 'header = "Authorization: Bearer %s"\n' "$DECK_KONNECT_TOKEN" |
    curl -sS --fail-with-body -K - "$API/v2/control-planes?filter%5Bname%5D%5Beq%5D=$1"); then
    echo "Could not read control planes. Check the token." >&2
    return 1
  fi
  printf '%s' "$reply" | python3 -c '
import json, sys
ids = [c["id"] for c in json.load(sys.stdin)["data"] if c["name"] == sys.argv[1]]
print(ids[0]) if len(ids) == 1 else sys.exit(f"Expected one control plane named {sys.argv[1]}, found {len(ids)}")' "$1"
}

EAST=$(control_plane_id kong-dp-east)
WEST=$(control_plane_id kong-dp-west)
TENANT=$(az account show --query tenantId -o tsv)
APP_OBJECT=$(az ad app show --id "$APP_ID" --query id -o tsv)
SP_OBJECT=$(az ad sp show --id "$APP_ID" --query id -o tsv)

cat > ids.auto.tfvars <<VARS
# Written by find-ids.sh. Identifiers only, no secrets.
control_planes = {
  east = { name = "kong-dp-east", id = "$EAST" }
  west = { name = "kong-dp-west", id = "$WEST" }
}

tenant_id                   = "$TENANT"
app_id                      = "$APP_ID"
app_object_id               = "$APP_OBJECT"
service_principal_object_id = "$SP_OBJECT"
VARS
echo "Wrote ids.auto.tfvars"
