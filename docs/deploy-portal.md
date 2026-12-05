# Deploy with the Azure portal (click by click)

No tools to install: everything happens in the browser. Takes about 15 minutes.
Prefer fewer clicks? Use the **Deploy to Azure** button or the Cloud Shell script in the [README](../README.md#quick-deploy).

You will create:

| Piece | Why |
|---|---|
| Resource group | one place for everything; delete it to remove everything |
| User-assigned managed identity | the server's own Azure identity - no passwords or keys for Azure |
| Role assignment(s) for that identity | what the server may see / do (start with **Reader**) |
| Container Apps environment + Log Analytics workspace | the serverless host and its logs |
| Container App running `ghcr.io/chikkujimmy/mcp-server-azure-container-apps` | the MCP server (public image, no registry login) |

> Portal labels move around now and then. If a screen differs, look for the nearest equivalent.

## 1. Resource group and managed identity

1. **Resource groups → Create** → name `rg-azure-mcp`, pick a region → **Review + create → Create**.
2. Search **Managed Identities → Create** → Resource group `rg-azure-mcp`, same region, name `azmcp-mcp-identity` → **Review + create → Create**.
3. Open the identity → **Overview** → note the **Client ID** (you need it in step 4).

## 2. Give the identity access (RBAC)

The identity can do **only** what you grant it here - this is the real security boundary.

1. Open the **subscription** (or a single **resource group**, for a narrower scope) → **Access control (IAM) → Add → Add role assignment**.
2. Role: **Reader** → **Next**.
3. Assign access to: **Managed identity** → **+ Select members** → Managed identity: *User-assigned managed identity* → pick `azmcp-mcp-identity` → **Select**.
4. **Review + assign**. Repeat for every subscription / resource group the server should see.

Reader covers resources, Resource Graph, metrics, activity log, resource health, Advisor and cost data.
Only if you later turn on write actions, add a narrower write role - see [RBAC](rbac.md).
(You need **Owner** or **User Access Administrator** on that scope to assign roles.)

## 3. Create the Container App

**Container Apps → Create → Container App.**

### Basics
| Field | Value |
|---|---|
| Subscription / Resource group | yours / `rg-azure-mcp` |
| Container app name | `azmcp-mcp` |
| Optimize for Azure Functions | unchecked |
| Deployment source | **Container image** |
| Region | same region |
| Container Apps environment | **Create new** → name `azmcp-env`; environment type **Workload profiles** with only the built-in **Consumption** profile; **Monitoring**: Azure Log Analytics → *Create new*; **Networking**: public (no virtual network) → **Create** |

### Container
Keep **Use quickstart image** checked for now. The server refuses to start without its API key, and secrets can only be added once the app exists, so the image is swapped in step 5.

### Ingress
| Field | Value |
|---|---|
| Ingress | **Enabled** |
| Ingress traffic | **Accepting traffic from anywhere** |
| Ingress type / Transport | **HTTP** / **Auto** |
| Insecure connections | unchecked |
| Target port | **80** for now (the hello-world image) |

**Review + create → Create** → wait 2-5 minutes → **Go to resource**.

## 4. App settings

1. **Security → Identity → User assigned → Add** → pick `azmcp-mcp-identity` → **Add**.
2. Create an API key of at least 32 characters - e.g. in Cloud Shell: `openssl rand -hex 32` (or a password manager). Keep it private.
3. **Security → Secrets → Add** → Key `mcp-api-key`, Type *Container Apps Secret*, Value = the key → **Add**.
4. **Networking → Ingress** → Target port **8000** → **Save**.

## 5. Run the MCP server image (new revision)

**Application → Revisions and replicas → Create new revision** (on some screens: **Edit and deploy**) → select the container → **Edit**:

| Field | Value |
|---|---|
| Name | `mcp` |
| Image source | **Docker Hub or other registries** |
| Image type | **Public** |
| Registry login server | `ghcr.io` |
| Image and tag | `chikkujimmy/mcp-server-azure-container-apps:latest` (or a version tag such as `:1.0.0`) |
| CPU / Memory | **0.25** cores / **0.5 Gi** |

Environment variables:

| Name | Source | Value |
|---|---|---|
| `AUTH_MODE` | Manual entry | `apikey` (switch to `entra` in step 7) |
| `MCP_API_KEY` | **Reference a secret** | `mcp-api-key` |
| `AZURE_CLIENT_ID` | Manual entry | the identity's Client ID from step 1 |
| `AZURE_SUBSCRIPTION_IDS` | Manual entry | optional: comma-separated subscription IDs to limit the server to |
| `ALLOW_WRITE_ACTIONS` | Manual entry | `false` (see [write actions](../README.md#write-actions)) |
| `SQL_TARGETS` | Manual entry | **optional** - enables the [Microsoft SQL tools](sql.md), e.g. `sales=myserver.database.windows.net/SalesDb` (leave out if you don't use them) |

**Save**. On the **Scale** tab: Min replicas **0**, Max replicas **1** (add an HTTP scale rule, 20 concurrent requests, if asked) → **Create**.

## 6. Check it

1. **Revisions and replicas**: the new revision is *Running* with 100% traffic.
2. **Overview → Application Url** + `/healthz` → `{"status":"ok"}`. The same URL + `/mcp` → `401` - authentication is working.
3. **Monitoring → Log stream**: the start-up line shows `auth=apikey writes=off`.
4. Your MCP URL is **Application Url + `/mcp`**, e.g. `https://azmcp-mcp.<something>.<region>.azurecontainerapps.io/mcp`.

API-key mode works with clients that can send a header (VS Code, Claude Code, scripts).
**For Claude.ai / Claude Desktop custom connectors use Entra ID** - continue below.

## 7. Switch to Microsoft Entra ID sign-in (recommended)

1. Create the app registration: [entra-app.md](entra-app.md). The redirect URI is **Application Url + `/auth/callback`**.
2. Container App → **Security → Secrets → Add**: `entra-client-secret` (the app's client secret) and `jwt-signing-key` (another random 32+ character value, e.g. `openssl rand -hex 32`; keep it stable).
3. **Create new revision** → container → **Edit** → environment variables:

| Name | Source | Value |
|---|---|---|
| `AUTH_MODE` | Manual entry | `entra` |
| `ENTRA_TENANT_ID` | Manual entry | Directory (tenant) ID of the app registration |
| `ENTRA_CLIENT_ID` | Manual entry | Application (client) ID |
| `ENTRA_CLIENT_SECRET` | Reference a secret | `entra-client-secret` |
| `JWT_SIGNING_KEY` | Reference a secret | `jwt-signing-key` |
| `ALLOWED_USERS` | Manual entry | recommended: your sign-in email or Entra object ID (comma-separated list) |

You can delete `MCP_API_KEY` now. **Save → Create**.

4. Optional, so people stay signed in when the app scales to zero or restarts:
   create a **Storage account** (Standard LRS) in the resource group, give the identity **Storage Table Data Contributor** on it
   (storage account → Access control (IAM)), and add `OAUTH_STATE_STORAGE_ACCOUNT` = the storage account name.
   Without it, users simply reconnect after a restart. Alternatively set Min replicas to **1** (costs more, never cold).

Then [connect Claude](../README.md#connect-claude).

## What creates a new revision?

| Change | New revision? |
|---|---|
| Image, CPU/memory, environment variables, scale settings | yes |
| Secrets, ingress, identity | no - restart the revision (or create a new one) for changed secrets to be picked up |

## Troubleshooting

| Symptom | Fix |
|---|---|
| Revision *Activation failed*; log stream says `Set AUTH_MODE` / `MCP_API_KEY ... at least 32` / `ENTRA_...` | a required setting is missing - fix the environment variables and create a new revision |
| `/healthz` times out | ingress target port must be **8000** |
| Tools say *AuthorizationFailed* | the identity lacks a role on that scope (step 2), or `AZURE_CLIENT_ID` is missing/wrong; new role assignments can take a few minutes |
| `list_subscriptions` is empty | no Reader role yet, or `AZURE_SUBSCRIPTION_IDS` lists subscriptions the identity can't see |
