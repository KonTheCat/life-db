#!/usr/bin/env bash
# Public hostname for the web app: DNS records, hostname binding, free managed
# certificate. Idempotent.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh

ssl_state() {
  az webapp show --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" \
    --query "hostNameSslStates[?name=='$PUBLIC_HOST'].sslState | [0]" -o tsv
}

if [ "$(ssl_state)" = "SniEnabled" ]; then
  echo "$PUBLIC_HOST is already bound with TLS, nothing to do"
  exit 0
fi

DEFAULT_HOST=$(az webapp show --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" --query defaultHostName -o tsv)
VERIFICATION_ID=$(az webapp show --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" --query customDomainVerificationId -o tsv)

echo "== DNS: $PUBLIC_HOST -> $DEFAULT_HOST =="
az network dns record-set cname set-record --resource-group "$DNS_RESOURCE_GROUP" --zone-name "$DNS_ZONE" \
  --record-set-name "$DNS_LABEL" --cname "$DEFAULT_HOST" -o none
if ! az network dns record-set txt show --resource-group "$DNS_RESOURCE_GROUP" --zone-name "$DNS_ZONE" \
    --name "asuid.$DNS_LABEL" -o json 2>/dev/null | grep -q "$VERIFICATION_ID"; then
  az network dns record-set txt add-record --resource-group "$DNS_RESOURCE_GROUP" --zone-name "$DNS_ZONE" \
    --record-set-name "asuid.$DNS_LABEL" --value "$VERIFICATION_ID" -o none
fi

echo "== Hostname binding =="
for attempt in 1 2 3 4 5 6; do
  if az webapp config hostname add --webapp-name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" \
      --hostname "$PUBLIC_HOST" -o none; then
    break
  fi
  if [ "$attempt" = 6 ]; then
    echo "could not bind $PUBLIC_HOST; DNS may still be spreading, run this script again in a few minutes" >&2
    exit 1
  fi
  sleep 15
done

echo "== Managed certificate =="
thumbprint() {
  # Not `ssl list`: it omits a certificate whose App Service plan is in another resource group.
  az webapp config ssl show --resource-group "$WEB_APP_RESOURCE_GROUP" \
    --certificate-name "$PUBLIC_HOST" --query thumbprint -o tsv 2>/dev/null || true
}
THUMBPRINT="$(thumbprint)"
if [ -z "$THUMBPRINT" ]; then
  az webapp config ssl create --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" --hostname "$PUBLIC_HOST" -o none
  for _ in $(seq 1 20); do
    THUMBPRINT="$(thumbprint)"
    [ -n "$THUMBPRINT" ] && break
    sleep 15
  done
fi
if [ -z "$THUMBPRINT" ]; then
  echo "the certificate is not issued yet; run this script again in a few minutes" >&2
  exit 1
fi
az webapp config ssl bind --name "$WEB_APP" --resource-group "$WEB_APP_RESOURCE_GROUP" \
  --certificate-thumbprint "$THUMBPRINT" --ssl-type SNI --hostname "$PUBLIC_HOST" -o none
echo "== Done: https://$PUBLIC_HOST =="
