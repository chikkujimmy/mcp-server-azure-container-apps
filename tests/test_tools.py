"""Read tools against a mocked Azure (no network, no credentials)."""
import asyncio
import json

import pytest
from conftest import SUB_A, SUB_B

RG = f"/subscriptions/{SUB_A}/resourceGroups/rg1"
WEBAPP = f"{RG}/providers/Microsoft.Web/sites/app1"


def call(mcp, tool, **args):
    from fastmcp import Client

    async def go():
        async with Client(mcp) as c:
            r = await c.call_tool(tool, args, raise_on_error=False)
            text = r.content[0].text if r.content else ""
            return r.is_error, (json.loads(text) if text[:1] in "[{" else text)
    return asyncio.run(go())


def server():
    import app
    return app.create_server()


def test_read_tools_listed_and_annotated(env, fake_azure):
    from fastmcp import Client

    async def go():
        async with Client(server()) as c:
            return await c.list_tools()
    tools = {t.name: t for t in asyncio.run(go())}
    assert set(tools) == {"list_subscriptions", "list_resource_groups", "resource_graph_query", "get_resource",
                          "list_metric_definitions", "get_metrics", "activity_log", "resource_health",
                          "advisor_recommendations", "cost_summary"}
    assert all(t.annotations.read_only_hint for t in tools.values())


def test_log_analytics_tool_only_when_configured(env, fake_azure):
    env(LOG_ANALYTICS_WORKSPACE_ID="00000000-0000-0000-0000-000000000abc")
    names = {t.name for t in asyncio.run(server().list_tools())}
    assert "log_analytics_query" in names


def test_list_subscriptions_respects_allow_list(env, fake_azure):
    env(AZURE_SUBSCRIPTION_IDS=SUB_B)
    err, data = call(server(), "list_subscriptions")
    assert not err and [s["subscription_id"] for s in data] == [SUB_B]


def test_resource_outside_allowed_subscriptions_is_refused(env, fake_azure):
    env(AZURE_SUBSCRIPTION_IDS=SUB_B)
    err, msg = call(server(), "get_resource", resource_id=WEBAPP)
    assert err and "not in AZURE_SUBSCRIPTION_IDS" in msg
    assert fake_azure.calls == []


@pytest.mark.parametrize("bad", ["not-an-id", f"{RG}/../x", f"{WEBAPP}?api-version=1", "/subscriptions/abc/x"])
def test_bad_resource_ids_rejected(env, fake_azure, bad):
    err, msg = call(server(), "get_resource", resource_id=bad)
    assert err and "Expected a full Azure resource ID" in msg


def test_get_resource_resolves_newest_stable_api_version(env, fake_azure):
    fake_azure.on("GET", r"/providers/Microsoft\.Web$", {"resourceTypes": [
        {"resourceType": "sites", "apiVersions": ["2024-11-01-preview", "2024-04-01", "2023-12-01"]},
        {"resourceType": "sites/slots", "apiVersions": ["2022-09-01"]}]})
    fake_azure.on("GET", r"/sites/app1$", {"id": WEBAPP, "name": "app1", "properties": {"state": "Running"}})
    err, data = call(server(), "get_resource", resource_id=WEBAPP)
    assert not err and data["_apiVersion"] == "2024-04-01"
    assert fake_azure.calls[-1]["api_version"] == "2024-04-01"
    err, _ = call(server(), "get_resource", resource_id=WEBAPP + "/slots/staging")  # nested type
    assert any(c.get("api_version") == "2022-09-01" for c in fake_azure.calls)


def test_resource_graph_scoped_and_paged(env, fake_azure):
    env(AZURE_SUBSCRIPTION_IDS=f"{SUB_A},{SUB_B}")
    pages = iter([{"data": [{"name": "a"}], "totalRecords": 2, "$skipToken": "t1"},
                  {"data": [{"name": "b"}], "totalRecords": 2}])
    fake_azure.on("POST", "Microsoft.ResourceGraph", lambda *a, **k: next(pages))
    err, data = call(server(), "resource_graph_query", query="resources | project name")
    assert not err and [r["name"] for r in data["rows"]] == ["a", "b"]
    body = fake_azure.calls[0]["body"]
    assert body["subscriptions"] == [SUB_A, SUB_B]
    err, msg = call(server(), "resource_graph_query", query="resources", subscription_ids=["33333333-3333-3333-3333-333333333333"])
    assert err and "not in AZURE_SUBSCRIPTION_IDS" in msg


