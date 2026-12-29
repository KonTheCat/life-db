#!/usr/bin/env bash
# Run admin/users.py against one environment:
#
#   LIFEDB_ENV=dev ./infra/admin.sh list
#
# Everything the script reads is set here, so a local .env cannot mix environments. The
# secrets are set to empty on purpose: that hides any .env value and makes the script read
# this environment's Key Vault. (With production's bot token from .env, `set-webhook` for
# dev would silently take over production's bot.)
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh
cd ..

export AZURE_KEY_VAULT_URL="https://$KEY_VAULT.vault.azure.net/"
export COSMOS_ENDPOINT="https://$COSMOS_ACCOUNT.documents.azure.com:443/"
export COSMOS_SUBSCRIPTION_ID="$SUBSCRIPTION_ID"
export COSMOS_RESOURCE_GROUP="$RESOURCE_GROUP"
export COSMOS_ACCOUNT_NAME="$COSMOS_ACCOUNT"
export CONTROL_DATABASE_NAME="$CONTROL_DATABASE"
export AZURE_STORAGE_ACCOUNT_URL="https://$STORAGE_ACCOUNT.blob.core.windows.net/"
export AZURE_OPENAI_ENDPOINT="https://$AZURE_OPENAI_ACCOUNT.openai.azure.com/"
export SERVICE_BUS_NAMESPACE="$SERVICE_BUS_NAMESPACE.servicebus.windows.net"
export SERVICE_BUS_QUEUE_NAME="$SERVICE_BUS_QUEUE"
export TELEGRAM_BOT_TOKEN="" TELEGRAM_WEBHOOK_SECRET="" WORKOS_API_KEY=""
MANAGED_IDENTITY_PRINCIPAL_ID=$(az identity show --name "$MANAGED_IDENTITY" --resource-group "$RESOURCE_GROUP" --query principalId -o tsv)
export MANAGED_IDENTITY_PRINCIPAL_ID

for python in .venv/Scripts/python.exe .venv/bin/python; do
  if [ -x "$python" ]; then
    exec "$python" admin/users.py "$@"
  fi
done
exec uv run python admin/users.py "$@"
