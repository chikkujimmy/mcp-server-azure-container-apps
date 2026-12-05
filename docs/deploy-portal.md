# Deploy with the Azure portal (click by click)

No tools to install: everything happens in the browser, about 15 minutes. You end up with the MCP server running on
Azure Container Apps, reading your subscription through a **system-assigned managed identity**, with **Microsoft Entra ID**
sign-in so Claude can connect with just the URL.

Prefer fewer clicks? The **Deploy to Azure** button and the Cloud Shell script in the [README](../README.md#quick-deploy) do the same
with a *user-assigned* identity (they set `AZURE_CLIENT_ID` for you). This guide uses the simpler system-assigned identity.

> Portal labels move around now and then (checked December 2026). If a screen differs, look for the nearest equivalent.

## The flow

1. Create the Container App with the server image → it starts in **setup mode** (safe: no tools, just a "setup required" page).
2. Turn on its managed identity and give it **Reader**.
3. Register an Entra app (for sign-in).
4. Add one secret and four environment variables → new revision → the server is live.
5. Connect Claude.

## 1. Create the Container App (image straight in the wizard)

Search **Container Apps → Create → Container App**.

### Basics

| Field | Value |
|---|---|
| Subscription | yours |
| Resource group | **Create new** → `rg-azure-mcp` |
| Container app name | `azmcp-mcp` |
| Optimize for Azure Functions | unchecked |
| Deployment source | **Container image** |
| Region | one near you |
| Container Apps environment | **Create new environment** (see below) |

**Create Container Apps environment** pane:
- **Basics**: name `azmcp-env`, zone redundancy disabled. Environment type **Workload profiles** - leave only the built-in
  **Consumption** profile (don't add a profile): serverless, per-second billing, scale to zero.
- **Monitoring**: keep the default **Azure Monitor** (the *Log Analytics* option is marked *Legacy*). **Log stream** still works.
  Saved, queryable logs are optional - see [step 7](#7-optional-extras).
- **Networking**: leave the defaults (public, no virtual network).
- **Create**.

### Container

| Field | Value |
|---|---|
| Use quickstart image | **untick** |
| Name | `mcp` |
| Image source | **Docker Hub or other registries** |
| Image type | **Public** |
| Registry login server | `ghcr.io` |
| Image and tag | `chikkujimmy/mcp-server-azure-container-apps:latest` |
| CPU and memory | **0.25 CPU cores, 0.5 Gi memory** |
| Environment variables | none yet |

### Ingress

| Field | Value |
|---|---|
| Ingress | **Enabled** |
| Ingress traffic | **Accepting traffic from anywhere** |
| Ingress type | **HTTP** |
| Transport | **Auto** |
| Insecure connections | unchecked |
| Target port | **8000** |

**Review + create → Create** → wait 2-5 minutes → **Go to resource**.

## 2. See setup mode

Open the **Application Url** from **Overview**: a *Setup required* page lists what is missing. `<Application Url>/healthz` returns
`{"status":"setup_required","missing":["AUTH_MODE"]}` (this keeps the health probes green), and `/mcp` answers `503`.
Nothing is served without authentication. Keep the URL handy - it is your server's address.

## 3. Managed identity + Reader

1. Container App → **Settings → Identity** (on some screens *Security → Identity*) → **System assigned** → Status **On** → **Save** → **Yes**.
2. Still there: **Azure role assignments → Add role assignment** → Scope **Subscription** → your subscription → Role **Reader** → **Save**.
   Repeat for every subscription the server should see (or use Scope *Resource group* for a narrower view).

The identity can do only what you grant here - this is the real security boundary. Reader covers resources, Resource Graph,
metrics, activity log, resource health, Advisor and cost data. Write roles only if you turn on write actions: see [RBAC](rbac.md).
(Assigning roles needs **Owner** or **User Access Administrator** on the scope.) Do **not** set `AZURE_CLIENT_ID` - that is only for a user-assigned identity.

> **Alternative - user-assigned identity** (what the Deploy button and Cloud Shell script use): create a *Managed Identity* resource,
> give it the roles, add it under **Identity → User assigned**, and set the environment variable `AZURE_CLIENT_ID` to its **Client ID**.

## 4. Register the Entra app (sign-in)

Full details: [entra-app.md](entra-app.md). In short, **Microsoft Entra ID → App registrations → New registration**:

1. Name `azure-mcp-server`; **Accounts in this organizational directory only**; Redirect URI platform **Web**:
   `<Application Url>/auth/callback` → **Register**. Note the **Application (client) ID** and **Directory (tenant) ID**.
2. **Expose an API** → Application ID URI **Add** (accept `api://<client-id>`) → **Add a scope** `mcp.access`, *Admins and users*, display names, **Enabled**.
3. **Manifest** → `"requestedAccessTokenVersion": 2` → **Save**.
4. **Certificates & secrets → New client secret** → copy the **Value** (shown once).

## 5. Secret + environment variables → live

1. Container App → **Settings → Secrets** (or *Security → Secrets*) → **Add** → Key `entra-client-secret`, Type *Container Apps Secret*,
   Value = the client secret → **Add**.
2. **Application → Revisions and replicas → Create new revision** (on some screens **Edit and deploy**) → select container `mcp` → **Edit** →
   **Environment variables**:

| Name | Source | Value |
|---|---|---|
| `AUTH_MODE` | Manual entry | `entra` |
| `ENTRA_TENANT_ID` | Manual entry | Directory (tenant) ID |
| `ENTRA_CLIENT_ID` | Manual entry | Application (client) ID |
| `ENTRA_CLIENT_SECRET` | **Reference a secret** | `entra-client-secret` |
| `ALLOWED_USERS` | Manual entry | recommended: your sign-in email or Entra object ID (comma-separated list) |
| `AZURE_SUBSCRIPTION_IDS` | Manual entry | optional: limit the server to these subscription IDs |
| `ALLOW_WRITE_ACTIONS` | Manual entry | optional, default `false` (see [write actions](../README.md#write-actions)) |
| `SQL_TARGETS` | Manual entry | optional: enables the [Microsoft SQL tools](sql.md) |

   **Save**. On the **Scale** tab: min replicas **0**, max **1**. → **Create**.

3. When the new revision is running, `<Application Url>/healthz` shows `{"status":"ok"}` and `/mcp` answers `401` (sign-in required).
   **Monitoring → Log stream** shows `Starting azure-mcp ... auth=entra writes=off`.

Your MCP URL is **`<Application Url>/mcp`**.

The server signs the tokens it gives to MCP clients with a key derived from the client secret, so **rotating the client secret signs
everyone out** (they just reconnect). To decouple them, add a secret `jwt-signing-key` (32+ random characters) and the variable
`JWT_SIGNING_KEY` referencing it.

## 6. Connect Claude

**Settings → Connectors → Add custom connector** → name `Azure`, URL `<Application Url>/mcp` (leave the advanced OAuth fields empty)
→ **Add → Connect** → Microsoft sign-in → consent. Then enable the connector in a chat. More: [README](../README.md#connect-claude).
If the first connect times out, the app was probably waking from zero - try again.

## 7. Optional extras

- **Stay signed in across restarts / scale-to-zero:** create a **Storage account** (Standard LRS) in the resource group, give the Container App's
  identity **Storage Table Data Contributor** on it (storage account → *Access control (IAM)*), and add `OAUTH_STATE_STORAGE_ACCOUNT` = its name.
  Without it, people reconnect after a restart or new revision. Or set min replicas to **1** (costs more, never cold).
- **Saved logs / `log_analytics_query`:** Log stream is live only. To keep logs, add a **diagnostic setting** on the Container Apps environment
  (*Monitoring → Diagnostic settings → Add*) that sends console/system logs to a **Log Analytics workspace**. To let Claude query a workspace,
  give the identity **Log Analytics Reader** on it and set `LOG_ANALYTICS_WORKSPACE_ID` to the workspace ID.
- **Write actions:** `ALLOW_WRITE_ACTIONS=true` plus a narrow write role ([RBAC](rbac.md)).

## Alternative: API key (for non-Claude clients)

Claude.ai / Claude Desktop custom connectors need Entra sign-in. For VS Code, Claude Code, scripts or a quick test you can use an API key instead:
1. Create a key of 32+ characters (e.g. in Cloud Shell: `openssl rand -hex 32`, or a password manager).
2. **Secrets → Add** `mcp-api-key` with the key.
3. **Create new revision** → env vars `AUTH_MODE` = `apikey`, `MCP_API_KEY` = **Reference a secret** `mcp-api-key` → **Create**.
4. Clients send `Authorization: Bearer <key>` ([client examples](../README.md#vs-code-claude-code-and-other-clients)).

## What creates a new revision?

| Change | New revision? |
|---|---|
| Image, CPU/memory, environment variables, scale settings | yes |
| Secrets, ingress, identity, role assignments | no - restart the revision (or create a new one) for changed secrets to be picked up |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `/healthz` says `setup_required` | the `missing` list names what to set; add it in a new revision (names only are shown, never values) |
| Revision stuck *Activating* / `/healthz` times out | ingress target port must be **8000** |
| Claude: sign-in error about the redirect URI | the app registration's Web redirect URI must be exactly `<Application Url>/auth/callback` |
| Signed in but "not in ALLOWED_USERS" | add your email or object ID to `ALLOWED_USERS` |
| Tools say *AuthorizationFailed* | the identity lacks a role on that scope (step 3); new assignments can take a few minutes |
| `list_subscriptions` is empty | no Reader role yet, or `AZURE_SUBSCRIPTION_IDS` lists subscriptions the identity can't see |
| Everyone got signed out | the client secret was rotated (or the app restarted without `OAUTH_STATE_STORAGE_ACCOUNT`) - reconnect |
