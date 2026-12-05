# Microsoft SQL troubleshooting tools (optional)

Read-only tools that let Claude look into **Azure SQL Database**, **Azure SQL Managed Instance** and **SQL Server on a VM**
(Windows or Linux): slow queries, blocking, waits, size, index health, failed Agent jobs, and ad-hoc `SELECT`s.
MySQL and PostgreSQL are not covered.

The tools are **off** until you set `SQL_TARGETS`. Nothing else in the server changes.
New to this? Follow the step-by-step [trial run](trial-run.md) on a cheap serverless Azure SQL Database first.

> **Data privacy:** query text and query results are returned to the AI assistant you connected (Claude). Only point the
> server at databases whose contents you are comfortable sharing with it, and give the database user only the access it needs.

## Tools

All tools take a `target` name from `SQL_TARGETS` (callers can never supply a host or credentials).

| Tool | What it does |
|---|---|
| `list_sql_targets` | configured targets; `detect=true` also connects and reports the engine (this wakes a paused serverless database) |
| `sql_server_info` | engine (Azure SQL Database / Managed Instance / SQL Server), version, edition, database options, Query Store state, and which permissions the connected user has |
| `sql_top_queries` | Query Store top queries by `cpu`, `duration`, `reads`, `executions`, `avg_duration` or `avg_cpu` over a time window; friendly message if Query Store is off |
| `sql_active_sessions` | long-running and blocked requests, blocking chains, head blockers (including idle sessions with open transactions), waits, SQL text |
| `sql_wait_stats` | top wait types with idle waits filtered out and a share of total |
| `sql_database_size` | files, allocated / used / free, % of the maximum size (Azure SQL DB), log usage, largest tables |
| `sql_index_health` | top missing-index suggestions and fragmented indexes (samples only the N largest indexes in LIMITED mode, so it is cheap) |
| `sql_agent_job_failures` | failed SQL Agent jobs / steps from `msdb`; on Azure SQL Database a clear "use Elastic Jobs" message |
| `sql_run_query` | one `SELECT` / `WITH ... SELECT` with a row cap and timeout |

### Engine detection

On the first connection to each target the server runs `SERVERPROPERTY('EngineEdition')`:
`5` = Azure SQL Database, `8` = Managed Instance, anything else (2, 3, 4 ...) = SQL Server on a VM or machine.
The result is returned by `sql_server_info` (and `list_sql_targets` with `detect=true`) and in every tool's output (`engine`),
and tools use it to pick the right DMVs (for example `sys.dm_db_wait_stats` on SQL Database, `sys.dm_os_wait_stats` elsewhere).

## Support matrix

| Feature | Azure SQL Database | Managed Instance | SQL Server on a VM |
|---|---|---|---|
| `sql_server_info`, `sql_run_query`, `sql_database_size`, `sql_index_health` | yes | yes | yes |
| `sql_top_queries` (Query Store) | yes - on by default | yes - on by default | only if Query Store is enabled (off by default before SQL Server 2022; the tool says so) |
| `sql_active_sessions` | this database only (needs `VIEW DATABASE STATE`) | whole instance (needs `VIEW SERVER STATE`) | whole instance (needs `VIEW SERVER STATE`) |
| `sql_wait_stats` | `sys.dm_db_wait_stats` (`VIEW DATABASE STATE`) | `sys.dm_os_wait_stats` (`VIEW SERVER STATE`) | `sys.dm_os_wait_stats` (`VIEW SERVER STATE`) |
| `sql_agent_job_failures` | **no** - SQL Agent doesn't exist; use Elastic Jobs (the tool explains) | yes (`msdb`, `SQLAgentReaderRole`) | yes (`msdb`, `SQLAgentReaderRole`; not on Express) |
| Entra / managed-identity sign-in | yes | yes | only SQL Server 2022+ configured for Entra authentication (Azure Arc) - otherwise use SQL authentication |
| SQL authentication | yes (if the server allows it) | yes | yes |
| Network path from Container Apps | public endpoint + firewall, or private later | public endpoint, port **3342** | NSG / firewall, port **1433** |

