#!/usr/bin/env bash
# Deploy the Azure MCP server to Azure Container Apps from Azure Cloud Shell (Bash) - nothing to install locally.
#
#   git clone https://github.com/chikkujimmy/mcp-server-azure-container-apps.git
#   cd mcp-server-azure-container-apps
#   bash deploy/cloudshell-deploy.sh --auth entra
#
# Options (all optional):
#   --auth entra|apikey        entra (default) = Microsoft Entra ID sign-in; apikey = bearer token
#   --location <region>        default: eastus
#   --resource-group <name>    default: rg-azure-mcp
#   --prefix <name>            default: azmcp (3-12 letters/digits)
#   --subscription <id|name>   subscription to deploy into (default: the current az account)
#   --reader-scope <scope>     subscription (default) | none | comma-separated resource group names
#   --subscriptions <ids>      AZURE_SUBSCRIPTION_IDS for the server (default: all the identity can see)
#   --allowed-users <list>     ALLOWED_USERS for entra mode (default: your own Entra object ID)
#   --allow-writes             register the write tools (still need confirm=true and an RBAC role)
#   --workspace-id <guid>      Log Analytics workspace ID for the log_analytics_query tool
#   --sql-targets <list|json> SQL_TARGETS for the optional SQL tools, e.g. "sales=myserver.database.windows.net/SalesDb"
#                              (docs/sql.md). For SQL-auth targets export SQL_PASSWORD before running; it is stored as a secret.
#   --min-replicas 0|1         default 0 (scale to zero)
#   --image <ref>              default: ghcr.io/chikkujimmy/mcp-server-azure-container-apps:latest
#
# Secrets (API key, Entra client secret, signing key) are written to ~/.azure-mcp/<prefix>.secrets (chmod 600),
# never printed. Re-running the script reuses them, so it is safe to run again to change settings.
set -euo pipefail

AUTH=entra; LOCATION=eastus; RG=rg-azure-mcp; PREFIX=azmcp; SUB=""; READER_SCOPE=subscription
SUB_IDS=""; SQL_TARGETS=""; ALLOWED_USERS=""; ALLOW_WRITES=false; WORKSPACE_ID=""; MIN_REPLICAS=0
IMAGE=ghcr.io/chikkujimmy/mcp-server-azure-container-apps:latest

while [[ $# -gt 0 ]]; do
  case "$1" in
    --auth) AUTH="$2"; shift 2;;
    --location) LOCATION="$2"; shift 2;;
    --resource-group) RG="$2"; shift 2;;
    --prefix) PREFIX="$2"; shift 2;;
    --subscription) SUB="$2"; shift 2;;
    --reader-scope) READER_SCOPE="$2"; shift 2;;
    --subscriptions) SUB_IDS="$2"; shift 2;;
    --allowed-users) ALLOWED_USERS="$2"; shift 2;;
    --allow-writes) ALLOW_WRITES=true; shift;;
    --workspace-id) WORKSPACE_ID="$2"; shift 2;;
    --sql-targets) SQL_TARGETS="$2"; shift 2;;
    --min-replicas) MIN_REPLICAS="$2"; shift 2;;
    --image) IMAGE="$2"; shift 2;;
    -h|--help) sed -n '2,25p' "$0"; exit 0;;
    *) echo "Unknown option: $1 (see --help)" >&2; exit 1;;
  esac
done

