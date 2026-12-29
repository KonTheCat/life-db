#!/usr/bin/env bash
# Build the image for the current commit, unless the registry already has it, and print
# its tag (the only thing on stdout). Tags are commit ids; `latest` is never written, so
# no deployment changes image just because it restarted.
#
# Uncommitted changes to anything that goes into the image are allowed for dev only, under
# a throwaway tag that production refuses.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh
cd ..

TAG="$(git rev-parse --short=12 HEAD)"
if [ -n "$(git status --porcelain -- server dispatcher pyproject.toml uv.lock Dockerfile .dockerignore)" ]; then
  if [ "$LIFEDB_ENV" != "dev" ]; then
    echo "uncommitted changes in the image sources; commit them first" >&2
    exit 1
  fi
  TAG="$TAG-dirty-$(date -u +%Y%m%d%H%M%S)"
fi

if az acr repository show --name "$ACR_NAME" --image "$IMAGE_REPOSITORY:$TAG" &>/dev/null; then
  echo "image $TAG already built" >&2
else
  echo "== Building + pushing $IMAGE_REPOSITORY:$TAG ==" >&2
  az acr build --registry "$ACR_NAME" --resource-group "$ACR_RESOURCE_GROUP" \
    --image "$IMAGE_REPOSITORY:$TAG" --no-logs -o none . >&2
  # --no-logs still waits for the build. (Streaming the logs crashes az on Windows when the
  # output is redirected; read them with `az acr task logs --registry <acr>`.)
  if ! az acr repository show --name "$ACR_NAME" --image "$IMAGE_REPOSITORY:$TAG" &>/dev/null; then
    echo "the build did not produce $IMAGE_REPOSITORY:$TAG; see az acr task logs --registry $ACR_NAME" >&2
    exit 1
  fi
fi
echo "$TAG"