## 1. Configure targets: `SQL_TARGETS`

Set it on the Container App (portal: **Containers → Environment variables**; Bicep/Deploy button: **Sql Targets**;
Cloud Shell script: `--sql-targets`). Two formats - use whichever is easier.

**Simple list** - entries separated by `;` (or new lines): `name=host[:port]/database[?option=value,option=value]`

```
sales=myserver.database.windows.net/SalesDb;mi=myinstance.public.abc123.database.windows.net:3342/master;vm=10.0.0.4/master?auth=sql,user=mcp_reader,password_env=SQL_VM_PASSWORD
```

**JSON** - a list of objects (or an object keyed by name):

```json
[
  {"name": "sales", "server": "myserver.database.windows.net", "database": "SalesDb"},
  {"name": "mi", "server": "myinstance.public.abc123.database.windows.net", "port": 3342, "database": "master"},
  {"name": "vm", "server": "10.0.0.4", "database": "master", "auth": "sql", "user": "mcp_reader",
   "password_env": "SQL_VM_PASSWORD", "trust_server_certificate": true}
]
```

| Field | Default | Meaning |
|---|---|---|
| `name` | required | what you (and Claude) call the target: letters, digits, `.`, `_`, `-` |
| `server` | required | host name or IP, no port |
| `port` | `1433` | Managed Instance public endpoint: `3342` |
| `database` | `master` | the database to connect to (Azure SQL Database: the user database; you need one target per database) |
| `auth` | `entra` | `entra` = the Container App's managed identity (access token); `sql` = SQL login |
| `user` | | SQL login name (`auth=sql` only) |
| `password_env` | `SQL_PASSWORD` | **name** of the environment variable holding the password (`auth=sql` only). Never put a password in `SQL_TARGETS`. |
| `trust_server_certificate` | `false` | `true` skips certificate validation - only for a VM with a self-signed certificate; weakens TLS protection |
| `read_intent` | `true` | `sql_run_query` connects with `ApplicationIntent=ReadOnly` (uses a readable secondary where one exists). Set `false` if a target rejects it |

Connections always use **TLS (`Encrypt=yes`)** and the **Microsoft ODBC Driver 18**. The published container image includes the driver.
A malformed `SQL_TARGETS` stops the server at start-up with a readable error in the log stream.

### Other settings

| Env var | Default | Meaning |
|---|---|---|
| `SQL_TARGETS` | *(unset = SQL tools off)* | see above |
| `SQL_MAX_ROWS` | `500` | row cap for `sql_run_query` (callers can lower it, never raise it; max 10000) |
| `SQL_QUERY_TIMEOUT` | `30` | seconds before a query is cancelled |
| `SQL_PASSWORD` (or the name you chose in `password_env`) | | password for SQL-auth targets - store it as a **Container Apps secret** and reference it as an environment variable |

## 2. Let the managed identity in (Azure SQL Database)

SQL permissions are separate from Azure RBAC: the managed identity needs a **database user**.
Sign in to the database **as the Microsoft Entra admin of the server** (portal: SQL database → **Query editor** → *Microsoft Entra authentication*;
or Azure Data Studio / SSMS / VS Code with Entra sign-in) and run, in **each target database**:

```sql
-- Name = the Container App's NAME (system-assigned identity, as in docs/deploy-portal.md).
-- User-assigned identity (Deploy button / Cloud Shell script): use the identity's name instead, e.g. [azmcp-mcp-identity].
CREATE USER [azmcp-mcp] FROM EXTERNAL PROVIDER;
ALTER ROLE db_datareader ADD MEMBER [azmcp-mcp];
GRANT VIEW DATABASE STATE TO [azmcp-mcp];
```

What each line is for: the user lets the identity connect; `db_datareader` lets `sql_run_query` read tables; `VIEW DATABASE STATE` is what the
DMVs and Query Store views need (sessions, waits, indexes, top queries).

**Tighter alternative:** `db_datareader` can read *every* table. If the database holds data you don't want an AI to see, skip it and
`GRANT SELECT ON SCHEMA::[reporting] TO [azmcp-mcp];` (or on specific views) instead - `VIEW DATABASE STATE` still gives the diagnostics.

