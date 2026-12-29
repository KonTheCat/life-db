#!/usr/bin/env bash
# Data-plane roles for the signed-in operator (you, under `az login`), needed to set
# secrets and to run admin/users.py. Being Owner of the subscription does not include
# these. Idempotent. New grants can take a few minutes to work.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh

SELF_ID=$(az ad signed-in-user show --query id -o tsv)
RG_ID="/subscriptions/$SUBSCRIPTION_ID/resourceGroups/$RESOURCE_GROUP/providers"

grant() {
  local role="$1" scope="$2"
  if az role assignment list --assignee "$SELF_ID" --scope "$scope" --query "[?roleDefinitionName=='$role']" -o tsv | grep -q .; then
    echo "  already has '$role'"
  else
    az role assignment create --assignee-object-id "$SELF_ID" --assignee-principal-type User \
      --role "$role" --scope "$scope" -o none
    echo "  granted '$role'"
  fi
}

grant "Key Vault Secrets Officer" "$RG_ID/Microsoft.KeyVault/vaults/$KEY_VAULT"
grant "Storage Blob Data Owner" "$RG_ID/Microsoft.Storage/storageAccounts/$STORAGE_ACCOUNT"
grant "Azure Service Bus Data Owner" "$RG_ID/Microsoft.ServiceBus/namespaces/$SERVICE_BUS_NAMESPACE"

if az cosmosdb sql role assignment list --account-name "$COSMOS_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
    --query "[?principalId=='$SELF_ID']" -o tsv | grep -q .; then
  echo "  already has Cosmos data access"
else
  az cosmosdb sql role assignment create --account-name "$COSMOS_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
    --role-definition-id "00000000-0000-0000-0000-000000000002" --principal-id "$SELF_ID" --scope "/" -o none
  echo "  granted Cosmos data access"
fi
