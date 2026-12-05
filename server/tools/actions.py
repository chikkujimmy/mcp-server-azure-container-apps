"""Management actions - OFF unless ALLOW_WRITE_ACTIONS=true.

Safety model (read this before enabling):
  1. Azure RBAC is the real boundary. These tools run as the server's managed identity and can only do what
     its Azure roles allow. Give it the smallest role at the smallest scope (e.g. "Virtual Machine Contributor"
     on one resource group), never Owner.
  2. ALLOW_WRITE_ACTIONS only decides whether the tools exist at all. Off by default.
  3. Every call needs confirm=true, so the assistant must ask you first.
  4. Every call is written to the audit log (who / what / when / result) in the container logs.
"""
from __future__ import annotations

import azure_client as az
import config
from fastmcp.exceptions import ToolError
from safety import audit, register as _reg, require_write

_RBAC = " RBAC is the real boundary: this only works if the server's managed identity has an Azure role allowing it."


def _expect_type(info: dict, *types: str) -> None:
    t = az.full_type(info).lower()
    if t not in types:
        raise ToolError(f"This tool works on {', '.join(types)} resources, not '{az.full_type(info) or 'unknown'}'.")


def _do(tool: str, info: dict, params: dict, method: str, path: str, body=None) -> dict:
    try:
        res = az.request(method, path, api_version=az.api_version_for(info["id"]), body=body)
    except az.AzureError as e:
        audit(tool, info["id"], params, f"failed: {e}")
        raise
    audit(tool, info["id"], params, "accepted")
    return {"target": info["id"], "action": tool, "params": params, "result": res if isinstance(res, dict) else {}}


def vm_power_action(resource_id: str, action: str, confirm: bool = False) -> dict:
    """WRITE ACTION. Start, stop (power off, still billed for compute), deallocate (stop billing for compute) or
    restart a virtual machine. Requires confirm=true after the user explicitly agreed.
    Needs e.g. 'Virtual Machine Contributor' on the VM or its resource group."""
    require_write(confirm)
    ops = {"start": "start", "stop": "powerOff", "poweroff": "powerOff", "deallocate": "deallocate", "restart": "restart"}
    op = ops.get(action.strip().lower())
    if not op:
        raise ToolError("action must be start, stop, deallocate or restart")
    info = az.check_resource_id(resource_id)
    _expect_type(info, "microsoft.compute/virtualmachines")
    return _do("vm_power_action", info, {"action": op}, "POST", f"{info['id']}/{op}")


def restart_web_app(resource_id: str, confirm: bool = False) -> dict:
    """WRITE ACTION. Restart an App Service web app / function app (brief downtime). Requires confirm=true after
    the user explicitly agreed. Needs e.g. 'Website Contributor' on the app."""
    require_write(confirm)
    info = az.check_resource_id(resource_id)
    _expect_type(info, "microsoft.web/sites", "microsoft.web/sites/slots")
    return _do("restart_web_app", info, {}, "POST", f"{info['id']}/restart")


def scale_container_app(resource_id: str, min_replicas: int, max_replicas: int, confirm: bool = False) -> dict:
    """WRITE ACTION. Set a Container App's min/max replicas (0 = scale to zero; this creates a new revision).
    Requires confirm=true after the user explicitly agreed. Needs e.g. 'Contributor' (or a custom role with
    Microsoft.App/containerApps/write) on the app."""
    require_write(confirm)
    lo, hi = int(min_replicas), int(max_replicas)
    if lo < 0 or hi < 1 or lo > hi or hi > 300:
        raise ToolError("Need 0 <= min_replicas <= max_replicas, 1 <= max_replicas <= 300")
    info = az.check_resource_id(resource_id)
    _expect_type(info, "microsoft.app/containerapps")
    body = {"properties": {"template": {"scale": {"minReplicas": lo, "maxReplicas": hi}}}}
    return _do("scale_container_app", info, {"min_replicas": lo, "max_replicas": hi}, "PATCH", info["id"], body)


def set_tags(resource_id: str, tags: dict[str, str], confirm: bool = False) -> dict:
    """WRITE ACTION. Add or update tags on any resource, resource group or subscription (existing other tags are
    kept). Requires confirm=true after the user explicitly agreed. Needs 'Tag Contributor' or a Contributor role."""
    require_write(confirm)
    if not tags or len(tags) > 50:
        raise ToolError("Pass 1-50 tags as {\"name\": \"value\"}")
    info = az.check_resource_id(resource_id)
    body = {"operation": "Merge", "properties": {"tags": {str(k): str(v) for k, v in tags.items()}}}
    res = az.request("PATCH", f"{info['id']}/providers/Microsoft.Resources/tags/default", api_version="2021-04-01", body=body)
    audit("set_tags", info["id"], {"tags": tags}, "ok")
    return {"target": info["id"], "tags_now": (res.get("properties") or {}).get("tags")}


def remove_tags(resource_id: str, keys: list[str], confirm: bool = False) -> dict:
    """WRITE ACTION. Remove tags (by name) from a resource, resource group or subscription. Requires confirm=true
    after the user explicitly agreed. Needs 'Tag Contributor' or a Contributor role."""
    require_write(confirm)
    info = az.check_resource_id(resource_id)
    path = f"{info['id']}/providers/Microsoft.Resources/tags/default"
    current = (az.request("GET", path, api_version="2021-04-01").get("properties") or {}).get("tags") or {}
    lower = {k.lower(): k for k in current}
    drop = {lower[k.lower()]: current[lower[k.lower()]] for k in keys if k.lower() in lower}
    if not drop:
        return {"target": info["id"], "removed": [], "note": "none of those tags exist"}
    res = az.request("PATCH", path, api_version="2021-04-01", body={"operation": "Delete", "properties": {"tags": drop}})
    audit("remove_tags", info["id"], {"keys": list(drop)}, "ok")
    return {"target": info["id"], "removed": list(drop), "tags_now": (res.get("properties") or {}).get("tags")}


def resource_action(resource_id: str, action: str, confirm: bool = False) -> dict:
    """WRITE ACTION. Generic: POST an action to any resource, e.g. 'restart', 'start', 'stop'. Only actions in
    the server's WRITE_ACTION_ALLOWLIST (default: start, stop, restart) are accepted - the resource type decides
    whether the action exists. Requires confirm=true after the user explicitly agreed."""
    require_write(confirm)
    act = action.strip()
    if act.lower() not in config.settings.action_allowlist:
        raise ToolError(f"Action '{act}' is not allowed. Allowed: {', '.join(config.settings.action_allowlist)}")
    if not act.replace("-", "").isalnum():
        raise ToolError("invalid action name")
    info = az.check_resource_id(resource_id)
    if not info["namespace"] or not info["name"]:
        raise ToolError("resource_action needs the ID of a single resource")
    return _do("resource_action", info, {"action": act}, "POST", f"{info['id']}/{act}")


for _f in (vm_power_action, restart_web_app, scale_container_app, set_tags, remove_tags, resource_action):
    _f.__doc__ = (_f.__doc__ or "") + _RBAC


def register(mcp) -> None:
    if not config.settings.allow_write:
        return  # the tools don't even exist unless an administrator enables them
    _reg(mcp, vm_power_action, write=True, destructive=True)
    _reg(mcp, restart_web_app, write=True, destructive=True)
    _reg(mcp, scale_container_app, write=True, destructive=False, idempotent=True)
    _reg(mcp, set_tags, write=True, idempotent=True)
    _reg(mcp, remove_tags, write=True, destructive=True, idempotent=True)
    _reg(mcp, resource_action, write=True, destructive=True)
