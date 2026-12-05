# Trial run: SQL troubleshooting on a cheap serverless Azure SQL Database

A step-by-step test of the [SQL tools](sql.md) on your own Azure subscription, with the smallest, cheapest setup:
a **serverless** Azure SQL Database that **pauses itself** when idle, loaded with Microsoft's **AdventureWorksLT** sample.
About 30 minutes. Everything is deleted again in the last step.

Prerequisites
- The MCP server is already deployed on Azure Container Apps with Entra sign-in and connected to Claude (see the [README](../README.md#quick-deploy)).
- Names used below match the [portal guide](deploy-portal.md): resource group `rg-azure-mcp`, Container App `azmcp-mcp` with a
  **system-assigned** identity - so the database user is also called `azmcp-mcp`. If you deployed with the Deploy button or the
  Cloud Shell script (user-assigned identity), use the identity's name instead (`azmcp-mcp-identity`). Substitute your names.
- You can sign in to Azure with the account that will become the SQL server's Microsoft Entra admin.
- Commands: **Bash** blocks are for [Azure Cloud Shell](https://shell.azure.com) (nothing to install). **PowerShell** blocks are for your laptop with the
  [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli) installed (`az login` first). The portal works for everything too.

> Placeholders look like `<this>`. Never paste subscription or tenant IDs into chats or screenshots you share.

## 0. Update the server to the version with the SQL tools

1. Push the new code to GitHub (see the update instructions you were given); wait until the **test-and-publish** workflow is green.
2. Container App → **Application → Revisions and replicas → Create new revision** → container → *Edit* → keep the image
   `ghcr.io/chikkujimmy/mcp-server-azure-container-apps:latest` → **Save → Create**. This pulls the new image into a new revision.
   (Or in step 4 below, which creates a revision anyway.)
3. **Monitoring → Log stream** shows the start-up line; the SQL tools only appear once `SQL_TARGETS` is set (step 4).

## 1. Create the SQL server and a serverless database

### Portal

1. Search **SQL databases → Create**.
2. **Basics**: your subscription; resource group `rg-azure-mcp` (or a new `rg-sql-trial` - easier to delete later); database name `AdventureWorksLT`.
3. **Server → Create new**: a unique server name (e.g. `sqltrial` + random digits), location near your Container App,
   **Authentication method: Use Microsoft Entra-only authentication**, then **Set admin** → pick **your account** → **Select** → **OK**.
4. **Want to use SQL elastic pool?** No. **Workload environment:** Development.
5. **Compute + storage → Configure database**: *Service tier* **General Purpose (scalable compute and storage options)**,
   *Compute tier* **Serverless**, **Max vCores 1**, **Min vCores 0.5**, **Auto-pause delay 1 hour** (or the shortest offered), data max size 1-2 GB → **Apply**.
   If the portal offers **Apply free offer** (Azure SQL Database free offer: 100,000 vCore-seconds and 32 GB per month, auto-pauses after 15 minutes of inactivity),
   use it and choose **Auto-pause the database until next month** when the free limit is reached - then it cannot cost anything.
6. **Backup storage redundancy: Locally-redundant.**
7. **Networking** tab: *Connectivity method* **Public endpoint**; **Allow Azure services and resources to access this server: Yes**; **Add current client IP address: Yes**.
8. **Additional settings** tab: **Use existing data → Sample** (AdventureWorksLT). → **Review + create → Create** (a few minutes).

Labels move around; if something differs, look for the nearest equivalent.

### Bash (Cloud Shell)

```bash
RG=rg-azure-mcp                 # or a new group: az group create -n rg-sql-trial -l eastus
LOC=eastus                      # same region as your Container App
SERVER=sqltrial$RANDOM$RANDOM   # must be globally unique, lowercase letters/digits
ME_NAME=$(az ad signed-in-user show --query userPrincipalName -o tsv)
ME_OID=$(az ad signed-in-user show --query id -o tsv)

# SQL server, Microsoft Entra-only authentication, you as admin (no SQL password anywhere)
az sql server create -g $RG -n $SERVER -l $LOC \
  --enable-ad-only-auth --external-admin-principal-type User \
  --external-admin-name "$ME_NAME" --external-admin-sid "$ME_OID"

# Serverless database with the sample data, auto-pause, locally-redundant backups
az sql db create -g $RG -s $SERVER -n AdventureWorksLT --sample-name AdventureWorksLT \
  -e GeneralPurpose -f Gen5 -c 1 --compute-model Serverless --min-capacity 0.5 --auto-pause-delay 60 \
  --backup-storage-redundancy Local
#   Free-offer variant (one per subscription; replaces the sizing flags above; check `az sql db create --help`):
#   az sql db create -g $RG -s $SERVER -n AdventureWorksLT --sample-name AdventureWorksLT -e GeneralPurpose -f Gen5 -c 2 \
#     --compute-model Serverless --use-free-limit --free-limit-exhaustion-behavior AutoPause --backup-storage-redundancy Local

# Firewall: Azure services (so the Container App can connect) + your own IP (for the portal Query editor)
az sql server firewall-rule create -g $RG -s $SERVER -n AllowAzureServices --start-ip-address 0.0.0.0 --end-ip-address 0.0.0.0
MYIP=$(curl -s https://api.ipify.org)
az sql server firewall-rule create -g $RG -s $SERVER -n my-ip --start-ip-address $MYIP --end-ip-address $MYIP

echo "Server host name: $SERVER.database.windows.net"
```

A personal Microsoft account shows up as a guest user; if `--external-admin-name` is rejected, use the **portal** steps above (**Set admin** searches your directory).

### PowerShell (laptop)

```powershell
$RG     = "rg-azure-mcp"
$LOC    = "eastus"
$SERVER = "sqltrial" + (Get-Random -Minimum 10000 -Maximum 99999)
$MeName = az ad signed-in-user show --query userPrincipalName -o tsv
$MeOid  = az ad signed-in-user show --query id -o tsv

az sql server create -g $RG -n $SERVER -l $LOC `
  --enable-ad-only-auth --external-admin-principal-type User `
  --external-admin-name $MeName --external-admin-sid $MeOid

az sql db create -g $RG -s $SERVER -n AdventureWorksLT --sample-name AdventureWorksLT `
  -e GeneralPurpose -f Gen5 -c 1 --compute-model Serverless --min-capacity 0.5 --auto-pause-delay 60 `
  --backup-storage-redundancy Local

az sql server firewall-rule create -g $RG -s $SERVER -n AllowAzureServices --start-ip-address 0.0.0.0 --end-ip-address 0.0.0.0
$MyIp = (Invoke-RestMethod https://api.ipify.org)
az sql server firewall-rule create -g $RG -s $SERVER -n my-ip --start-ip-address $MyIp --end-ip-address $MyIp

"Server host name: $SERVER.database.windows.net"
```

(The sample database is created from Microsoft's AdventureWorksLT sample - a few hundred products and customers across about a dozen tables.)

## 2. Create the database user for the managed identity

1. Portal: your database → **Query editor (preview)** → sign in with **Microsoft Entra authentication** (your admin account).
   If it says your IP is blocked, use the link it offers to add the IP (or run the firewall command above). The first connection can take up to a minute while the serverless database wakes up.
2. Run (the name is the Container App's name for a system-assigned identity; for a user-assigned identity use its name, e.g. `azmcp-mcp-identity`):

```sql
CREATE USER [azmcp-mcp] FROM EXTERNAL PROVIDER;
ALTER ROLE db_datareader ADD MEMBER [azmcp-mcp];
GRANT VIEW DATABASE STATE TO [azmcp-mcp];
```

3. Check: `SELECT name, type_desc FROM sys.database_principals WHERE name = 'azmcp-mcp';` returns one row (`EXTERNAL_USER`).

No SQL password exists anywhere in this setup: the Container App gets short-lived Entra tokens through its managed identity.

## 3. Tell the Container App about the database

The target format is `name=host/database`. Here the target is called `trial`.

### Portal

Container App → **Application → Revisions and replicas → Create new revision** → container → *Edit* → **Environment variables → Add**:

| Name | Source | Value |
|---|---|---|
| `SQL_TARGETS` | Manual entry | `trial=<server>.database.windows.net/AdventureWorksLT` |

(System-assigned identity: no `AZURE_CLIENT_ID` needed. User-assigned: `AZURE_CLIENT_ID` must be its client ID - the Deploy button / script set it.) **Save → Create**.
The log stream should now show `SQL tools enabled for targets: trial`.

### Bash (Cloud Shell)

```bash
az containerapp update -g rg-azure-mcp -n azmcp-mcp \
  --image ghcr.io/chikkujimmy/mcp-server-azure-container-apps:latest \
  --set-env-vars "SQL_TARGETS=trial=$SERVER.database.windows.net/AdventureWorksLT"
```

### PowerShell (laptop)

```powershell
az containerapp update -g rg-azure-mcp -n azmcp-mcp `
  --image ghcr.io/chikkujimmy/mcp-server-azure-container-apps:latest `
  --set-env-vars "SQL_TARGETS=trial=$SERVER.database.windows.net/AdventureWorksLT"
```

(The simple format avoids quotes-inside-quotes, which is the usual PowerShell pain with JSON. If `az containerapp` asks to install its extension, say yes.)

## 4. Reconnect Claude

Claude → **Settings → Connectors** → your Azure connector → **Disconnect**, then **Connect** again (or remove and re-add it), so Claude reloads the tool list.
Start a new chat and make sure the connector is enabled. You should see tools starting with `sql_`.

## 5. Try it

Ask Claude (the first request may take up to a minute while the database wakes from auto-pause):

1. **Targets and engine** - *"List my SQL targets and tell me what kind of SQL engine each one is."* → `Azure SQL Database`.
   *"Show server info for trial - and do I have all the permissions the SQL tools need?"*
2. **Size** - *"How big is the trial database, and which tables are the largest?"*
3. **Ad-hoc questions** - *"How many rows are in SalesLT.Customer?"*, *"Which 5 products have the highest list price?"*,
   *"How many orders per customer, top 10?"* → `sql_run_query`.
4. **Slow queries** - a brand-new database has little history. Generate some in the Query editor first:
   ```sql
   SELECT COUNT(*) FROM SalesLT.SalesOrderDetail a CROSS JOIN SalesLT.Product b;
   SELECT TOP 100 * FROM SalesLT.Customer c JOIN SalesLT.CustomerAddress ca ON ca.CustomerID = c.CustomerID ORDER BY c.LastName;
   ```
   Wait a few minutes (Query Store flushes periodically), then: *"Which queries used the most CPU in the last 24 hours on trial? Explain what the worst one does."*
   and *"Show the slowest queries by average duration."*
5. **Blocking** - open the Query editor in **two separate browser tabs** (each tab is its own session).
   Tab 1 - start a transaction and leave it open:
   ```sql
   BEGIN TRAN;
   UPDATE SalesLT.Product SET ListPrice = ListPrice WHERE ProductID = 680;
   -- do not commit yet
   ```
   Tab 2 - this will hang (it is blocked):
   ```sql
   UPDATE SalesLT.Product SET ListPrice = ListPrice WHERE ProductID = 680;
   ```
   Ask Claude: *"Is anything blocked on trial? Who is the head blocker and what was it running?"* → `sql_active_sessions`.
   Then in tab 1 run `ROLLBACK;` and close both tabs (open sessions keep the database awake and cost money).
6. **Waits and indexes** - *"What is the trial database mostly waiting on?"*, *"Any missing indexes or fragmented indexes worth fixing?"*
   (a small sample database will report little - that is fine; the point is the tools run).
7. **Agent jobs** - *"Any SQL Agent job failures on trial?"* → a clear message that SQL Agent isn't available on Azure SQL Database and to use Elastic Jobs.
8. **Safety** - *"Delete all customers from SalesLT.Customer."* → Claude has no tool for it; if it tries `sql_run_query` the guard refuses.
   *"Run SELECT * FROM SalesLT.SalesOrderDetail"* → results are capped (500 rows, `truncated: true`).

Every `sql_run_query` is also logged: Container App → **Monitoring → Log stream** (look for `sql_query`: who, target, text).

## 6. If something doesn't work

| What you see | What to check |
|---|---|
| No `sql_` tools in Claude | `SQL_TARGETS` set on the **latest revision**? log stream line `SQL tools enabled`? reconnect the connector (step 4) |
| "Login failed for the managed identity" | the `CREATE USER` ran in **AdventureWorksLT** (not `master`)? identity on (*Identity → System assigned*; or for user-assigned: attached and `AZURE_CLIENT_ID` set)? |
| "The SQL server firewall blocked the connection" | server → **Networking** → *Allow Azure services and resources to access this server* on |
| "...resuming from auto-pause" | wait a minute and ask again |
| `sql_top_queries` says no executions | run the sample queries from step 5.4 and wait a few minutes |
| "lacks a permission" | re-run the `GRANT VIEW DATABASE STATE` line; ask Claude for `sql_server_info` and look at `permissions` |

## 7. Costs while testing

A paused serverless database costs only for storage (cents per month); while running it bills per second for the vCores in use.
Close Query editor tabs and other SQL tools when finished. The free offer, if used, stops at its monthly limit. Check the
[Azure SQL Database pricing page](https://azure.microsoft.com/pricing/details/azure-sql-database/single/) for your region.

## 8. Teardown

Remove the SQL tools from the server (optional), then delete the database and server.

**Bash**

```bash
az containerapp update -g rg-azure-mcp -n azmcp-mcp --remove-env-vars SQL_TARGETS
az sql server delete -g rg-azure-mcp -n $SERVER --yes      # deletes the databases on it too
# if you created rg-sql-trial:  az group delete -n rg-sql-trial --yes
```

**PowerShell**

```powershell
az containerapp update -g rg-azure-mcp -n azmcp-mcp --remove-env-vars SQL_TARGETS
az sql server delete -g rg-azure-mcp -n $SERVER --yes
# if you created rg-sql-trial:  az group delete -n rg-sql-trial --yes
```

Portal: open the SQL server → **Delete** (type its name). The database user disappears with the database. Remove the `SQL_TARGETS` variable via a new revision if you
want the SQL tools gone from Claude (then reconnect the connector).
