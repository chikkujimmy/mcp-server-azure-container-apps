"""AUTH_MODE=entra: what an MCP client like Claude's custom connector needs to discover and register.
No real Entra tenant is contacted - only the server's own OAuth endpoints are exercised."""
import httpx
import pytest
from conftest import free_port, start_server

TENANT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CLIENT = "12345678-90ab-cdef-1234-567890abcdef"


@pytest.fixture(scope="module")
def entra_server():
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    proc = start_server({"AUTH_MODE": "entra", "ENTRA_TENANT_ID": TENANT, "ENTRA_CLIENT_ID": CLIENT,
                         "ENTRA_CLIENT_SECRET": "fake-secret-value",  # JWT_SIGNING_KEY left out: derived
                         "PUBLIC_BASE_URL": base, "FASTMCP_HOME": "/tmp/fastmcp-test-home"}, port)
    assert proc.poll() is None, proc.stdout.read()
    yield base
    proc.terminate()
    proc.wait(10)


def test_unauthenticated_mcp_gets_401_pointing_to_metadata(entra_server):
    r = httpx.post(entra_server + "/mcp", json={}, headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers.get("www-authenticate", "")


def test_protected_resource_metadata(entra_server):
    r = httpx.get(entra_server + "/.well-known/oauth-protected-resource/mcp")
    assert r.status_code == 200
    doc = r.json()
    assert doc["resource"].rstrip("/") == entra_server + "/mcp"
    assert len(doc["authorization_servers"]) == 1


def test_authorization_server_metadata(entra_server):
    r = httpx.get(entra_server + "/.well-known/oauth-authorization-server")
    assert r.status_code == 200
    doc = r.json()
    assert doc.get("registration_endpoint")
    assert "S256" in doc.get("code_challenge_methods_supported", [])
    assert any(s.endswith("mcp.access") for s in doc.get("scopes_supported", []))
    # Claude uses Client ID Metadata Documents when both of these are advertised, otherwise DCR
    assert doc.get("client_id_metadata_document_supported") is True
    assert "none" in doc.get("token_endpoint_auth_methods_supported", [])


def test_claude_can_register_but_unknown_redirects_cannot(entra_server):
    ok = httpx.post(entra_server + "/register", json={
        "client_name": "Claude", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "none"})
    assert ok.status_code in (200, 201), ok.text
    assert ok.json().get("client_id")
    bad = httpx.post(entra_server + "/register", json={
        "client_name": "evil", "redirect_uris": ["https://evil.example.com/cb"],
        "grant_types": ["authorization_code"], "response_types": ["code"], "token_endpoint_auth_method": "none"})
    assert bad.status_code >= 400


def test_healthz_open_in_entra_mode(entra_server):
    assert httpx.get(entra_server + "/healthz").status_code == 200


def test_signing_key_derivation(env):
    import config
    env(AUTH_MODE="entra", ENTRA_CLIENT_SECRET="secret-one")
    a = config.load()
    assert a.jwt_signing_key_derived and len(a.jwt_signing_key) == 64 and "secret-one" not in a.jwt_signing_key
    assert config.load().jwt_signing_key == a.jwt_signing_key                 # stable across restarts
    assert a.jwt_signing_key == config.derive_signing_key("secret-one")
    env(ENTRA_CLIENT_SECRET="secret-two")
    assert config.load().jwt_signing_key != a.jwt_signing_key                 # rotating the secret changes it
    env(JWT_SIGNING_KEY="x" * 40)
    b = config.load()
    assert b.jwt_signing_key == "x" * 40 and not b.jwt_signing_key_derived   # explicit value wins
    env(JWT_SIGNING_KEY="short", MCP_TRANSPORT="http")
    assert [n for n, _ in config.load().problems()] == ["ENTRA_TENANT_ID", "ENTRA_CLIENT_ID", "PUBLIC_BASE_URL", "JWT_SIGNING_KEY"]
