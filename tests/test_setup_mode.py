"""Missing / invalid configuration: the HTTP server starts in SETUP MODE (no MCP server, no tools), never crash-loops,
never runs unauthenticated, and never shows setting values."""
import subprocess
import sys

import httpx
import pytest
from conftest import SERVER, free_port, start_server

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
SECRETISH = "short-secret-VALUE-123"


def run_setup(extra, host="127.0.0.1"):
    port = free_port()
    proc = start_server({**extra, "MCP_HOST": host}, port)
    assert proc.poll() is None, proc.stdout.read()
    return proc, f"http://127.0.0.1:{port}"


def stop(proc):
    proc.terminate()
    out, _ = proc.communicate(timeout=10)
    return out


CASES = [
    ({}, ["AUTH_MODE"]),
    ({"AUTH_MODE": "bogus"}, ["AUTH_MODE"]),
    ({"AUTH_MODE": "none"}, ["AUTH_MODE"]),                                   # none on 0.0.0.0
    ({"AUTH_MODE": "apikey"}, ["MCP_API_KEY"]),
    ({"AUTH_MODE": "apikey", "MCP_API_KEY": SECRETISH}, ["MCP_API_KEY"]),     # too short
    ({"AUTH_MODE": "entra", "ENTRA_CLIENT_SECRET": SECRETISH},
     ["ENTRA_TENANT_ID", "ENTRA_CLIENT_ID", "PUBLIC_BASE_URL"]),        # JWT_SIGNING_KEY is optional (derived)
    ({"AUTH_MODE": "entra"}, ["ENTRA_TENANT_ID", "ENTRA_CLIENT_ID", "ENTRA_CLIENT_SECRET", "PUBLIC_BASE_URL"]),
    ({"AUTH_MODE": "entra", "ENTRA_TENANT_ID": "t", "ENTRA_CLIENT_ID": "c", "ENTRA_CLIENT_SECRET": "s",
      "JWT_SIGNING_KEY": SECRETISH, "PUBLIC_BASE_URL": "https://x.example.com"}, ["JWT_SIGNING_KEY"]),
    ({"AUTH_MODE": "apikey", "MCP_API_KEY": "k" * 40, "AZURE_SUBSCRIPTION_IDS": "not-a-guid-" + SECRETISH}, ["AZURE_SUBSCRIPTION_IDS"]),
    ({"AUTH_MODE": "apikey", "MCP_API_KEY": "k" * 40, "SQL_TARGETS": "broken entry " + SECRETISH}, ["SQL_TARGETS"]),
]


@pytest.mark.parametrize("extra, missing", CASES)
def test_setup_mode_instead_of_crash(extra, missing):
    proc, base = run_setup(extra, host="0.0.0.0")
    try:
        h = httpx.get(base + "/healthz")
        assert h.status_code == 200 and h.json() == {"status": "setup_required", "missing": missing}
        page = httpx.get(base + "/")
        assert page.status_code == 200 and "Setup required" in page.text and "AUTH_MODE" in page.text
        assert "docs/deploy-portal.md" in page.text
        for name in missing:
            assert name in page.text
        bodies = [h.text, page.text]
        # MCP endpoint (with or without a token) and anything else: 503, no tools
        for method, path, kw in [("POST", "/mcp", {"json": INIT, "headers": HDR}),
                                 ("POST", "/mcp", {"json": INIT, "headers": {**HDR, "Authorization": "Bearer " + "k" * 40}}),
                                 ("GET", "/mcp", {}), ("GET", "/.well-known/oauth-protected-resource/mcp", {}),
                                 ("POST", "/register", {"json": {}}), ("GET", "/anything/else", {}), ("DELETE", "/", {})]:
            r = httpx.request(method, base + path, **kw)
            assert r.status_code == 503, (method, path, r.status_code)
            assert "tools" not in r.text.lower() or "serves no tools" in r.text.lower()
            assert "resource_graph_query" not in r.text
            bodies.append(r.text)
        assert all(SECRETISH not in b for b in bodies)
    finally:
        out = stop(proc)
    assert "SETUP REQUIRED" in out


def test_logs_never_contain_secret_values():
    proc, base = run_setup({"AUTH_MODE": "apikey", "MCP_API_KEY": SECRETISH}, host="0.0.0.0")
    out = stop(proc)
    assert "SETUP REQUIRED" in out and "MCP_API_KEY" in out and SECRETISH not in out


def test_503_details():
    proc, base = run_setup({})
    try:
        assert httpx.post(base + "/").status_code == 503
        r = httpx.get(base + "/mcp")
        assert r.status_code == 503 and "SETUP MODE" in r.text and r.headers["retry-after"] == "60"
    finally:
        stop(proc)


def test_configured_server_is_not_in_setup_mode():
    proc, base = run_setup({"AUTH_MODE": "apikey", "MCP_API_KEY": "k" * 40})
    try:
        assert httpx.get(base + "/healthz").json() == {"status": "ok"}
        assert httpx.post(base + "/mcp", json=INIT, headers=HDR).status_code == 401
    finally:
        stop(proc)


def test_stdio_mode_still_exits_on_bad_config():
    p = subprocess.run([sys.executable, str(SERVER / "app.py")], cwd=str(SERVER), capture_output=True, text=True, timeout=60,
                       env={"MCP_TRANSPORT": "stdio", "AZURE_SUBSCRIPTION_IDS": "nope", "PATH": "/usr/bin:/bin"})
    assert p.returncode == 2 and "AZURE_SUBSCRIPTION_IDS" in p.stderr


def test_setup_app_has_no_mcp_routes():
    import app
    paths = {getattr(r, "path", "") for r in app.create_setup_app(["AUTH_MODE"]).routes}
    assert paths == {"/healthz", "/", "/{path:path}"}


def test_entra_with_only_three_settings_starts_normally():
    """The portal flow: AUTH_MODE, ENTRA_TENANT_ID, ENTRA_CLIENT_ID, ENTRA_CLIENT_SECRET (PUBLIC_BASE_URL comes from Container Apps)."""
    port = free_port()
    proc = start_server({"AUTH_MODE": "entra", "ENTRA_TENANT_ID": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                         "ENTRA_CLIENT_ID": "12345678-90ab-cdef-1234-567890abcdef", "ENTRA_CLIENT_SECRET": "fake-secret-value",
                         "CONTAINER_APP_NAME": "azmcp-mcp", "CONTAINER_APP_ENV_DNS_SUFFIX": "x.eastus.azurecontainerapps.io",
                         "FASTMCP_HOME": "/tmp/fastmcp-test-home2"}, port)
    try:
        base = f"http://127.0.0.1:{port}"
        assert httpx.get(base + "/healthz").json() == {"status": "ok"}
        r = httpx.post(base + "/mcp", json=INIT, headers=HDR)
        assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
        assert "https://azmcp-mcp.x.eastus.azurecontainerapps.io" in r.headers["www-authenticate"]
    finally:
        out = stop(proc)
    assert "derived from ENTRA_CLIENT_SECRET" in out and "fake-secret-value" not in out
