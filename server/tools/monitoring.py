"""How is it doing: metrics, activity log (who changed what), resource health, Log Analytics."""
from __future__ import annotations

import datetime as dt
import statistics

import azure_client as az
import config
from safety import register as _reg

_AGGS = {"average", "minimum", "maximum", "total", "count"}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def list_metric_definitions(resource_id: str) -> list[dict]:
    """List the metrics a resource supports (name, unit, aggregations, dimensions). Call this first when you
    don't know the exact metric names for get_metrics - every resource type has different ones."""
    info = az.check_resource_id(resource_id)
    res = az.request("GET", f"{info['id']}/providers/Microsoft.Insights/metricDefinitions", api_version="2018-01-01")
    return [{"name": d["name"]["value"], "display_name": d["name"].get("localizedValue"), "unit": d.get("unit"),
             "default_aggregation": d.get("primaryAggregationType"),
             "aggregations": d.get("supportedAggregationTypes"),
             "dimensions": [x.get("value") for x in d.get("dimensions") or []]} for d in res.get("value", [])]


def get_metrics(resource_id: str, metric_names: list[str], hours: int = 24, interval: str = "PT1H",
                aggregation: str = "Average") -> list[dict]:
    """Azure Monitor metrics for ANY resource (e.g. 'Percentage CPU' for a VM, 'CpuTime'/'Requests'/'Http5xx'
    for an App Service, 'UsageNanoCores'/'Requests' for a Container App). Use list_metric_definitions to find
    names. hours: look-back window (max 720). interval: ISO-8601 grain like PT5M, PT1H, P1D.
    aggregation: Average, Minimum, Maximum, Total or Count. Returns the points plus min/max/avg."""
    info = az.check_resource_id(resource_id)
    if not metric_names:
        raise ValueError("Pass metric_names - call list_metric_definitions to see what this resource offers.")
    agg = aggregation.strip().lower()
    if agg not in _AGGS:
        raise ValueError("aggregation must be one of Average, Minimum, Maximum, Total, Count")
    hours = max(1, min(int(hours), 720))
    end = _now()
    start = end - dt.timedelta(hours=hours)
    res = az.request("GET", f"{info['id']}/providers/Microsoft.Insights/metrics", api_version="2018-01-01", params={
        "metricnames": ",".join(metric_names), "timespan": f"{start.isoformat()}/{end.isoformat()}",
        "interval": interval, "aggregation": agg.capitalize()})
    out = []
    for m in res.get("value", []):
        points = []
        for ts in m.get("timeseries", []):
            for p in ts.get("data", []):
                if p.get(agg) is not None:
                    points.append({"time": p["timeStamp"], "value": p[agg]})
        vals = [p["value"] for p in points]
        out.append({"metric": m["name"]["value"], "unit": m.get("unit"), "aggregation": agg.capitalize(),
                    "summary": {"min": min(vals), "max": max(vals), "avg": round(statistics.fmean(vals), 4),
                                "points": len(vals)} if vals else {"points": 0},
                    "points": points[-200:]})
    return out


def activity_log(subscription_id: str | None = None, resource_group: str | None = None,
                 resource_id: str | None = None, hours: int = 24, writes_only: bool = True,
                 max_events: int = 50) -> list[dict]:
    """Azure Activity Log: WHO did WHAT to which resource and WHEN (create, update, delete, restart, role
    changes...). Filter by resource_group or resource_id. writes_only=True hides read/list noise.
    hours: look-back (max 2160 = 90 days, the Activity Log retention)."""
    hours = max(1, min(int(hours), 2160))
    since = (_now() - dt.timedelta(hours=hours)).isoformat()
    if resource_id:
        info = az.check_resource_id(resource_id)
        subs, flt = [info["subscription"]], f"eventTimestamp ge '{since}' and resourceUri eq '{info['id']}'"
    else:
        subs = az.allowed_subscription_ids([subscription_id] if subscription_id else None)
        flt = f"eventTimestamp ge '{since}'"
        if resource_group:
            if "'" in resource_group:
                raise ValueError("invalid resource group name")
            flt += f" and resourceGroupName eq '{resource_group}'"
    events: list[dict] = []
    for sub in subs:
        raw = az.paged(f"/subscriptions/{sub}/providers/Microsoft.Insights/eventtypes/management/values",
                       api_version="2015-04-01", params={"$filter": flt}, limit=max(max_events * 4, 100))
        for e in raw:
            op = (e.get("operationName") or {}).get("value", "")
            if writes_only and op.lower().endswith(("/read", "/list")):
                continue
            events.append({"time": e.get("eventTimestamp"), "caller": e.get("caller"),
                           "operation": (e.get("operationName") or {}).get("localizedValue") or op,
                           "status": (e.get("status") or {}).get("value"), "level": e.get("level"),
                           "resource_group": e.get("resourceGroupName"), "resource_id": e.get("resourceId"),
                           "subscription_id": sub})
    events.sort(key=lambda x: x.get("time") or "", reverse=True)
    return events[:max(1, min(int(max_events), 500))]


def resource_health(resource_id: str | None = None, subscription_id: str | None = None,
                    resource_group: str | None = None) -> list[dict]:
    """Azure Resource Health: is a resource Available, Degraded or Unavailable, and why. Give a resource_id for
    one resource, or a resource_group / subscription for all resources in it."""
    if resource_id:
        info = az.check_resource_id(resource_id)
        items = [az.request("GET", f"{info['id']}/providers/Microsoft.ResourceHealth/availabilityStatuses/current",
                            api_version="2022-10-01")]
    else:
        sub = az.one_subscription(subscription_id)
        scope = f"/subscriptions/{sub}" + (f"/resourceGroups/{resource_group}" if resource_group else "")
        items = az.paged(f"{scope}/providers/Microsoft.ResourceHealth/availabilityStatuses", api_version="2022-10-01")
    out = []
    for s in items:
        p = s.get("properties") or {}
        rid = (s.get("id") or "").split("/providers/Microsoft.ResourceHealth")[0]
        out.append({"resource_id": rid, "state": p.get("availabilityState"), "summary": p.get("summary"),
                    "reason": p.get("reasonType"), "since": p.get("occuredTime") or p.get("occurredTime")})
    return out


def log_analytics_query(query: str, hours: int = 24) -> dict:
    """Run a KQL query on the Log Analytics workspace configured for this server (LOG_ANALYTICS_WORKSPACE_ID):
    application logs, container logs, diagnostics. Example:
      ContainerAppConsoleLogs_CL | where TimeGenerated > ago(1h) | project TimeGenerated, ContainerAppName_s, Log_s | take 50
    hours: time range (max 720). Read-only."""
    if not query.strip():
        raise ValueError("query is empty")
    ws = config.settings.log_analytics_workspace_id
    hours = max(1, min(int(hours), 720))
    res = az.request("POST", f"/v1/workspaces/{ws}/query", base="https://api.loganalytics.io",
                     scope=az.LOGS_SCOPE, body={"query": query, "timespan": f"PT{hours}H"})
    tables = []
    for t in res.get("tables", []):
        cols = [c["name"] for c in t.get("columns", [])]
        rows = [dict(zip(cols, r)) for r in t.get("rows", [])[:config.settings.max_rows]]
        tables.append({"name": t.get("name"), "rows": rows, "row_count": len(t.get("rows", []))})
    return {"tables": tables}


def register(mcp) -> None:
    for fn in (list_metric_definitions, get_metrics, activity_log, resource_health):
        _reg(mcp, fn)
    if config.settings.log_analytics_workspace_id:
        _reg(mcp, log_analytics_query)
