#!/usr/bin/env bash
# Stand-in for the Azure CLI used by tests/test_repo.py to dry-run deploy/cloudshell-deploy.sh (no Azure calls).
echo "az $*" >> "$FAKE_AZ_DIR/calls.log"
case "$*" in
  "account show --query name -o tsv") echo "Test Sub";;
  "account show --query tenantId -o tsv") echo "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";;
  "account show") echo '{}';;
  deployment\ sub\ create*) p=$(echo "$*" | sed 's/.*--parameters @\([^ ]*\).*/\1/'); cp "$p" "$FAKE_AZ_DIR"/params-$(python3 -c "import json;print(json.load(open('$p'))['parameters']['authMode']['value'])").json
     echo '{"mcpUrl":{"value":"https://azmcp-mcp.x.eastus.azurecontainerapps.io/mcp"},"entraRedirectUri":{"value":"https://azmcp-mcp.x.eastus.azurecontainerapps.io/auth/callback"},"managedIdentityPrincipalId":{"value":"p-id"}}';;
  ad\ app\ create*) echo "11111111-2222-3333-4444-555555555555";;
  ad\ app\ show*) echo "obj-id";;
  ad\ app\ credential*) echo "fake-client-secret";;
  ad\ signed-in-user*) echo "me-oid";;
  group\ show*) echo "/subscriptions/x/resourceGroups/rgx";;
esac
