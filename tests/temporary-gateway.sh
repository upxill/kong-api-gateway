#!/usr/bin/env bash
# Starts a temporary copy of the gateway in Docker, for the regression tests on GitHub.
#
#   bash tests/temporary-gateway.sh up     start it and wait until both regions answer
#   bash tests/temporary-gateway.sh down   remove it
#
# It starts one Kong for each region, the two demo backends, and HAProxy with haproxy.cfg.
# Each Kong joins its real control plane in Konnect, so it runs the live configuration.
#
# Needs EAST_CERT, EAST_KEY, WEST_CERT and WEST_KEY: the contents of the data plane certificates.
set -euo pipefail
cd "$(dirname "$0")/.."

NETWORK=kong-test
NAMES="test-lb test-kong-east test-kong-west test-backend-a test-backend-b"
FILES="${RUNNER_TEMP:-/tmp}/kong-test"

down() {
  for name in $NAMES; do docker rm -f "$name" > /dev/null 2>&1 || true; done
  docker network rm "$NETWORK" > /dev/null 2>&1 || true
  rm -rf "$FILES"
}

setting() { # setting <file> <name>: read a quoted value from a Helm values file
  awk -F'"' -v name="$2:" '$1 ~ "^ *" name " *$" { print $2; exit }' "$1"
}

start_kong() { # start_kong <region> <values file>
  local region=$1 values=$2 name value
  local options=()
  for name in cluster_control_plane cluster_server_name cluster_telemetry_endpoint cluster_telemetry_server_name; do
    value=$(setting "$values" "$name")
    [ -n "$value" ] || { echo "$name is missing in $values" >&2; exit 1; }
    options+=(-e "KONG_$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')=$value")
  done
  # haproxy.cfg expects the names kong-east and kong-west on port 30443
  docker run -d --name "test-kong-$region" --hostname "github-test-$region" \
    --network "$NETWORK" --network-alias "kong-$region" \
    -v "$FILES/$region:/certs:ro" "${options[@]}" \
    -e KONG_ROLE=data_plane -e KONG_DATABASE=off -e KONG_KONNECT_MODE=on -e KONG_VITALS=off \
    -e KONG_CLUSTER_MTLS=pki -e KONG_CLUSTER_CERT=/certs/tls.crt -e KONG_CLUSTER_CERT_KEY=/certs/tls.key \
    -e KONG_LUA_SSL_TRUSTED_CERTIFICATE=system -e KONG_ADMIN_LISTEN=off \
    -e "KONG_PROXY_LISTEN=0.0.0.0:30443 ssl" -e KONG_PROXY_ACCESS_LOG=off \
    "kong/kong-gateway:$(setting values.yaml tag)" > /dev/null
}

start_backend() { # answers to the name that Kong uses inside the real clusters
  docker run -d --name "test-backend-$1" --network "$NETWORK" \
    --network-alias "backend-$1.backends.svc.cluster.local" \
    hashicorp/http-echo:1.0 -listen=:80 "-text=Hello from backend $2" > /dev/null
}

wait_for_both() {
  local seen="" answer region
  for _ in $(seq 1 60); do
    answer=$(curl -sk --max-time 5 -o /dev/null -D - https://localhost:9443/health | tr -d '\r' || true)
    if grep -qE '^HTTP/[0-9.]+ 200' <<< "$answer"; then
      region=$(awk 'tolower($1) == "x-region:" { print $2 }' <<< "$answer")
      case " $seen " in *" $region "*) ;; *) seen="$seen $region"; echo "$region is ready" ;; esac
    fi
    case "$seen" in *east*west* | *west*east*) return 0 ;; esac
    sleep 2
  done
  echo "Not ready after two minutes. Ready so far:${seen:- none}" >&2
  for region in east west; do
    echo "--- Kong $region" >&2
    docker logs --tail 30 "test-kong-$region" >&2 2>&1 || true
  done
  echo "--- HAProxy" >&2
  docker logs --tail 10 test-lb >&2 2>&1 || true
  return 1
}

up() {
  : "${EAST_CERT:?}" "${EAST_KEY:?}" "${WEST_CERT:?}" "${WEST_KEY:?}"
  down
  mkdir -p "$FILES/east" "$FILES/west" "$FILES/lb"
  printf '%s\n' "$EAST_CERT" > "$FILES/east/tls.crt"
  printf '%s\n' "$EAST_KEY" > "$FILES/east/tls.key"
  printf '%s\n' "$WEST_CERT" > "$FILES/west/tls.crt"
  printf '%s\n' "$WEST_KEY" > "$FILES/west/tls.key"
  openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=localhost" \
    -keyout "$FILES/lb/key" -out "$FILES/lb/cert" 2> /dev/null
  cat "$FILES/lb/cert" "$FILES/lb/key" > "$FILES/lb/lb.pem"
  # The containers run as other users and must be able to read these
  chmod -R a+rX "$FILES"

  docker network create "$NETWORK" > /dev/null
  start_backend a A
  start_backend b B
  start_kong east values.yaml
  start_kong west values.west.yaml
  docker run -d --name test-lb --network "$NETWORK" -p 127.0.0.1:9443:8443 \
    -v "$PWD/haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro" \
    -v "$FILES/lb/lb.pem:/usr/local/etc/haproxy/lb.pem:ro" haproxy:lts > /dev/null
  wait_for_both
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  *) echo "Usage: bash tests/temporary-gateway.sh up | down" >&2; exit 1 ;;
esac
