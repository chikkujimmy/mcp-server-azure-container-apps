"""Write actions: off by default, confirm=true required, allow-listed, audited."""
import asyncio
import logging

from conftest import SUB_A
from test_tools import call, server

VM = f"/subscriptions/{SUB_A}/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vm1"
CA = f"/subscriptions/{SUB_A}/resourceGroups/rg1/providers/Microsoft.App/containerApps/app1"
WRITE_TOOLS = {"vm_power_action", "restart_web_app", "scale_container_app", "set_tags", "remove_tags", "resource_action"}


def names():
    return {t.name for t in asyncio.run(server().list_tools())}


def test_write_tools_absent_by_default(env, fake_azure):
    assert not (names() & WRITE_TOOLS)


def test_write_tools_absent_when_flag_false(env, fake_azure):
    env(ALLOW_WRITE_ACTIONS="false")
    assert not (names() & WRITE_TOOLS)


def test_write_tools_present_and_marked_when_enabled(env, fake_azure):
    env(ALLOW_WRITE_ACTIONS="true")
    tools = {t.name: t for t in asyncio.run(server().list_tools())}
    assert WRITE_TOOLS <= set(tools)
    for n in WRITE_TOOLS:
        assert tools[n].annotations.read_only_hint is False
        assert "RBAC is the real boundary" in tools[n].description
        assert "confirm" in tools[n].parameters["properties"]


def test_confirm_required_and_no_azure_call(env, fake_azure):
    env(ALLOW_WRITE_ACTIONS="true")
    err, msg = call(server(), "vm_power_action", resource_id=VM, action="restart")
    assert err and "confirm=true" in msg
    err, msg = call(server(), "vm_power_action", resource_id=VM, action="restart", confirm=False)
    assert err
    assert fake_azure.calls == []


def test_confirmed_action_calls_azure_and_is_audited(env, fake_azure, caplog):
    env(ALLOW_WRITE_ACTIONS="true")
    fake_azure.on("GET", r"/providers/Microsoft\.Compute$", {"resourceTypes": [
        {"resourceType": "virtualMachines", "apiVersions": ["2024-07-01", "2024-03-01"]}]})
    fake_azure.on("POST", r"/vm1/powerOff$", {})
    with caplog.at_level(logging.INFO, logger="audit"):
        err, data = call(server(), "vm_power_action", resource_id=VM, action="stop", confirm=True)
    assert not err, data
    post = [c for c in fake_azure.calls if c["method"] == "POST"][0]
    assert post["path"].endswith("/powerOff") and post["api_version"] == "2024-07-01"
    line = [r.message for r in caplog.records if r.name == "audit"][0]
    assert '"tool": "vm_power_action"' in line and '"caller": "local"' in line and VM in line and '"at"' in line


def test_wrong_resource_type_refused(env, fake_azure):
    env(ALLOW_WRITE_ACTIONS="true")
    err, msg = call(server(), "vm_power_action", resource_id=CA, action="start", confirm=True)
    assert err and "virtualmachines" in msg.lower()


def test_resource_action_allow_list(env, fake_azure):
    env(ALLOW_WRITE_ACTIONS="true")
    err, msg = call(server(), "resource_action", resource_id=VM, action="delete", confirm=True)
    assert err and "not allowed" in msg
    env(WRITE_ACTION_ALLOWLIST="restart,regenerateKey")
    err, msg = call(server(), "resource_action", resource_id=VM, action="start", confirm=True)
    assert err and "not allowed" in msg


def test_scale_container_app_patch_body(env, fake_azure):
    env(ALLOW_WRITE_ACTIONS="true")
    fake_azure.on("GET", r"/providers/Microsoft\.App$", {"resourceTypes": [{"resourceType": "containerApps", "apiVersions": ["2025-01-01"]}]})
    fake_azure.on("PATCH", r"/containerApps/app1$", {})
    err, data = call(server(), "scale_container_app", resource_id=CA, min_replicas=0, max_replicas=2, confirm=True)
    assert not err
    patch = [c for c in fake_azure.calls if c["method"] == "PATCH"][0]
    assert patch["body"] == {"properties": {"template": {"scale": {"minReplicas": 0, "maxReplicas": 2}}}}
    err, msg = call(server(), "scale_container_app", resource_id=CA, min_replicas=3, max_replicas=1, confirm=True)
    assert err


def test_tags_merge_and_remove(env, fake_azure):
    env(ALLOW_WRITE_ACTIONS="true")
    fake_azure.on("PATCH", "tags/default", lambda m, p, **k: {"properties": {"tags": {"env": "dev"}}})
    fake_azure.on("GET", "tags/default", {"properties": {"tags": {"Owner": "me", "env": "dev"}}})
    err, data = call(server(), "set_tags", resource_id=CA, tags={"env": "dev"}, confirm=True)
    assert not err
    assert [c for c in fake_azure.calls if c["method"] == "PATCH"][0]["body"]["operation"] == "Merge"
    err, data = call(server(), "remove_tags", resource_id=CA, keys=["owner"], confirm=True)
    assert not err and data["removed"] == ["Owner"]
    assert [c for c in fake_azure.calls if c["method"] == "PATCH"][-1]["body"] == {"operation": "Delete", "properties": {"tags": {"Owner": "me"}}}


def test_allowed_users_enforced_in_entra_mode(env, fake_azure, monkeypatch):
    import config
    import fastmcp.server.dependencies as deps
    import safety

    class Tok:
        claims = {"preferred_username": "someone@example.com", "oid": "abc"}
    monkeypatch.setattr(deps, "get_access_token", lambda: Tok())
    env(AUTH_MODE="entra", ALLOWED_USERS="me@example.com, ABC")
    config.load()
    safety.check_user()  # oid matches (case-insensitive)
    env(ALLOWED_USERS="me@example.com")
    config.load()
    import pytest
    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError):
        safety.check_user()
