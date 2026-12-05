# Adding tools

Every module in this folder (not starting with `_`) that defines `register(mcp)` is loaded at start-up.
Skip modules with `DISABLED_TOOL_MODULES=name1,name2`.

```python
# server/tools/storage_extras.py
"""Extra storage tools."""
import azure_client as az
from safety import register as _reg


def list_storage_accounts_without_https_only(subscription_id: str | None = None) -> list[dict]:
    """List storage accounts that allow plain HTTP."""   # the docstring is what the model reads - be specific
    subs = az.allowed_subscription_ids([subscription_id] if subscription_id else None)
    body = {"subscriptions": subs, "query": "resources | where type =~ 'microsoft.storage/storageaccounts' "
            "| where properties.supportsHttpsTrafficOnly == false | project id, name, resourceGroup"}
    return az.request("POST", "/providers/Microsoft.ResourceGraph/resources", api_version="2022-10-01",
                      body=body).get("data", [])


def register(mcp):
    _reg(mcp, list_storage_accounts_without_https_only)
```

Helpers you can use:

| Helper | Purpose |
|---|---|
| `azure_client.request(method, path, api_version=..., params=..., body=...)` | ARM REST call as the managed identity, friendly errors |
| `azure_client.paged(path, api_version=...)` | follows `nextLink` |
| `azure_client.allowed_subscription_ids(requested)` | honours `AZURE_SUBSCRIPTION_IDS` |
| `azure_client.check_resource_id(id)` | validates a resource ID and its subscription; returns its parts |
| `azure_client.api_version_for(id)` | newest stable API version for that resource type |
| `safety.register(mcp, fn, write=..., destructive=..., idempotent=...)` | registers with MCP annotations and error handling |
| `safety.require_write(confirm)` / `safety.audit(...)` | **every** write tool: check the flag + confirm, then audit |

Write tools: register them only `if config.settings.allow_write`, call `require_write(confirm)` first, and
`audit(...)` the result - see `actions.py`. Add tests with the `fake_azure` fixture in `tests/conftest.py`.
