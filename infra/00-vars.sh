#!/usr/bin/env bash
# Shared variables, sourced by every infra script.
#
# LIFEDB_ENV chooses the deployment and has no default, so nothing ever lands on
# production by omission:
#
#   LIFEDB_ENV=dev  ./infra/deploy.sh
#   LIFEDB_ENV=prod ./infra/deploy.sh
#
# dev and prod share only the App Service plan, the container registry and the DNS zone.
# Data, secrets, identity, queue, bot and sign-in are separate, and the dev identity has
# no role on anything in the production resource group.
set -euo pipefail

# Git Bash rewrites arguments like /id or /subscriptions/... into Windows paths; stop it.
export MSYS_NO_PATHCONV=1

export SUBSCRIPTION_ID="a7edb0c9-d49d-4c7c-a3d7-776c14e253d2"
export LOCATION="eastus2"

# --- Shared by both environments ---------------------------------------------

# ACR and the App Service plan bill a fixed rate regardless of usage, so they are shared
# across projects and live in shared-global. ACR names are globally unique across Azure.
export ACR_RESOURCE_GROUP="shared-global"
export ACR_NAME="sharedacra7edb0c9"
export IMAGE_REPOSITORY="lifedb/mcp-server"
export APP_SERVICE_PLAN_RESOURCE_GROUP="shared-global"
export APP_SERVICE_PLAN="shared-linux-asp-west-us-3"
export DNS_RESOURCE_GROUP="publicdns"
export DNS_ZONE="konthecat.com"

# --- Same name in both environments (inside separate accounts) ---------------

export AZURE_OPENAI_EMBEDDING_DEPLOYMENT="text-embedding-3-small"
export COSMOS_DATABASE="personaldb"        # the owner's own database
export CONTROL_DATABASE="lifedb-control"   # one record per user
export SERVICE_BUS_QUEUE="notifications"
export STORAGE_CONTAINER="attachments"     # the owner's own blob container

# --- Per environment ----------------------------------------------------------

case "${LIFEDB_ENV:-}" in
  prod)
    export RESOURCE_GROUP="lifedb"
    export AZURE_OPENAI_ACCOUNT="lifedb-openai"
    export COSMOS_ACCOUNT="lifedb"
    export LOG_ANALYTICS_WORKSPACE="lifedb-logs"
    export CONTAINERAPPS_ENV="lifedb-env"
    export CONTAINER_APP_JOB="notification-dispatcher"
    export WEB_APP="lifedb"
    export SERVICE_BUS_NAMESPACE="lifedb-bus"
    export STORAGE_ACCOUNT="lifedbstor"
    export KEY_VAULT="lifedb-kv"
    export MANAGED_IDENTITY="lifedb-identity"
    export DNS_LABEL="lifedb"
    export AUTHKIT_DOMAIN="https://virtuous-map-63.authkit.app"                # WorkOS Production
    export TELEGRAM_BOT_USERNAME="lifedbnotifications_bot"
    ;;
  dev)
    export RESOURCE_GROUP="lifedb-dev"
    export AZURE_OPENAI_ACCOUNT="lifedb-dev-openai"
    export COSMOS_ACCOUNT="lifedb-dev"
    export LOG_ANALYTICS_WORKSPACE="lifedb-dev-logs"
    export CONTAINERAPPS_ENV="lifedb-dev-env"
    export CONTAINER_APP_JOB="notification-dispatcher-dev"
    export WEB_APP="lifedb-dev"
    export SERVICE_BUS_NAMESPACE="lifedb-dev-bus"
    export STORAGE_ACCOUNT="lifedbdevstor"
    export KEY_VAULT="lifedb-dev-kv"
    export MANAGED_IDENTITY="lifedb-dev-identity"
    export DNS_LABEL="lifedb-dev"
    export AUTHKIT_DOMAIN="https://transcendent-vase-89-staging.authkit.app"   # WorkOS Dev (was named Staging, hence the domain)
    # The dev bot's @username, without the @. A bot has one webhook, so never prod's bot.
    export TELEGRAM_BOT_USERNAME="lifedbdev_notifications_bot"
    ;;
  *)
    echo "set LIFEDB_ENV to 'dev' or 'prod', e.g. LIFEDB_ENV=dev $0" >&2
    exit 1
    ;;
esac
export LIFEDB_ENV

export WEB_APP_RESOURCE_GROUP="$RESOURCE_GROUP"
export PUBLIC_HOST="$DNS_LABEL.$DNS_ZONE"
export MCP_BASE_URL="https://$PUBLIC_HOST"

# Stderr, so scripts whose stdout is captured (build-image.sh) stay clean.
echo "== Target: $LIFEDB_ENV (resource group $RESOURCE_GROUP) ==" >&2
