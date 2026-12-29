#!/usr/bin/env bash
# Blob storage for attachments (plan §6). Idempotent (check-then-create).
# The container is managed through ARM (container-rm), which needs no data-plane role.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh

echo "== Storage account: $STORAGE_ACCOUNT =="
if az storage account show --name "$STORAGE_ACCOUNT" --resource-group "$RESOURCE_GROUP" &>/dev/null; then
  echo "account exists, skipping create"
else
  az storage account create \
    --name "$STORAGE_ACCOUNT" \
    --resource-group "$RESOURCE_GROUP" \
    --location "$LOCATION" \
    --sku Standard_LRS \
    --kind StorageV2 \
    --min-tls-version TLS1_2 \
    --allow-shared-key-access false \
    --allow-blob-public-access false -o none
  az storage account blob-service-properties update \
    --account-name "$STORAGE_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
    --enable-delete-retention true --delete-retention-days 7 -o none
fi

echo "== Container: $STORAGE_CONTAINER (private, AAD auth) =="
if az storage container-rm show \
    --storage-account "$STORAGE_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
    --name "$STORAGE_CONTAINER" &>/dev/null; then
  echo "container exists, skipping create"
else
  az storage container-rm create \
    --storage-account "$STORAGE_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
    --name "$STORAGE_CONTAINER" --public-access off -o none
fi

echo "== Done. Blob endpoint: =="
az storage account show --name "$STORAGE_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
  --query "primaryEndpoints.blob" -o tsv