def test_metrics_summary(env, fake_azure):
    fake_azure.on("GET", "Microsoft.Insights/metrics", {"value": [{"name": {"value": "CpuTime"}, "unit": "Seconds",
        "timeseries": [{"data": [{"timeStamp": "t1", "average": 1.0}, {"timeStamp": "t2", "average": 3.0}, {"timeStamp": "t3"}]}]}]})
    err, data = call(server(), "get_metrics", resource_id=WEBAPP, metric_names=["CpuTime"], hours=24)
    assert not err and data[0]["summary"] == {"min": 1.0, "max": 3.0, "avg": 2.0, "points": 2}
    assert fake_azure.calls[-1]["params"]["metricnames"] == "CpuTime"


def test_activity_log_filters_and_hides_reads(env, fake_azure):
    env(AZURE_SUBSCRIPTION_IDS=SUB_A)
    fake_azure.on("GET", "eventtypes/management/values", {"value": [
        {"eventTimestamp": "2026-01-02T00:00:00Z", "caller": "alice@example.com",
         "operationName": {"value": "Microsoft.Web/sites/delete", "localizedValue": "Delete Web App"},
         "status": {"value": "Succeeded"}, "resourceGroupName": "rg1", "resourceId": WEBAPP},
        {"eventTimestamp": "2026-01-02T01:00:00Z", "caller": "bob",
         "operationName": {"value": "Microsoft.Web/sites/read"}}]})
    err, data = call(server(), "activity_log", resource_group="rg1", hours=24)
    assert not err and len(data) == 1 and data[0]["caller"] == "alice@example.com"
    assert "resourceGroupName eq 'rg1'" in fake_azure.calls[-1]["params"]["$filter"]
    err, msg = call(server(), "activity_log", resource_group="x' or 1 eq 1")
    assert err


def test_cost_summary_sorted(env, fake_azure):
    env(AZURE_SUBSCRIPTION_IDS=SUB_A)
    fake_azure.on("POST", "CostManagement/query", {"properties": {
        "columns": [{"name": "Cost"}, {"name": "ResourceGroupName"}, {"name": "Currency"}],
        "rows": [[1.5, "rg-small", "USD"], [10.25, "rg-big", "USD"]]}})
    err, data = call(server(), "cost_summary", group_by="ResourceGroupName")
    assert not err and data["items"][0] == {"name": "rg-big", "cost": 10.25} and data["total"] == 11.75
    assert data["currency"] == "USD"
    err, msg = call(server(), "cost_summary", group_by="Nope")
    assert err


def test_multiple_subscriptions_need_explicit_choice_for_cost(env, fake_azure):
    err, msg = call(server(), "cost_summary")
    assert err and "pass subscription_id" in msg


def test_azure_errors_become_friendly_messages(env, fake_azure):
    import azure_client
    fake_azure.on("GET", r"/providers/Microsoft\.Web$", azure_client.AzureError(azure_client._explain(
        403, {"error": {"code": "AuthorizationFailed", "message": "no access"}})))
    err, msg = call(server(), "get_resource", resource_id=WEBAPP)
    assert err and "AuthorizationFailed" in msg and "role" in msg


def test_custom_tool_module_is_auto_loaded(env, fake_azure, tmp_path):
    import tools
    p = tools.__path__[0] + "/zz_test_custom.py"
    open(p, "w").write("def hello() -> str:\n    'Say hi.'\n    return 'hi'\n\n"
                       "def register(mcp):\n    from safety import register as r\n    r(mcp, hello)\n")
    try:
        err, data = call(server(), "hello")
        assert not err and data == "hi"
    finally:
        import os
        os.remove(p)