[[ "$AUTH" == entra || "$AUTH" == apikey ]] || { echo "--auth must be entra or apikey" >&2; exit 1; }
[[ "$PREFIX" =~ ^[a-zA-Z][a-zA-Z0-9]{2,11}$ ]] || { echo "--prefix must be 3-12 letters/digits" >&2; exit 1; }
[[ "$MIN_REPLICAS" == 0 || "$MIN_REPLICAS" == 1 ]] || { echo "--min-replicas must be 0 or 1" >&2; exit 1; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE="$HERE/infra/main.bicep"
[[ -f "$TEMPLATE" ]] || TEMPLATE="$HERE/infra/azuredeploy.json"

step() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

command -v az >/dev/null || { echo "Azure CLI not found. Run this in Azure Cloud Shell (Bash)." >&2; exit 1; }
az account show >/dev/null 2>&1 || az login --use-device-code >/dev/null
[[ -n "$SUB" ]] && az account set --subscription "$SUB"
SUB_NAME=$(az account show --query name -o tsv)
step "Deploying into subscription '$SUB_NAME', region $LOCATION, resource group $RG"

# ---- secrets file (reused on re-runs) ----
SECRETS_DIR="$HOME/.azure-mcp"; SECRETS="$SECRETS_DIR/$PREFIX.secrets"
mkdir -p "$SECRETS_DIR"; chmod 700 "$SECRETS_DIR"; touch "$SECRETS"; chmod 600 "$SECRETS"
SQL_PASSWORD_IN="${SQL_PASSWORD:-}"
# shellcheck disable=SC1090
source "$SECRETS"
[[ -z "$SQL_PASSWORD_IN" ]] || SQL_PASSWORD="$SQL_PASSWORD_IN"
save() { grep -v "^$1=" "$SECRETS" > "$SECRETS.tmp" || true; printf '%s=%q\n' "$1" "$2" >> "$SECRETS.tmp"; mv "$SECRETS.tmp" "$SECRETS"; chmod 600 "$SECRETS"; }
[[ -z "$SQL_PASSWORD_IN" ]] || save SQL_PASSWORD "$SQL_PASSWORD"
[[ -n "${MCP_API_KEY:-}" ]] || { MCP_API_KEY=$(openssl rand -hex 32); save MCP_API_KEY "$MCP_API_KEY"; }
[[ -n "${JWT_SIGNING_KEY:-}" ]] || { JWT_SIGNING_KEY=$(openssl rand -hex 32); save JWT_SIGNING_KEY "$JWT_SIGNING_KEY"; }

ASSIGN_SUB_READER=false; [[ "$READER_SCOPE" == subscription ]] && ASSIGN_SUB_READER=true

deploy() {  # $1 = auth mode ; parameters go through a private temp file so secrets never hit the command line
  local mode="$1" params; params=$(mktemp); chmod 600 "$params"
  DEPLOY_MODE="$mode" python3 - "$params" <<'PY'
import json, os, sys
e = os.environ
p = {
  "resourceGroupName": e["RG"], "location": e["LOCATION"], "namePrefix": e["PREFIX"], "image": e["IMAGE"],
  "authMode": e["DEPLOY_MODE"], "subscriptionIds": e["SUB_IDS"], "allowWriteActions": e["ALLOW_WRITES"] == "true",
  "logAnalyticsWorkspaceId": e["WORKSPACE_ID"], "minReplicas": int(e["MIN_REPLICAS"]),
  "assignReaderOnSubscription": e["ASSIGN_SUB_READER"] == "true",
  "apiKey": e["MCP_API_KEY"], "jwtSigningKey": e["JWT_SIGNING_KEY"],
  "entraClientId": e.get("ENTRA_CLIENT_ID", ""), "entraClientSecret": e.get("ENTRA_CLIENT_SECRET", ""),
  "allowedUsers": e.get("ALLOWED_USERS_VALUE", ""),
  "sqlTargets": e.get("SQL_TARGETS", ""), "sqlPassword": e.get("SQL_PASSWORD", ""),
}
if e.get("ENTRA_TENANT_ID"):
    p["entraTenantId"] = e["ENTRA_TENANT_ID"]
json.dump({"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
           "contentVersion": "1.0.0.0", "parameters": {k: {"value": v} for k, v in p.items()}}, open(sys.argv[1], "w"))
PY
  az deployment sub create --name "azure-mcp-$PREFIX" --location "$LOCATION" \
    --template-file "$TEMPLATE" --parameters "@$params" --only-show-errors \
    --query properties.outputs -o json > "$SECRETS_DIR/$PREFIX.outputs.json"
  rm -f "$params"
}
export SQL_TARGETS SQL_PASSWORD MCP_API_KEY JWT_SIGNING_KEY RG LOCATION PREFIX IMAGE SUB_IDS ALLOW_WRITES WORKSPACE_ID MIN_REPLICAS ASSIGN_SUB_READER
output() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]]["value"])' "$SECRETS_DIR/$PREFIX.outputs.json" "$1"; }

# ---- 1. infrastructure (API-key mode first: the public URL is needed for the Entra redirect URI) ----
if [[ "$AUTH" == entra && -n "${ENTRA_CLIENT_ID:-}" ]]; then
  step "Entra app already created on a previous run - deploying directly in entra mode"
else
  step "1/3 Deploying identity, logs, Container Apps environment and the app (a few minutes)"
  deploy apikey
