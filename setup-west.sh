#!/usr/bin/env bash
# Creates the west control plane in Konnect, registers a client certificate for its
# data plane, and writes the addresses to values.west.yaml. Safe to run again.
#
# Usage: export DECK_KONNECT_TOKEN, then run:  bash setup-west.sh
set -euo pipefail
cd "$(dirname "$0")"

NAME="kong-dp-west"
API="${DECK_KONNECT_ADDR:-https://us.api.konghq.com}"
: "${DECK_KONNECT_TOKEN:?Set DECK_KONNECT_TOKEN first}"

# Keeps the token out of the process list
konnect() {
  printf 'header = "Authorization: Bearer %s"\n' "$DECK_KONNECT_TOKEN" |
    curl -sS --fail-with-body -K - -H "Content-Type: application/json" "$@"
}

find_control_plane() {
  local reply
  if ! reply=$(konnect "$API/v2/control-planes?filter%5Bname%5D%5Beq%5D=$NAME"); then
    echo "Could not read control planes. Check that the token is valid and has access." >&2
    return 1
  fi
  printf '%s' "$reply" | python3 -c '
import json, sys
found = [c for c in json.load(sys.stdin)["data"] if c["name"] == sys.argv[1]]
print(json.dumps(found[0]) if found else "")' "$NAME"
}

echo "Looking for $NAME in Konnect..."
DETAILS=$(find_control_plane)
if [ -n "$DETAILS" ]; then
  echo "Found it."
else
  read -r -p "Create control plane $NAME in Konnect? Your plan may charge for it. [y/N] " ANSWER
  [ "$ANSWER" = "y" ] || { echo "Stopped. Nothing was created."; exit 1; }
  DETAILS=$(konnect -X POST "$API/v2/control-planes" \
    -d "{\"name\": \"$NAME\", \"cluster_type\": \"CLUSTER_TYPE_CONTROL_PLANE\"}")
  echo "Created it."
fi

if [ ! -f tls-west.crt ] && [ ! -f tls-west.key ]; then
  (umask 077; openssl req -new -x509 -nodes -newkey rsa:2048 -days 1095 \
    -subj "/CN=$NAME/C=US" -keyout tls-west.key -out tls-west.crt 2> /dev/null)
  echo "Created tls-west.crt and tls-west.key (valid for 3 years)."
elif [ ! -f tls-west.crt ] || [ ! -f tls-west.key ]; then
  echo "Found only one of tls-west.crt and tls-west.key. Restore the other, or move both away." >&2
  exit 1
fi

ID=$(printf '%s' "$DETAILS" | python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')
CERTS="$API/v2/control-planes/$ID/dp-client-certificates"
REGISTERED=$(konnect "$CERTS" | python3 -c '
import json, sys
reply = json.load(sys.stdin)
mine = open("tls-west.crt").read().split()
items = reply.get("items") or reply.get("data") or []
print(any(i.get("cert", "").split() == mine for i in items))')
if [ "$REGISTERED" = "True" ]; then
  echo "Certificate is already registered."
else
  python3 -c 'import json; print(json.dumps({"cert": open("tls-west.crt").read()}))' > .west-cert.json
  trap 'rm -f .west-cert.json' EXIT
  konnect -X POST "$CERTS" -d @.west-cert.json > /dev/null
  echo "Registered the certificate."
fi

printf '%s' "$DETAILS" | python3 -c '
import json, sys
from urllib.parse import urlparse
config = json.load(sys.stdin)["config"]
cp = urlparse(config["control_plane_endpoint"]).hostname
tp = urlparse(config["telemetry_endpoint"]).hostname
if not cp or not tp:
    sys.exit("Konnect did not return the control plane addresses")
if cp in open("values.yaml").read():
    sys.exit("Konnect returned the east address. values.west.yaml was not changed.")
with open("values.west.yaml", "w") as file:
    file.write(f"""# West only. Use after values.yaml:  -f values.yaml -f values.west.yaml
# Written by setup-west.sh
env:
  cluster_control_plane: "{cp}:443"
  cluster_server_name: "{cp}"
  cluster_telemetry_endpoint: "{tp}:443"
  cluster_telemetry_server_name: "{tp}"
""")
print(f"Wrote values.west.yaml for {cp}")'
echo "Done. Next: deck gateway diff kong.west.yaml"
