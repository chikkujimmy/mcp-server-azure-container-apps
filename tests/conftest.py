import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parent.parent / "server"
sys.path.insert(0, str(SERVER))

ENV_KEYS = ["AZURE_SUBSCRIPTION_IDS", "AZURE_CLIENT_ID", "ALLOW_WRITE_ACTIONS", "WRITE_ACTION_ALLOWLIST",
            "LOG_ANALYTICS_WORKSPACE_ID", "AUTH_MODE", "MCP_API_KEY", "MCP_TRANSPORT", "MCP_HOST", "ENTRA_TENANT_ID",
            "ENTRA_CLIENT_ID", "ENTRA_CLIENT_SECRET", "JWT_SIGNING_KEY", "PUBLIC_BASE_URL", "ALLOWED_USERS",
            "OAUTH_STATE_STORAGE_ACCOUNT", "CONTAINER_APP_NAME", "CONTAINER_APP_ENV_DNS_SUFFIX", "DISABLED_TOOL_MODULES",
            "SQL_TARGETS", "SQL_MAX_ROWS", "SQL_QUERY_TIMEOUT", "SQL_PASSWORD", "SQL_VM_PASSWORD"]

SUB_A = "11111111-1111-1111-1111-111111111111"
SUB_B = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def env(monkeypatch):
    """Clean environment + stdio transport (no auth needed) for in-process tool tests."""
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("MCP_TRANSPORT", "stdio")
    import azure_client
    azure_client._subs_cache = None
    azure_client._api_cache.clear()

    def set_env(**kw):
        for k, v in kw.items():
            monkeypatch.setenv(k, str(v))
    return set_env


class FakeAzure:
    """Records calls and answers them from a list of (method, path-substring, response) routes."""

    def __init__(self):
        self.calls = []
        self.routes = []

    def on(self, method, pattern, response):
        """pattern: regular expression searched in the request path."""
        self.routes.append((method, re.compile(pattern), response))
        return self

    def __call__(self, method, path, **kw):
        self.calls.append({"method": method, "path": path, **kw})
        for m, c, resp in self.routes:
            if m == method and c.search(path):
                if isinstance(resp, Exception):
                    raise resp
                return resp(method, path, **kw) if callable(resp) else resp
        raise AssertionError(f"unexpected Azure call {method} {path}")


@pytest.fixture
def fake_azure(monkeypatch):
    import azure_client
    fake = FakeAzure()
    fake.on("GET", r"^/subscriptions$", {"value": [
        {"subscriptionId": SUB_A, "displayName": "dev", "state": "Enabled", "tenantId": "t"},
        {"subscriptionId": SUB_B, "displayName": "prod", "state": "Enabled", "tenantId": "t"}]})
    monkeypatch.setattr(azure_client, "request", fake)
    return fake


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(extra_env: dict, port: int):
    env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    env.update({"MCP_TRANSPORT": "http", "MCP_HOST": "127.0.0.1", "MCP_PORT": str(port), "PYTHONUNBUFFERED": "1"})
    env.update(extra_env)
    proc = subprocess.Popen([sys.executable, str(SERVER / "app.py")], env=env, cwd=str(SERVER),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    import httpx
    for _ in range(100):
        if proc.poll() is not None:
            return proc
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1).status_code == 200:
                return proc
        except httpx.HTTPError:
            time.sleep(0.15)
    return proc
