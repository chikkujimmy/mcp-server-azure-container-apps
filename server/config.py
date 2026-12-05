"""All configuration comes from environment variables (Container Apps: Containers > Environment variables)."""
from __future__ import annotations

import os
import re

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _get(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _bool(name: str, default: bool = False) -> bool:
    v = _get(name)
    if not v:
        return default
    return v.lower() in ("1", "true", "yes", "on")


def _list(name: str) -> list[str]:
    return [p.strip() for p in _get(name).replace(";", ",").split(",") if p.strip()]


class Settings:
    """Snapshot of the environment. Call `load()` again after changing os.environ (tests do)."""

    def __init__(self) -> None:
        # --- Azure scope ---
        self.subscription_ids: list[str] = [s.lower() for s in _list("AZURE_SUBSCRIPTION_IDS")]
        self.client_id: str = _get("AZURE_CLIENT_ID")              # user-assigned managed identity (optional)
        self.log_analytics_workspace_id: str = _get("LOG_ANALYTICS_WORKSPACE_ID")
        self.arm_endpoint: str = _get("AZURE_ARM_ENDPOINT", "https://management.azure.com").rstrip("/")
        self.max_rows: int = int(_get("MAX_ROWS", "200"))

        # --- write actions (OFF by default) ---
        self.allow_write: bool = _bool("ALLOW_WRITE_ACTIONS", False)
        self.action_allowlist: list[str] = [a.lower() for a in (_list("WRITE_ACTION_ALLOWLIST") or ["start", "stop", "restart"])]

        # --- transport ---
        self.transport: str = _get("MCP_TRANSPORT", "http").lower()       # http | stdio (stdio = local dev only)
        self.host: str = _get("MCP_HOST", "0.0.0.0")
        self.port: int = int(_get("MCP_PORT", "8000"))
        self.path: str = _get("MCP_PATH", "/mcp")

        # --- auth ---
        self.auth_mode: str = _get("AUTH_MODE").lower()                    # entra | apikey | none (localhost only)
        self.api_key: str = _get("MCP_API_KEY")
        self.entra_tenant_id: str = _get("ENTRA_TENANT_ID")
        self.entra_client_id: str = _get("ENTRA_CLIENT_ID")
        self.entra_client_secret: str = _get("ENTRA_CLIENT_SECRET")
        self.entra_scope: str = _get("ENTRA_SCOPE", "mcp.access")
        self.jwt_signing_key: str = _get("JWT_SIGNING_KEY")
        self.oauth_storage_account: str = _get("OAUTH_STATE_STORAGE_ACCOUNT")
        self.allowed_users: list[str] = [u.lower() for u in _list("ALLOWED_USERS")]
        self.public_base_url: str = _get("PUBLIC_BASE_URL").rstrip("/") or self._container_apps_url()

        self.log_level: str = _get("LOG_LEVEL", "INFO").upper()

    @staticmethod
    def _container_apps_url() -> str:
        # Azure Container Apps injects these into every container, so the public URL needs no configuration.
        app, suffix = _get("CONTAINER_APP_NAME"), _get("CONTAINER_APP_ENV_DNS_SUFFIX")
        return f"https://{app}.{suffix}" if app and suffix else ""

    def validate(self) -> None:
        """Refuse to start with an unsafe or incomplete configuration."""
        bad = [s for s in self.subscription_ids if not _GUID.match(s)]
        if bad:
            raise ValueError("AZURE_SUBSCRIPTION_IDS must be a comma-separated list of subscription GUIDs.")
        if self.transport == "stdio":
            return  # local process, no network listener
        if self.auth_mode not in ("entra", "apikey", "none"):
            raise ValueError("Set AUTH_MODE to 'entra' or 'apikey'. An HTTP endpoint never runs without authentication.")
        if self.auth_mode == "none" and self.host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("AUTH_MODE=none is only allowed when MCP_HOST=127.0.0.1 (local development).")
        if self.auth_mode == "apikey" and len(self.api_key) < 32:
            raise ValueError("AUTH_MODE=apikey needs MCP_API_KEY with at least 32 characters.")
        if self.auth_mode == "entra":
            missing = [n for n, v in (("ENTRA_TENANT_ID", self.entra_tenant_id), ("ENTRA_CLIENT_ID", self.entra_client_id),
                                      ("ENTRA_CLIENT_SECRET", self.entra_client_secret), ("JWT_SIGNING_KEY", self.jwt_signing_key),
                                      ("PUBLIC_BASE_URL", self.public_base_url)) if not v]
            if missing:
                raise ValueError("AUTH_MODE=entra needs: " + ", ".join(missing))
            if len(self.jwt_signing_key) < 32:
                raise ValueError("JWT_SIGNING_KEY must be at least 32 characters (keep it stable across restarts).")


settings = Settings()


def load() -> Settings:
    global settings
    settings = Settings()
    return settings
