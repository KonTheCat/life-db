#!/usr/bin/env bash
# Control plane for multi-user (plan Phase 1): a Cosmos database holding one
# record per user, in the owner's existing account. Idempotent.
set -euo pipefail
# Git Bash rewrites arguments like /id into C:/Program Files/Git/id; stop it.
export MSYS_NO_PATHCONV=1
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh

echo "== Control-plane database: $CONTROL_DATABASE =="
if az cosmosdb sql database show --account-name "$COSMOS_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
    --name "$CONTROL_DATABASE" &>/dev/null; then
  echo "database exists, skipping create"
else
  az cosmosdb sql database create --account-name "$COSMOS_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
    --name "$CONTROL_DATABASE"
fi

echo "== Container: users (partition key /id) =="
if az cosmosdb sql container show --account-name "$COSMOS_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
    --database-name "$CONTROL_DATABASE" --name users &>/dev/null; then
  echo "container exists, skipping create"
else
  az cosmosdb sql container create --account-name "$COSMOS_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
    --database-name "$CONTROL_DATABASE" --name users --partition-key-path "/id"
fi

echo "== Done. Next: run 'uv run python admin/users.py seed-owner' to write the owner record. =="