Check it worked: `sql_server_info` shows the `permissions` it found.

Notes: `CREATE USER ... FROM EXTERNAL PROVIDER` only works when you are signed in with Entra (not SQL) authentication, and the identity must already exist
(a brand-new one can take a minute to be found - just retry).

Which name? A **system-assigned** identity (the portal guide) is named after the **Container App** (`azmcp-mcp`). A **user-assigned**
identity (Deploy button / Cloud Shell script) has its own name (`<prefix>-mcp-identity`, e.g. `azmcp-mcp-identity`) - substitute it in
every statement on this page.

## 3. Managed Instance

The public endpoint must be enabled (portal: Managed Instance → **Networking** → *Public endpoint* → Enable), and the instance's
network security group needs an inbound rule for **TCP 3342**. Use the host name `<instance>.public.<dns-zone>.database.windows.net` and port `3342`
(`mi=myinstance.public.abc123.database.windows.net:3342/mydb`). Restrict the rule's source as far as you can (the Container App's outbound IP
addresses; the `AzureCloud` service tag is the coarse alternative). Connections need Entra admin set up on the instance.

```sql
-- once, in master, as the Entra admin: an instance-level login for the identity
CREATE LOGIN [azmcp-mcp] FROM EXTERNAL PROVIDER;
GRANT VIEW SERVER STATE TO [azmcp-mcp];            -- instance-wide DMVs: sessions, waits (SQL 2022 engine: VIEW SERVER PERFORMANCE STATE also works)

-- in every user database you want to inspect
CREATE USER [azmcp-mcp] FROM LOGIN [azmcp-mcp];
ALTER ROLE db_datareader ADD MEMBER [azmcp-mcp];
GRANT VIEW DATABASE STATE TO [azmcp-mcp];

-- for sql_agent_job_failures
USE msdb;
CREATE USER [azmcp-mcp] FROM LOGIN [azmcp-mcp];
ALTER ROLE SQLAgentReaderRole ADD MEMBER [azmcp-mcp];
```

(Contained users - `CREATE USER ... FROM EXTERNAL PROVIDER` directly in a database - also work for the per-database part.)

## 4. SQL Server on an Azure VM

Entra sign-in works only on SQL Server 2022+ set up for Entra authentication; for older versions use **SQL authentication**:

```sql
CREATE LOGIN mcp_reader WITH PASSWORD = '<long random password>', CHECK_POLICY = ON;
GRANT VIEW SERVER STATE TO mcp_reader;
GRANT VIEW ANY DEFINITION TO mcp_reader;                    -- optional: see object names in all databases

-- in every database you want to inspect
CREATE USER mcp_reader FOR LOGIN mcp_reader;
ALTER ROLE db_datareader ADD MEMBER mcp_reader;
GRANT VIEW DATABASE STATE TO mcp_reader;

-- for sql_agent_job_failures
USE msdb;
CREATE USER mcp_reader FOR LOGIN mcp_reader;
ALTER ROLE SQLAgentReaderRole ADD MEMBER mcp_reader;
```

Put the password into the Container App as a **secret** (for example `sql-vm-password`), add an environment variable `SQL_VM_PASSWORD` that **references**
that secret, and point the target at it: `vm=10.0.0.4/master?auth=sql,user=mcp_reader,password_env=SQL_VM_PASSWORD`.
(With the Bicep template / Deploy button, the **Sql Password** parameter creates `SQL_PASSWORD` for you.)

The VM must accept TLS connections: a self-signed certificate needs `trust_server_certificate=true` (less secure - prefer a real certificate).

## 5. Networking

| Target | What to open | Notes |
|---|---|---|
| Azure SQL Database | server → **Networking** → *Public access* → tick **Allow Azure services and resources to access this server** (this is the `0.0.0.0` firewall rule) - or add a firewall rule for the Container App's outbound IPs | A Consumption Container App's outbound IPs can change, so "Allow Azure services" is the simple choice for a trial. It admits *any* Azure customer's traffic to the firewall layer; the login still needs a valid identity. Add your own client IP too, to use the Query editor. |
| Managed Instance | public endpoint on, NSG inbound **TCP 3342** | see section 3 |
| SQL Server on a VM | NSG inbound **TCP 1433** (and the Windows/Linux firewall) | exposing SQL Server to the internet is risky; restrict the source to the Container App's outbound IPs and use strong credentials |