fi

# ---- 2. Entra app registration ----
if [[ "$AUTH" == entra ]]; then
  if [[ -z "${ENTRA_CLIENT_ID:-}" ]]; then
    REDIRECT=$(output entraRedirectUri)
    step "2/3 Creating the Entra app registration '$PREFIX-mcp' (redirect $REDIRECT)"
    ENTRA_CLIENT_ID=$(az ad app create --display-name "$PREFIX-mcp" --sign-in-audience AzureADMyOrg \
      --web-redirect-uris "$REDIRECT" --query appId -o tsv)
    OBJ_ID=$(az ad app show --id "$ENTRA_CLIENT_ID" --query id -o tsv)
    az ad app update --id "$ENTRA_CLIENT_ID" --identifier-uris "api://$ENTRA_CLIENT_ID"
    SCOPE_ID=$(python3 -c 'import uuid; print(uuid.uuid4())')
    az rest --method PATCH --uri "https://graph.microsoft.com/v1.0/applications/$OBJ_ID" \
      --headers Content-Type=application/json --body "{\"api\": {\"requestedAccessTokenVersion\": 2,
        \"oauth2PermissionScopes\": [{\"id\": \"$SCOPE_ID\", \"value\": \"mcp.access\", \"type\": \"User\", \"isEnabled\": true,
        \"adminConsentDisplayName\": \"Use the Azure MCP server\", \"adminConsentDescription\": \"Lets the signed-in user call the Azure MCP server.\",
        \"userConsentDisplayName\": \"Use the Azure MCP server\", \"userConsentDescription\": \"Lets you call the Azure MCP server.\"}]}}" >/dev/null
    az ad sp create --id "$ENTRA_CLIENT_ID" --only-show-errors >/dev/null || true
    ENTRA_CLIENT_SECRET=$(az ad app credential reset --id "$ENTRA_CLIENT_ID" --display-name mcp-server --years 1 \
      --only-show-errors --query password -o tsv)
    ENTRA_TENANT_ID=$(az account show --query tenantId -o tsv)
    save ENTRA_CLIENT_ID "$ENTRA_CLIENT_ID"; save ENTRA_CLIENT_SECRET "$ENTRA_CLIENT_SECRET"; save ENTRA_TENANT_ID "$ENTRA_TENANT_ID"
  fi
  if [[ -z "$ALLOWED_USERS" ]]; then
    ALLOWED_USERS=$(az ad signed-in-user show --query id -o tsv 2>/dev/null || true)
    [[ -n "$ALLOWED_USERS" ]] && echo "ALLOWED_USERS = your own Entra object ID (use --allowed-users to add people)"
  fi
  export ENTRA_CLIENT_ID ENTRA_CLIENT_SECRET ENTRA_TENANT_ID ALLOWED_USERS_VALUE="$ALLOWED_USERS"
  step "3/3 Switching the server to Entra ID sign-in"
  deploy entra
fi

# ---- reader on resource groups (instead of the whole subscription) ----
if [[ "$READER_SCOPE" != subscription && "$READER_SCOPE" != none ]]; then
  PRINCIPAL=$(output managedIdentityPrincipalId)
  IFS=',' read -ra RGS <<< "$READER_SCOPE"
  for r in "${RGS[@]}"; do
    step "Reader on resource group $r"
    az role assignment create --assignee-object-id "$PRINCIPAL" --assignee-principal-type ServicePrincipal \
      --role Reader --scope "$(az group show -n "$r" --query id -o tsv)" --only-show-errors >/dev/null
  done
fi

MCP_URL=$(output mcpUrl)
step "Done"
cat <<TXT
MCP server URL : $MCP_URL
Auth mode      : $AUTH
Write tools    : $ALLOW_WRITES
SQL targets    : ${SQL_TARGETS:-none}
Secrets file   : $SECRETS (chmod 600 - keep it, re-runs reuse it)

Connect Claude : Settings > Connectors > Add custom connector > paste the URL above.
TXT
if [[ "$AUTH" == apikey ]]; then
  echo "API key        : stored as MCP_API_KEY in the secrets file (view it with: grep MCP_API_KEY $SECRETS)"
  echo "                 Clients must send:  Authorization: Bearer <key>"
fi
echo
echo "Role assignments can take a few minutes to apply. Remove everything with: az group delete -n $RG"
