"""The real HTTP server (subprocess): AUTH_MODE=apikey, /healthz, and refusing unsafe configurations."""
import asyncio
import httpx
import pytest
from conftest import free_port, start_server

KEY = "k" * 20 + "-test-key-0123456789"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def apikey_server():
    port = free_port()
    proc = start_server({"AUTH_MODE": "apikey", "MCP_API_KEY": KEY, "AZURE_SUBSCRIPTION_IDS": ""}, port)
    assert proc.poll() is None, proc.stdout.read()
    yield f"http://127.0.0.1:{port}"
    proc.terminate()
    proc.wait(10)


def test_healthz_open(apikey_server):
    r = httpx.get(apikey_server + "/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.parametrize("auth", [None, "Bearer wrong", f"Basic {KEY}", "Bearer", f"Bearer {KEY}x"])
def test_bad_or_missing_token_is_401(apikey_server, auth):
    h = dict(HDR)
    if auth is not None:
        h["Authorization"] = auth
    r = httpx.post(apikey_server + "/mcp", json=INIT, headers=h)
    assert r.status_code == 401 and "www-authenticate" in r.headers


def test_other_paths_also_protected(apikey_server):
    assert httpx.get(apikey_server + "/anything").status_code == 401


def test_valid_token_initialize_and_list_tools(apikey_server):
    r = httpx.post(apikey_server + "/mcp", json=INIT, headers={**HDR, "Authorization": f"Bearer {KEY}"})
    assert r.status_code == 200

    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    async def go():
        t = StreamableHttpTransport(apikey_server + "/mcp", headers={"Authorization": f"Bearer {KEY}"})
        async with Client(t) as c:
            return {x.name for x in await c.list_tools()}
    names = asyncio.run(go())
    assert "resource_graph_query" in names and "vm_power_action" not in names


def test_oauth_state_store_builds_without_network(env, monkeypatch):
    import auth
    import config
    env(JWT_SIGNING_KEY="j" * 48)
    config.load()
    assert auth._oauth_storage(config.settings) is None
    env(OAUTH_STATE_STORAGE_ACCOUNT="mcpstatetest")
    config.load()
    assert type(auth._oauth_storage(config.settings)).__name__ == "FernetEncryptionWrapper"
