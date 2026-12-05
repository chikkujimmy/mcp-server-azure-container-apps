"""Authentication for the HTTP endpoint. AUTH_MODE=entra (recommended) or apikey. There is no "off" on a public URL.

entra  - Microsoft Entra ID sign-in through FastMCP's AzureProvider (an OAuth proxy). MCP clients such as
         Claude's custom connectors discover it automatically (OAuth metadata + dynamic client registration),
         so users only paste the server URL. Users sign in with their Microsoft account; only your tenant's
         users can get a token (single-tenant app registration), optionally narrowed by ALLOWED_USERS and by
         "Assignment required" on the Enterprise application.
apikey - A static bearer token (MCP_API_KEY) in the Authorization header, for clients that let you set headers
         (VS Code, scripts). Compared in constant time.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging

import config

log = logging.getLogger("mcp")

# Redirect URIs MCP clients may register with the OAuth proxy (NOT the Entra app's redirect URI, which is
# <server>/auth/callback). Claude web/desktop/mobile, VS Code, and loopback for CLI clients.
DEFAULT_CLIENT_REDIRECTS = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "https://vscode.dev/redirect",
    "http://localhost:*",
    "http://127.0.0.1:*",
]

OPEN_PATHS = {"/healthz"}


class ApiKeyMiddleware:
    """Pure-ASGI bearer-token check. Everything except GET /healthz needs `Authorization: Bearer <MCP_API_KEY>`."""

    def __init__(self, app, api_key: str) -> None:
        self.app = app
        self._digest = hashlib.sha256(api_key.encode()).digest()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") in OPEN_PATHS:
            return await self.app(scope, receive, send)
        token = ""
        for k, v in scope.get("headers", []):
            if k == b"authorization":
                raw = v.decode("latin-1").strip()
                if raw[:7].lower() == "bearer ":
                    token = raw[7:].strip()
                break
        if token and hmac.compare_digest(hashlib.sha256(token.encode()).digest(), self._digest):
            return await self.app(scope, receive, send)
        body = json.dumps({"error": "unauthorized"}).encode()
        await send({"type": "http.response.start", "status": 401, "headers": [
            (b"content-type", b"application/json"), (b"www-authenticate", b'Bearer realm="mcp"'),
            (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


def _oauth_storage(s: config.Settings):
    """Where the OAuth proxy keeps client registrations and token mappings.

    With OAUTH_STATE_STORAGE_ACCOUNT set: an Azure Table (via the managed identity, encrypted with a key derived
    from JWT_SIGNING_KEY) - survives restarts and scale-to-zero, so users stay signed in.
    Without it: FastMCP's default encrypted file store inside the container - lost on every restart/scale-to-zero
    (users must reconnect), fine for a quick test.
    """
    if not s.oauth_storage_account:
        log.warning("OAUTH_STATE_STORAGE_ACCOUNT not set: OAuth sessions are lost when the container restarts.")
        return None
    from azure.identity.aio import DefaultAzureCredential
    from cryptography.fernet import Fernet
    from key_value.aio.stores.azure_tables import AzureTablesSanitizationStrategy, AzureTablesStore
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    cred = (DefaultAzureCredential(managed_identity_client_id=s.client_id) if s.client_id
            else DefaultAzureCredential())
    store = AzureTablesStore(account_name=s.oauth_storage_account, credential=cred, table_name="mcpoauth",
                             collection_sanitization_strategy=AzureTablesSanitizationStrategy(),
                             key_sanitization_strategy=AzureTablesSanitizationStrategy())
    key = base64.urlsafe_b64encode(hashlib.sha256(("oauth-storage|" + s.jwt_signing_key).encode()).digest())
    return FernetEncryptionWrapper(store, fernet=Fernet(key), raise_on_decryption_error=False)


def build_entra_provider(s: config.Settings):
    from fastmcp.server.auth.providers.azure import AzureProvider

    extra = [u.strip() for u in (config._get("OAUTH_ALLOWED_REDIRECT_URIS") or "").split(",") if u.strip()]
    return AzureProvider(
        client_id=s.entra_client_id,
        client_secret=s.entra_client_secret,
        tenant_id=s.entra_tenant_id,
        base_url=s.public_base_url,
        required_scopes=[s.entra_scope],
        allowed_client_redirect_uris=DEFAULT_CLIENT_REDIRECTS + extra,
        jwt_signing_key=s.jwt_signing_key,
        client_storage=_oauth_storage(s),
    )
