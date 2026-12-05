"""Thin, generic Azure Resource Manager (ARM) client.

Everything goes through `request()`: one authenticated HTTPS call to an Azure REST API.
Authentication is `DefaultAzureCredential` - the managed identity in Azure Container Apps,
or your `az login` when you run the server on your own machine. No keys or passwords.

Using the REST APIs directly (instead of one SDK package per service) is what makes the
tools work for *any* resource type: the right api-version is looked up from the resource
provider at runtime.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any
from urllib.parse import quote

import httpx

import config

log = logging.getLogger("azure")

ARM_SCOPE = "https://management.azure.com/.default"
LOGS_SCOPE = "https://api.loganalytics.io/.default"

_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_RESOURCE_ID = re.compile(rf"^/subscriptions/({_GUID})(/[^/?#%\\\s]+)*$", re.IGNORECASE)


class AzureError(Exception):
    """An Azure call failed. The message is safe to show to the user / model."""


# ------------------------------------------------------------------ credential
_cred = None
_cred_lock = threading.Lock()


def credential():
    """DefaultAzureCredential, using the user-assigned managed identity when AZURE_CLIENT_ID is set."""
    global _cred
    with _cred_lock:
        if _cred is None:
            from azure.identity import DefaultAzureCredential

            cid = config.settings.client_id
            _cred = DefaultAzureCredential(managed_identity_client_id=cid) if cid else DefaultAzureCredential()
        return _cred


def _token(scope: str) -> str:
    return credential().get_token(scope).token


# ------------------------------------------------------------------ HTTP
def _explain(status: int, body: Any) -> str:
    err = body.get("error", body) if isinstance(body, dict) else {}
    code = (err.get("code") if isinstance(err, dict) else None) or f"HTTP {status}"
    msg = (err.get("message") if isinstance(err, dict) else None) or (str(body)[:300] if body else "")
    hint = ""
    if status == 403 or code in ("AuthorizationFailed", "LinkedAuthorizationFailed", "InsufficientPermissions"):
        hint = (" -> The server's managed identity lacks an Azure role for this. Assign the needed role "
                "(e.g. Reader, Cost Management Reader, or a Contributor role for actions) at the right scope.")
    elif status == 404:
        hint = " -> Not found: check the resource ID / name, or that the identity can see that subscription."
    elif status == 429:
        hint = " -> Azure is throttling requests; try again in a minute."
    return f"{code}: {msg}{hint}".strip()


def request(method: str, path: str, *, api_version: str | None = None, params: dict | None = None,
            body: Any = None, scope: str = ARM_SCOPE, base: str | None = None, timeout: float = 60) -> Any:
    """Call an Azure REST API and return the parsed JSON (or {} for empty bodies).

    `path` is either a full https URL (e.g. a nextLink) or a path under the ARM endpoint.
    """
    url = path if path.startswith("https://") else (base or config.settings.arm_endpoint) + path
    q = dict(params or {})
    if api_version and "api-version=" not in url:
        q["api-version"] = api_version
    headers = {"Authorization": f"Bearer {_token(scope)}", "Content-Type": "application/json"}
    try:
        r = httpx.request(method, url, params=q or None, json=body, headers=headers, timeout=timeout)
    except httpx.HTTPError as e:
        raise AzureError(f"Network error calling Azure: {type(e).__name__}") from e
    try:
        data = r.json() if r.content else {}
    except ValueError:
        data = {"raw": r.text[:500]}
    if r.status_code >= 400:
        raise AzureError(_explain(r.status_code, data))
    if r.status_code == 202 and not data:
        data = {"status": "Accepted", "note": "Azure accepted the request; it completes asynchronously."}
    return data


def paged(path: str, *, api_version: str | None = None, params: dict | None = None, limit: int | None = None) -> list:
    """GET a list API and follow nextLink until `limit` items."""
    limit = limit or config.settings.max_rows
    items: list = []
    page = request("GET", path, api_version=api_version, params=params)
    while True:
        items.extend(page.get("value", []))
        nxt = page.get("nextLink")
        if len(items) >= limit or not nxt:
            return items[:limit]
        page = request("GET", nxt)


# ------------------------------------------------------------------ scope (which subscriptions)
_subs_cache: tuple[float, list[dict]] | None = None


def visible_subscriptions(refresh: bool = False) -> list[dict]:
    """Subscriptions the identity can see, filtered by AZURE_SUBSCRIPTION_IDS when that is set."""
    global _subs_cache
    if not refresh and _subs_cache and time.time() - _subs_cache[0] < 300:
        return _subs_cache[1]
    subs = paged("/subscriptions", api_version="2022-12-01", limit=500)
    allowed = config.settings.subscription_ids
    if allowed:
        subs = [s for s in subs if s.get("subscriptionId", "").lower() in allowed]
    _subs_cache = (time.time(), subs)
    return subs


def allowed_subscription_ids(requested: list[str] | None = None) -> list[str]:
    """The subscription IDs a tool may touch. `requested` must be a subset of what is allowed."""
    allowed_cfg = config.settings.subscription_ids
    if requested:
        req = [s.strip().lower() for s in requested if s and s.strip()]
        for s in req:
            if not re.fullmatch(_GUID, s):
                raise AzureError(f"'{s}' is not a subscription ID (GUID). Use list_subscriptions to find it.")
            if allowed_cfg and s not in allowed_cfg:
                raise AzureError(f"Subscription {s} is not in AZURE_SUBSCRIPTION_IDS for this server.")
        return req
    if allowed_cfg:
        return list(allowed_cfg)
    ids = [s["subscriptionId"].lower() for s in visible_subscriptions()]
    if not ids:
        raise AzureError("The managed identity cannot see any subscription. Assign it the Reader role "
                         "on a subscription or resource group (see README > Grant access).")
    return ids


def one_subscription(subscription_id: str | None) -> str:
    ids = allowed_subscription_ids([subscription_id] if subscription_id else None)
    if subscription_id or len(ids) == 1:
        return ids[0]
    raise AzureError("Several subscriptions are available - pass subscription_id (see list_subscriptions).")


def check_resource_id(resource_id: str) -> dict:
    """Validate a resource ID, make sure its subscription is allowed, and split it into parts."""
    rid = (resource_id or "").strip().rstrip("/")
    m = _RESOURCE_ID.match(rid)
    if not m or ".." in rid:
        raise AzureError("Expected a full Azure resource ID like "
                         "/subscriptions/<id>/resourceGroups/<rg>/providers/<Namespace>/<type>/<name>. "
                         "Use resource_graph_query to look it up.")
    sub = m.group(1).lower()
    if config.settings.subscription_ids and sub not in config.settings.subscription_ids:
        raise AzureError(f"Subscription {sub} is not in AZURE_SUBSCRIPTION_IDS for this server.")
    parts = rid.split("/")[1:]
    info: dict[str, Any] = {"id": rid, "subscription": sub, "resource_group": None, "namespace": None,
                            "type": None, "name": None}
    low = [p.lower() for p in parts]
    if len(parts) >= 4 and low[2] == "resourcegroups":
        info["resource_group"] = parts[3]
    if "providers" in low:
        i = low.index("providers")
        rest = parts[i + 1:]
        if len(rest) >= 3:
            info["namespace"] = rest[0]
            seg = rest[1:]
            types = [seg[k] for k in range(0, len(seg), 2)]
            info["type"] = "/".join(types)                 # e.g. "sites/slots"
            info["name"] = seg[-1] if len(seg) % 2 == 0 else None
    return info


def full_type(info: dict) -> str:
    return f"{info['namespace']}/{info['type']}" if info.get("namespace") else ""


# ------------------------------------------------------------------ api-version resolution
_api_cache: dict[tuple[str, str], dict[str, list[str]]] = {}


def api_version_for(resource_id: str) -> str:
    """Newest stable api-version for this resource type, read from its resource provider."""
    info = check_resource_id(resource_id)
    if not info["namespace"]:
        return "2021-04-01" if info["resource_group"] else "2022-12-01"   # resource group / subscription
    key = (info["subscription"], info["namespace"].lower())
    if key not in _api_cache:
        prov = request("GET", f"/subscriptions/{info['subscription']}/providers/{quote(info['namespace'])}",
                       api_version="2021-04-01")
        _api_cache[key] = {rt["resourceType"].lower(): rt.get("apiVersions", []) for rt in prov.get("resourceTypes", [])}
    versions = _api_cache[key].get(info["type"].lower())
    if not versions:
        raise AzureError(f"Unknown resource type {full_type(info)} (provider has no such type).")
    stable = sorted((v for v in versions if "preview" not in v.lower()), reverse=True)
    return stable[0] if stable else sorted(versions, reverse=True)[0]
