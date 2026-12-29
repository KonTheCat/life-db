#!/usr/bin/env bash
# Roll an image out to the web app and the notification-dispatcher job. This is the one
# script to run on every code change.
#
#   LIFEDB_ENV=dev  ./infra/deploy.sh         build the current commit and deploy it to dev
#   LIFEDB_ENV=prod ./infra/deploy.sh         promote the current commit's image, already built for dev
#   LIFEDB_ENV=prod ./infra/deploy.sh <tag>   deploy a specific existing tag (also: roll back)
#
# Production never builds: it only gets an image that was built for dev first.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh

TAG="${1:-}"
if [ -z "$TAG" ]; then
  if [ "$LIFEDB_ENV" = "dev" ]; then
    TAG="$(./build-image.sh)"
  else
    TAG="$(git rev-parse --short=12 HEAD)"
  fi
fi
if [ "$LIFEDB_ENV" = "prod" ]; then
  case "$TAG" in
    latest | *-dirty-*) echo "refusing to deploy '$TAG' to production: deploy a committed build" >&2; exit 1 ;;
  esac
fi
if ! az acr repository show --name "$ACR_NAME" --image "$IMAGE_REPOSITORY:$TAG" &>/dev/null; then
  echo "no image $IMAGE_REPOSITORY:$TAG in $ACR_NAME; deploy it to dev first (LIFEDB_ENV=dev ./infra/deploy.sh)" >&2
  exit 1
fi

LOGIN_SERVER=$(az acr show --name "$ACR_NAME" --resource-group "$ACR_RESOURCE_GROUP" --query loginServer -o tsv)
IMAGE="$LOGIN_SERVER/$IMAGE_REPOSITORY:$TAG"

echo "== Web app $WEB_APP -> $TAG =="
az webapp config container set \
  --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" \
  --container-image-name "$IMAGE" \
  --container-registry-url "https://$LOGIN_SERVER" -o none
az webapp restart --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP"

echo "== Job $CONTAINER_APP_JOB -> $TAG =="
az containerapp job update --name "$CONTAINER_APP_JOB" --resource-group "$RESOURCE_GROUP" --image "$IMAGE" -o none

echo "== Done: $LIFEDB_ENV runs $TAG at $MCP_BASE_URL =="
