#!/usr/bin/env bash
# Purge user data exports 7 days after they are created. Idempotent.
#
# export_my_data tags every export blob lifedb-kind=export. Lifecycle prefix filters cannot
# wildcard the container name (each user has their own container), so the rule selects on
# that tag instead. Rules run about once a day, so an export goes 7-8 days after creation;
# the server also deletes expired exports itself whenever the export tools run.
#
# Needs the identity to be Storage Blob Data Owner (infra/08) so it can set the tag.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source ./00-vars.sh

RULE_NAME="purge-lifedb-exports"
RETENTION_DAYS=7

echo "== Lifecycle policy on $STORAGE_ACCOUNT =="
EXISTING=$(az storage account management-policy show \
  --account-name "$STORAGE_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
  --query "policy.rules[].name" -o tsv 2>/dev/null || true)

# `management-policy create` replaces the account's whole policy, so never do that over
# rules this script does not own.
if [ -n "$EXISTING" ] && [ "$EXISTING" != "$RULE_NAME" ]; then
  echo "The account already has lifecycle rules other than '$RULE_NAME':" >&2
  echo "$EXISTING" >&2
  echo "Add this rule to that policy by hand (tag lifedb-kind=export, delete after $RETENTION_DAYS days)." >&2
  exit 1
fi

POLICY=$(cat <<JSON
{
  "rules": [
    {
      "enabled": true,
      "name": "$RULE_NAME",
      "type": "Lifecycle",
      "definition": {
        "filters": {
          "blobTypes": ["blockBlob"],
          "blobIndexMatch": [{ "name": "lifedb-kind", "op": "==", "value": "export" }]
        },
        "actions": {
          "baseBlob": { "delete": { "daysAfterCreationGreaterThan": $RETENTION_DAYS } }
        }
      }
    }
  ]
}
JSON
)

az storage account management-policy create \
  --account-name "$STORAGE_ACCOUNT" --resource-group "$RESOURCE_GROUP" \
  --policy "$POLICY" >/dev/null
echo "rule '$RULE_NAME' set: tagged exports are deleted $RETENTION_DAYS days after creation"
