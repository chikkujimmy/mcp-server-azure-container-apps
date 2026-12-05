"""Find things: subscriptions, resource groups, any resource (Azure Resource Graph), one resource's full JSON."""
from __future__ import annotations

from typing import Any

import azure_client as az
from safety import register as _reg


def list_subscriptions() -> list[dict]:
    """List the Azure subscriptions this server can access (its managed identity's view, filtered by
    AZURE_SUBSCRIPTION_IDS if the administrator set it). Start here when you need a subscription ID."""
    return [{"subscription_id": s.get("subscriptionId"), "name": s.get("displayName"), "state": s.get("state"),
             "tenant_id": s.get("tenantId")} for s in az.visible_subscriptions(refresh=True)]


def list_resource_groups(subscription_id: str | None = None) -> list[dict]:
    """List resource groups (name, location, tags). Without subscription_id: all allowed subscriptions."""
    out = []
    for sub in az.allowed_subscription_ids([subscription_id] if subscription_id else None):
        for rg in az.paged(f"/subscriptions/{sub}/resourcegroups", api_version="2021-04-01"):
            out.append({"subscription_id": sub, "name": rg.get("name"), "location": rg.get("location"),
                        "tags": rg.get("tags") or {}, "state": (rg.get("properties") or {}).get("provisioningState")})
    return out


def resource_graph_query(query: str, subscription_ids: list[str] | None = None, top: int = 100) -> dict:
    """Run a KQL query on Azure Resource Graph across the allowed subscriptions - the fastest way to find
    and summarize resources of ANY type. Read-only by design.

    Useful tables: resources, resourcecontainers (subscriptions/resource groups), advisorresources,
    healthresources, policyresources, securityresources.
    Examples:
      resources | summarize count() by type | order by count_ desc
      resources | where type =~ 'microsoft.web/sites' | project name, resourceGroup, location, properties.state
      resources | where type =~ 'microsoft.compute/virtualmachines'
        | extend power = tostring(properties.extended.instanceView.powerState.code) | project name, resourceGroup, power
      resources | where tags.environment =~ 'prod' | project id, name, type
      resourcecontainers | where type =~ 'microsoft.resources/subscriptions/resourcegroups' | project name, location, tags
    Always `project` only the columns you need. `top` caps the rows returned (max 1000).
    """
    if not query or not query.strip():
        raise ValueError("query is empty")
    subs = az.allowed_subscription_ids(subscription_ids)
    top = max(1, min(int(top), 1000))
    body: dict[str, Any] = {"subscriptions": subs, "query": query,
                            "options": {"$top": min(top, 1000), "resultFormat": "objectArray"}}
    rows: list = []
    total = None
    while True:
        res = az.request("POST", "/providers/Microsoft.ResourceGraph/resources", api_version="2022-10-01", body=body)
        rows.extend(res.get("data") or [])
        total = res.get("totalRecords", total)
        skip = res.get("$skipToken")
        if not skip or len(rows) >= top:
            break
        body["options"]["$skipToken"] = skip
    return {"rows": rows[:top], "returned": min(len(rows), top), "total_records": total,
            "truncated": bool(total and total > top), "subscriptions_searched": len(subs)}


def get_resource(resource_id: str, api_version: str | None = None) -> dict:
    """Get the full JSON (properties, sku, tags, identity...) of ANY Azure resource by its resource ID.
    The api-version is resolved automatically from the resource provider unless you pass one.
    Works for resource groups and subscriptions too. Find IDs with resource_graph_query."""
    info = az.check_resource_id(resource_id)
    ver = api_version or az.api_version_for(info["id"])
    data = az.request("GET", info["id"], api_version=ver)
    if isinstance(data, dict):
        data.setdefault("_apiVersion", ver)
    return data


def register(mcp) -> None:
    for fn in (list_subscriptions, list_resource_groups, resource_graph_query, get_resource):
        _reg(mcp, fn)

