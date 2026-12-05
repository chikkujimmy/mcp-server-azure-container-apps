# Subscriptions and RBAC (least privilege)

Every Azure call the server makes runs as its **managed identity**. Azure RBAC on that identity is the real
boundary: the server can never do more than the identity's roles allow, whatever a prompt asks.
`ALLOW_WRITE_ACTIONS`, `confirm=true` and the action allow-list are guard rails on top, not a replacement.

## Which subscriptions?

- The server sees every subscription where the identity has at least one role.
- `AZURE_SUBSCRIPTION_IDS` (comma-separated) narrows that further - useful when the identity has access to more than you want exposed.
- Resource IDs outside the allowed subscriptions are refused before any Azure call.

## Roles per feature

| Feature / tool | Minimum role | Scope |
|---|---|---|
| `list_subscriptions`, `list_resource_groups`, `resource_graph_query`, `get_resource`, metrics, `activity_log`, `resource_health`, `advisor_recommendations` | **Reader** | subscription, or the resource groups you want visible |
| `cost_summary` | **Reader** or **Cost Management Reader** | subscription (cost by RG also works at RG scope) |
| `log_analytics_query` | **Log Analytics Reader** (or Reader) | the workspace |
| `vm_power_action` | **Virtual Machine Contributor** | the VMs' resource group |
| `restart_web_app` | **Website Contributor** | the web apps' resource group |
| `scale_container_app` | **Container Apps Contributor** | the container apps' resource group |
| `set_tags` / `remove_tags` | **Tag Contributor** | where you want tags managed |
| `resource_action` | a role that allows `<provider>/<type>/<action>/action` - e.g. Virtual Machine Contributor for VM `restart` | narrowest possible |
| OAuth sign-in storage (optional, entra mode) | **Storage Table Data Contributor** | the server's own storage account (the template does this) |

Avoid **Contributor** / **Owner** for the identity; if you must, scope it to one resource group.

**SQL tools** (optional) do not use Azure RBAC for the data: the managed identity needs a *database user* with read-only SQL permissions
(`db_datareader`, `VIEW DATABASE STATE`, ...). See [sql.md](sql.md).

## Assigning roles

Portal: scope (subscription / resource group / resource) → **Access control (IAM) → Add role assignment** → role →
*Managed identity* → pick the identity (system-assigned: *Container App* → `azmcp-mcp`) → **Review + assign**. Or from the Container App: **Identity → System assigned → Azure role assignments**.

Cloud Shell:

```bash
# system-assigned identity (portal guide):
PRINCIPAL_ID=$(az containerapp show -g rg-azure-mcp -n azmcp-mcp --query identity.principalId -o tsv)
# user-assigned identity (Deploy button / Cloud Shell script) instead:
# PRINCIPAL_ID=$(az identity show -g rg-azure-mcp -n azmcp-mcp-identity --query principalId -o tsv)

# Reader on the current subscription
az role assignment create --assignee-object-id "$PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role Reader --scope "/subscriptions/$(az account show --query id -o tsv)"

# Reader on one resource group only
az role assignment create --assignee-object-id "$PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role Reader --scope "$(az group show -n my-rg --query id -o tsv)"

# Write example: restart/start/stop VMs in one resource group
az role assignment create --assignee-object-id "$PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role "Virtual Machine Contributor" --scope "$(az group show -n my-vm-rg --query id -o tsv)"
```

You need **Owner**, **User Access Administrator** or **Role Based Access Control Administrator** on the scope to assign roles.
New assignments can take a few minutes to take effect.

## Write actions

Off unless `ALLOW_WRITE_ACTIONS=true` - the write tools are not even registered, so a client can't see them.
When on:

- every write tool requires `confirm=true` (clients like Claude also show their own approval prompt, as the tools are marked destructive);
- `resource_action` only allows actions in `WRITE_ACTION_ALLOWLIST` (default `start,stop,restart`);
- every write is logged as a JSON audit line (`event: write_action`, `at`, `caller`, `tool`, `target`, `params`, `outcome`) - see **Monitoring → Log stream**, or query
  `ContainerAppConsoleLogs_CL | where Log_s has 'write_action'` in the environment's Log Analytics workspace.