Private connectivity (virtual network integration + private endpoints) keeps SQL off the internet and is the better long-term setup. It is not covered here yet.

## 6. Safety model

- **Read-only by design**: every tool only reads; the server has no SQL write tool.
- **`sql_run_query` guard rails**: exactly one `SELECT` or `WITH ... SELECT` statement. `INSERT`, `UPDATE`, `DELETE`, `MERGE`,
  DDL, `EXEC`, `SELECT ... INTO`, `OPENROWSET`/`OPENQUERY`, `WAITFOR`, `DECLARE`, `;`-separated or hidden second statements are
  rejected before the database is contacted. Comments and string literals are ignored when checking, so `WHERE name = 'DROP'` is fine.
  A column named like a T-SQL keyword has to be written `[bracketed]`. Results are capped (`SQL_MAX_ROWS`) and queries time out
  (`SQL_QUERY_TIMEOUT`). The transaction is always rolled back. Every query is written to the audit log (`sql_query`: who, target, text).
- **These are guard rails, not the boundary.** The database user's permissions decide what is possible - give it read-only permissions
  as above and never add `db_datawriter`, `db_owner` or server roles.
- **Targets are allow-listed**: callers choose a configured name; hosts and credentials cannot be passed in.
- **Passwords** are never in `SQL_TARGETS`, never logged, never returned; Entra auth uses short-lived tokens.
- **Query text can contain literal values** (names, IDs). `sql_top_queries` and `sql_active_sessions` return it (truncated to 1000 characters).
- Unsupported column types (`sql_variant`, `geography`, `hierarchyid`) must be cast to text in your query.

## 7. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| "Login failed for the managed identity" | the database user for the identity is missing in *that database* (section 2), or the identity isn't turned on (system-assigned) / attached with `AZURE_CLIENT_ID` set (user-assigned) |
| "The SQL server firewall blocked the connection" | enable *Allow Azure services* (SQL Database) or open the NSG (MI 3342 / VM 1433) |
| "database ... is not available ... resuming from auto-pause" | serverless database waking up (up to a minute); the tool already retried - ask again |
| "lacks a permission" | grant what the message names (`VIEW DATABASE STATE`, `VIEW SERVER STATE`, `SQLAgentReaderRole`); `sql_server_info` lists what is missing |
| "Query Store is OFF" | an administrator can enable it: `ALTER DATABASE [db] SET QUERY_STORE = ON` |
| "ODBC Driver 18 ... not installed" | you are running outside the published image; install `msodbcsql18` + `unixodbc` (see below) |
| Timeouts on MI / VM | network path or NSG; check the log stream for the exact error |
| `SQL_PASSWORD ... is empty or missing` | add the secret and the environment variable that references it |

## Local development and testing

Unit tests need no database or driver: `pytest -q`.

To try the real thing against a local SQL Server (needs Docker, SQL authentication):

```bash
docker run -d --name sqltest -e ACCEPT_EULA=Y -e "MSSQL_SA_PASSWORD=Str0ng!Passw0rd" -p 1433:1433 mcr.microsoft.com/mssql/server:2022-latest

# install the ODBC driver 18 + unixODBC for your OS (https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server), then:
export SQL_LIVE_PASSWORD='Str0ng!Passw0rd'
pytest -q tests/test_sql_live.py                      # skipped unless SQL_LIVE_PASSWORD is set

# or run the server against it (stdio) and talk to it with any MCP client:
cd server
MCP_TRANSPORT=stdio SQL_PASSWORD="$SQL_LIVE_PASSWORD" \
  SQL_TARGETS='local=localhost/master?auth=sql,user=sa,trust_server_certificate=true' \
  uv run --with-requirements requirements.txt app.py
```
