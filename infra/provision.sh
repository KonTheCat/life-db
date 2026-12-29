#!/usr/bin/env bash
# Create or complete a whole environment, in dependency order. Every step is idempotent,
# so after a failure fix the cause and run it again.
#
#   LIFEDB_ENV=dev ./infra/provision.sh
#
# Not covered, see docs/multi-user-runbook.md: Key Vault secrets, WorkOS, the owner record
# and the Telegram webhook.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh

if [ "$LIFEDB_ENV" = "prod" ]; then
  echo "production already exists; run the individual scripts there instead" >&2
  exit 1
fi

az group create --name "$RESOURCE_GROUP" --location "$LOCATION" -o none

LOGS="$(mktemp -d)"

# Run scripts one after another, logging to a file named after the first.
chain() {
  local log="$LOGS/$1.log" step
  for step in "$@"; do
    echo "######## $step"
    "./$step.sh" || return 1
  done >"$log" 2>&1
}

# Start each argument (a space-separated chain) in parallel, wait for all, show the logs.
parallel() {
  local pids=() names=() failed=0 i spec
  for spec in "$@"; do
    # shellcheck disable=SC2086 # splitting the chain is the point
    chain $spec &
    pids+=($!)
    names+=("${spec%% *}")
  done
  for i in "${!pids[@]}"; do
    if wait "${pids[$i]}"; then echo "ok      ${names[$i]}"; else echo "FAILED  ${names[$i]}"; failed=1; fi
  done
  cat "$LOGS"/*.log
  rm -f "$LOGS"/*.log
  return "$failed"
}

parallel "01-log-analytics 03-container-apps-env" "04-azure-openai" "05-cosmos-account 14-control-plane" \
  "06-storage-account 15-export-lifecycle" "07-key-vault" "12-service-bus"

# Roles are scoped to the resources above.
parallel "08-managed-identity" "09-operator-access"

# Set IMAGE_TAG to reuse an existing image.
IMAGE_TAG="${IMAGE_TAG:-$(./build-image.sh)}"
export IMAGE_TAG
parallel "13-web-app 16-custom-domain" "11-container-app-job"
