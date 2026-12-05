# Microsoft Entra ID sign-in (app registration)

With `AUTH_MODE=entra`, people connect with just the server URL and sign in with their Microsoft account.
The server acts as an OAuth authorization server for MCP clients (dynamic client registration, PKCE) and
sends the actual sign-in to Microsoft Entra ID - so Claude's **Add custom connector** dialog needs nothing but the URL.

The Cloud Shell script creates all of this for you (`bash deploy/cloudshell-deploy.sh --auth entra`). By hand:

## 1. Register the app

**Microsoft Entra ID → App registrations → New registration**

| Field | Value |
|---|---|
| Name | `azure-mcp-server` (anything) |
| Supported account types | **Accounts in this organizational directory only** (single tenant) |
| Redirect URI | platform **Web**, `https://<your-app>.<env>.<region>.azurecontainerapps.io/auth/callback` (your Container App URL + `/auth/callback`) |

**Register.** From **Overview** note the **Application (client) ID** and **Directory (tenant) ID**.

## 2. Expose an API (the scope the server asks for)

1. **Expose an API → Application ID URI → Add** → accept `api://<client-id>` → **Save**.
2. **Add a scope**: Scope name `mcp.access`, Who can consent **Admins and users**, fill the display names/descriptions (e.g. "Use the Azure MCP server"), State **Enabled** → **Add scope**.

## 3. Token version 2

**Manifest** → set `"requestedAccessTokenVersion": 2` (under `api`; older manifest editor: `accessTokenAcceptedVersion: 2`) → **Save**.

## 4. Client secret

**Certificates & secrets → Client secrets → New client secret** → description `mcp-server`, expiry of your choice → **Add**.
Copy the **Value** now (it is shown once) into the Container App secret `entra-client-secret`. Put a reminder in your calendar before it expires. Rotating it signs users out unless `JWT_SIGNING_KEY` is set.

## 5. Decide who may sign in

Anyone in your tenant who can sign in gets the **managed identity's** Azure permissions through the server
(Azure calls run as the identity, not as the person). Restrict it:

- **Enterprise applications** → your app → **Properties** → **Assignment required? = Yes** → **Users and groups** → add the people/groups allowed; and/or
- set `ALLOWED_USERS` on the Container App to a comma-separated list of sign-in names, emails or Entra object IDs.

## 6. Configure the Container App

| Env var | Value |
|---|---|
| `AUTH_MODE` | `entra` |
| `ENTRA_TENANT_ID` | Directory (tenant) ID |
| `ENTRA_CLIENT_ID` | Application (client) ID |
| `ENTRA_CLIENT_SECRET` | secret reference to `entra-client-secret` |
| `JWT_SIGNING_KEY` | **optional** secret reference, 32+ random characters. It signs the tokens the server issues to MCP clients. If unset, a key is derived from `ENTRA_CLIENT_SECRET` - so rotating the client secret signs everyone out (they reconnect once). Set it to keep sessions across secret rotations. |
| `ALLOWED_USERS` | optional allow-list (see above) |
| `OAUTH_STATE_STORAGE_ACCOUNT` | optional storage account name; keeps sign-ins across restarts (identity needs **Storage Table Data Contributor**) |
| `ENTRA_SCOPE` | only if you named the scope something other than `mcp.access` |
| `PUBLIC_BASE_URL` | only behind a custom domain; Container Apps' own URL is detected automatically |

## How a client connects

1. Client calls `/mcp` without a token → `401` with `WWW-Authenticate: Bearer resource_metadata=".../.well-known/oauth-protected-resource/mcp"`.
2. Client reads the metadata, then the server's `/.well-known/oauth-authorization-server`, and registers itself
   (dynamic client registration or a client ID metadata document). Only known redirect URIs are accepted:
   Claude (`https://claude.ai/api/mcp/auth_callback`, `https://claude.com/api/mcp/auth_callback`), VS Code, and `localhost`.
   Add others with `OAUTH_ALLOWED_REDIRECT_URIS` (comma-separated, `*` wildcards allowed).
3. Browser opens Microsoft sign-in (+ consent the first time) → back to `/auth/callback` → back to the client.
4. The client gets a token issued by the server (signed with `JWT_SIGNING_KEY`, or a key derived from the client secret) and uses it on every `/mcp` call.

## Personal Microsoft accounts

A personal account (outlook.com, hotmail.com...) that owns an Azure subscription lives as a guest in its
*Default Directory* tenant. Register the app in that same tenant and sign in with the same account.
For `ALLOWED_USERS` use your **object ID** (Entra ID → Users → you → Object ID); the email in the token may differ from the user principal name shown in the portal.
