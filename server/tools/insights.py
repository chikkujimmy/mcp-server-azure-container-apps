"""What should I do and what does it cost: Azure Advisor and Cost Management."""
from __future__ import annotations

import azure_client as az
from safety import register as _reg

_CATEGORIES = {"cost", "security", "reliability", "operationalexcellence", "performance", "highavailability"}
_GROUP_BY = {"resourcegroupname": "ResourceGroupName", "servicename": "ServiceName", "resourceid": "ResourceId",
             "resourcetype": "ResourceType", "resourcelocation": "ResourceLocation", "metercategory": "MeterCategory"}
_TIMEFRAMES = {"monthtodate": "MonthToDate", "billingmonthtodate": "BillingMonthToDate",
               "thelastmonth": "TheLastMonth", "weektodate": "WeekToDate"}


def advisor_recommendations(subscription_id: str | None = None, category: str | None = None,
                            max_items: int = 50) -> list[dict]:
    """Azure Advisor recommendations (Cost, Security, Reliability, OperationalExcellence, Performance) for the
    allowed subscriptions, highest impact first."""
    params = {}
    if category:
        if category.replace(" ", "").lower() not in _CATEGORIES:
            raise ValueError("category must be Cost, Security, Reliability, OperationalExcellence or Performance")
        params["$filter"] = f"Category eq '{category.replace(' ', '')}'"
    out = []
    for sub in az.allowed_subscription_ids([subscription_id] if subscription_id else None):
        for r in az.paged(f"/subscriptions/{sub}/providers/Microsoft.Advisor/recommendations",
                          api_version="2023-01-01", params=params):
            p = r.get("properties") or {}
            out.append({"category": p.get("category"), "impact": p.get("impact"),
                        "problem": (p.get("shortDescription") or {}).get("problem"),
                        "solution": (p.get("shortDescription") or {}).get("solution"),
                        "resource_id": (p.get("resourceMetadata") or {}).get("resourceId"),
                        "subscription_id": sub})
    rank = {"High": 0, "Medium": 1, "Low": 2}
    out.sort(key=lambda x: rank.get(x.get("impact") or "", 3))
    return out[:max(1, min(int(max_items), 500))]


def cost_summary(subscription_id: str | None = None, group_by: str = "ResourceGroupName",
                 timeframe: str = "MonthToDate", top: int = 20) -> dict:
    """Actual cost from Azure Cost Management, grouped by ResourceGroupName (default), ServiceName, ResourceId,
    ResourceType, ResourceLocation or MeterCategory. timeframe: MonthToDate (default), BillingMonthToDate,
    TheLastMonth, WeekToDate. Needs the 'Cost Management Reader' role. Cost data lags up to ~24 hours."""
    g = _GROUP_BY.get(group_by.replace(" ", "").lower())
    tf = _TIMEFRAMES.get(timeframe.replace(" ", "").lower())
    if not g:
        raise ValueError("group_by must be one of: " + ", ".join(_GROUP_BY.values()))
    if not tf:
        raise ValueError("timeframe must be one of: " + ", ".join(_TIMEFRAMES.values()))
    sub = az.one_subscription(subscription_id)
    body = {"type": "ActualCost", "timeframe": tf, "dataset": {
        "granularity": "None", "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
        "grouping": [{"type": "Dimension", "name": g}]}}
    res = az.request("POST", f"/subscriptions/{sub}/providers/Microsoft.CostManagement/query",
                     api_version="2023-11-01", body=body)
    props = res.get("properties") or {}
    cols = [c["name"] for c in props.get("columns", [])]
    rows = [dict(zip(cols, r)) for r in props.get("rows", [])]
    cost_col = next((c for c in cols if c.lower() in ("cost", "totalcost", "pretaxcost")), cols[0] if cols else "Cost")
    rows.sort(key=lambda r: float(r.get(cost_col) or 0), reverse=True)
    currency = rows[0].get("Currency") if rows else None
    total = round(sum(float(r.get(cost_col) or 0) for r in rows), 2)
    items = [{"name": r.get(g) or "(none)", "cost": round(float(r.get(cost_col) or 0), 2)} for r in rows]
    return {"subscription_id": sub, "timeframe": tf, "group_by": g, "currency": currency, "total": total,
            "items": items[:max(1, min(int(top), 200))]}


def register(mcp) -> None:
    for fn in (advisor_recommendations, cost_summary):
        _reg(mcp, fn)
