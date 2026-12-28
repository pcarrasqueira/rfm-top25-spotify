#!/usr/bin/env bash
# Antena 3 only: ephemeral official WARP client, local transport, no Spotify secrets.
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != true || "${RUNNER_ENVIRONMENT:-}" != github-hosted || "${RUNNER_OS:-}" != Linux ]]; then
  echo "Antena 3 WARP setup is restricted to ephemeral GitHub-hosted Linux runners."
  exit 1
fi

state="${RUNNER_TEMP:?}/antena3-warp"
trace=https://www.cloudflare.com/cdn-cgi/trace
port=40000

cleanup() {
  local failed=0
  if [[ -f "$state/registration-attempted" ]]; then
    timeout 15 warp-cli --accept-tos disconnect > /dev/null 2>&1 || true
    if timeout 20 warp-cli --accept-tos registration delete > /dev/null 2>&1; then
      echo "Ephemeral WARP registration removed."
      rm -f "$state/registration-attempted"
    else
      echo "::error::Could not confirm removal of ephemeral WARP registration."
      failed=1
    fi
  fi
  if [[ -d "$state" ]]; then
    if ! timeout 15 sudo systemctl stop warp-svc > /dev/null 2>&1; then
      # An absent package/service is fine only if installation never finished.
      if [[ -f "$state/service-installed" ]]; then
        echo "::error::Could not confirm WARP service stopped."
        failed=1
      fi
    fi
    if [[ "$failed" == 0 ]]; then
      rm -rf "$state"
    fi
  fi
  return "$failed"
}

fail() {
  echo "::error::$1"
  exit 1
}

start() {
  umask 077
  mkdir -p "$state"
  # Every previous run lives on another VM. Never reuse a registration/key.
  [[ ! -f "$state/registration-attempted" ]] || fail "An existing registration marker is present."
  on_exit() {
    local rc=$?
    trap - EXIT INT TERM
    if (( rc != 0 )); then cleanup || true; fi
    exit "$rc"
  }
  trap on_exit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  # The ordinary route must never be through WARP.
  curl --proxy '' --noproxy '*' --fail --silent --max-time 10 "$trace" | grep -qx 'warp=off' ||
    fail "Could not confirm direct baseline."
  curl --fail --silent --max-time 20 https://pkg.cloudflareclient.com/pubkey.gpg |
    sudo gpg --yes --dearmor --output /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg
  echo "deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ noble main" |
    sudo tee /etc/apt/sources.list.d/cloudflare-client.list >/dev/null
  timeout 60 sudo apt-get -o Acquire::Retries=0 update -qq >/dev/null
  timeout 90 sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends cloudflare-warp >/dev/null
  touch "$state/service-installed"
  warp-cli --version
  timeout 15 sudo systemctl start warp-svc
  timeout 10 warp-cli mode --help >"$state/modes" 2>&1 ||
    fail "Could not inspect local proxy mode."
  grep -qi 'proxy' "$state/modes" || fail "Client does not support local proxy mode."
  # The owner explicitly approved the consumer application terms. No account or license key.
  touch "$state/registration-attempted"
  timeout 30 warp-cli --accept-tos registration new </dev/null >/dev/null 2>&1 ||
    fail "Consumer registration failed."
  timeout 15 warp-cli --accept-tos mode proxy </dev/null >/dev/null 2>&1 ||
    fail "Local proxy mode could not be configured."
  timeout 15 warp-cli --accept-tos connect </dev/null >/dev/null 2>&1 ||
    fail "Client could not connect."
  for attempt in $(seq 1 10); do
    if timeout 3 warp-cli --accept-tos status >"$state/status" 2>&1 &&
      grep -iqE '(^|[ :])connected([[:space:]]|$)' "$state/status"; then
      break
    fi
    sleep 2
  done
  # Both checks use Cloudflare's own endpoint. Only the first uses the local transport.
  curl --proxy "socks5h://127.0.0.1:$port" --noproxy '' --fail --silent --max-time 25 "$trace" |
    grep -qx 'warp=on' || fail "WARP local trace did not confirm connection."
  echo "WARP local transport: warp=on"
  curl --proxy '' --noproxy '*' --fail --silent --max-time 10 "$trace" | grep -qx 'warp=off' ||
    fail "Direct route changed unexpectedly."
  echo "Ordinary direct transport: warp=off"
  trap - EXIT INT TERM
}

case "${1:-}" in
  start) start ;;
  stop) cleanup ;;
  *) echo "Use start or stop."; exit 2 ;;
esac
