#!/usr/bin/env bash
# mcp-server Web App (build phase 9): same image as the old mcp-server
# Container App, but on App Service with Always On so there's no cold start
# -- Always On needs Basic tier+, which the shared B1 plan already covers at
# a flat cost cheaper than a warm Container App replica. The App Service plan
# (shared, in shared-global like ACR) is provisioned outside this script; the
# site is created here if missing, then the container, identity and env vars
# are configured on top. infra/16 gives it its public hostname.
#
# Superseded the mcp-server Container App from infra/10-container-app.sh --
# see infra/10-container-app.sh's header for why that one still exists
# (kept for reference / rollback, not run by deploy.sh anymore).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh

LOGIN_SERVER=$(az acr show --name "$ACR_NAME" --resource-group "$ACR_RESOURCE_GROUP" --query loginServer -o tsv)
: "${IMAGE_TAG:?set IMAGE_TAG to an existing image tag (infra/build-image.sh prints one)}"
IMAGE="$LOGIN_SERVER/$IMAGE_REPOSITORY:$IMAGE_TAG"
IDENTITY_ID=$(az identity show --name "$MANAGED_IDENTITY" --resource-group "$RESOURCE_GROUP" --query id -o tsv)
IDENTITY_CLIENT_ID=$(az identity show --name "$MANAGED_IDENTITY" --resource-group "$RESOURCE_GROUP" --query clientId -o tsv)
KEY_VAULT_URL=$(az keyvault show --name "$KEY_VAULT" --resource-group "$RESOURCE_GROUP" --query properties.vaultUri -o tsv)
COSMOS_ENDPOINT=$(az cosmosdb show --name "$COSMOS_ACCOUNT" --resource-group "$RESOURCE_GROUP" --query documentEndpoint -o tsv)
STORAGE_URL=$(az storage account show --name "$STORAGE_ACCOUNT" --resource-group "$RESOURCE_GROUP" --query primaryEndpoints.blob -o tsv)
OPENAI_ENDPOINT=$(az cognitiveservices account show --name "$AZURE_OPENAI_ACCOUNT" --resource-group "$RESOURCE_GROUP" --query properties.endpoint -o tsv)

if [ -z "$TELEGRAM_BOT_USERNAME" ]; then
  echo "note: TELEGRAM_BOT_USERNAME is empty in 00-vars.sh, so link_telegram will not work yet" >&2
fi

if ! az webapp show --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" &>/dev/null; then
  echo "== Web App: $WEB_APP -- creating =="
  PLAN_ID=$(az appservice plan show --name "$APP_SERVICE_PLAN" --resource-group "$APP_SERVICE_PLAN_RESOURCE_GROUP" --query id -o tsv)
  az webapp create \
    --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" \
    --plan "$PLAN_ID" --https-only true \
    --assign-identity "$IDENTITY_ID" --acr-use-identity --acr-identity "$IDENTITY_ID" \
    --container-image-name "$IMAGE" -o none
fi

echo "== Web App: $WEB_APP -- assigning identity + ACR pull creds =="
az webapp identity assign \
  --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" \
  --identities "$IDENTITY_ID" -o none
az webapp config set \
  --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" \
  --acr-identity "$IDENTITY_ID" \
  --generic-configurations '{"acrUseManagedIdentityCreds": true}' \
  --always-on true \
  --min-tls-version 1.2 --ftps-state FtpsOnly \
  -o none

echo "== Web App: $WEB_APP -- setting image =="
az webapp config container set \
  --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" \
  --container-image-name "$IMAGE" \
  --container-registry-url "https://$LOGIN_SERVER" \
  -o none

echo "== Web App: $WEB_APP -- setting env vars =="
az webapp config appsettings set \
  --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" \
  --settings \
  "LIFEDB_ENV=$LIFEDB_ENV" \
  "WEBSITES_PORT=8000" \
  "MCP_PORT=8000" \
  "AZURE_CLIENT_ID=$IDENTITY_CLIENT_ID" \
  "AZURE_KEY_VAULT_URL=$KEY_VAULT_URL" \
  "COSMOS_ENDPOINT=$COSMOS_ENDPOINT" \
  "COSMOS_SUBSCRIPTION_ID=$SUBSCRIPTION_ID" \
  "COSMOS_RESOURCE_GROUP=$RESOURCE_GROUP" \
  "COSMOS_ACCOUNT_NAME=$COSMOS_ACCOUNT" \
  "AZURE_STORAGE_ACCOUNT_URL=$STORAGE_URL" \
  "AZURE_OPENAI_ENDPOINT=$OPENAI_ENDPOINT" \
  "AZURE_OPENAI_EMBEDDING_DEPLOYMENT=$AZURE_OPENAI_EMBEDDING_DEPLOYMENT" \
  "SERVICE_BUS_NAMESPACE=$SERVICE_BUS_NAMESPACE.servicebus.windows.net" \
  "SERVICE_BUS_QUEUE_NAME=$SERVICE_BUS_QUEUE" \
  "CONTROL_DATABASE_NAME=$CONTROL_DATABASE" \
  "AUTHKIT_DOMAIN=$AUTHKIT_DOMAIN" \
  "MCP_BASE_URL=$MCP_BASE_URL" \
  "TELEGRAM_BOT_USERNAME=$TELEGRAM_BOT_USERNAME" \
  -o none

echo "== Hostname: =="
az webapp show --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" --query defaultHostName -o tsv
