"""Microsoft SQL troubleshooting tools (Azure SQL Database, Azure SQL Managed Instance, SQL Server on a VM).

OPTIONAL: this module registers its tools only when SQL_TARGETS is set. See docs/sql.md.

SQL_TARGETS lists the named databases the tools may connect to. Tool callers pick a target by NAME only -
they can never supply a host or credentials, so the server cannot be pointed at arbitrary machines.

Two formats:

  JSON (a list, or an object keyed by target name):
    [{"name": "sales", "server": "myserver.database.windows.net", "database": "SalesDb", "auth": "entra"},
     {"name": "mi", "server": "mi1.public.abc123.database.windows.net", "port": 3342, "database": "master"},
     {"name": "vm", "server": "10.0.0.4", "database": "master", "auth": "sql", "user": "mcp_reader",
      "password_env": "SQL_VM_PASSWORD", "trust_server_certificate": true}]

  Simple list (entries separated by ";" or new lines, options after "?" separated by ","):
    sales=myserver.database.windows.net/SalesDb;mi=mi1.public.abc123.database.windows.net:3342/master;
    vm=10.0.0.4/master?auth=sql,user=mcp_reader,password_env=SQL_VM_PASSWORD

Fields: name, server (host), port (default 1433), database (default master), auth ("entra" = managed identity
token, default; "sql" = SQL login), user + password_env (auth=sql; the password is read from that environment
variable, default SQL_PASSWORD), trust_server_certificate (default false), read_intent (default true; use
ApplicationIntent=ReadOnly for sql_run_query - set false if the target does not accept it).

Other settings: SQL_MAX_ROWS (default 500), SQL_QUERY_TIMEOUT seconds (default 30).

Every tool is read-only. The real boundary is what the database user is allowed to do: grant it read-only
permissions (see docs/sql.md). The query validator in sql_run_query is an extra guard rail, not a substitute.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import decimal
import json
import logging
import os
import re
import struct
import time
import uuid
from dataclasses import dataclass
from typing import Any

from fastmcp.exceptions import ToolError

import azure_client as az
import config
from safety import audit_log, caller
from safety import register as _reg

log = logging.getLogger("mcp.sql")

DRIVER = "ODBC Driver 18 for SQL Server"
SQL_COPT_SS_ACCESS_TOKEN = 1256
SQL_SCOPE = "https://database.windows.net/.default"
DEFAULT_PASSWORD_ENV = "SQL_PASSWORD"
MAX_CELL_CHARS = 2000
CONNECT_ATTEMPTS = 3            # serverless databases can need a while to resume from auto-pause
CONNECT_RETRY_SECONDS = 12

ENGINES = {5: "azure_sql_database", 8: "azure_sql_managed_instance"}
ENGINE_LABELS = {
    "azure_sql_database": "Azure SQL Database",
    "azure_sql_managed_instance": "Azure SQL Managed Instance",
    "sql_server": "SQL Server (VM or machine)",
}

_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
_HOST = re.compile(r"^[A-Za-z0-9_.-]{1,255}$")
_ENVNAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


# --------------------------------------------------------------------------------------------- configuration
@dataclass(frozen=True)
class Target:
    name: str
    server: str
    port: int = 1433
    database: str = "master"
    auth: str = "entra"
    user: str = ""
    password_env: str = DEFAULT_PASSWORD_ENV
    trust_server_certificate: bool = False
    read_intent: bool = True

    def public(self) -> dict:
        d = {"name": self.name, "server": self.server, "port": self.port, "database": self.database,
             "auth": self.auth, "read_intent": self.read_intent}
        if self.auth == "sql":
            d["user"] = self.user
            d["password_env"] = self.password_env
        if self.trust_server_certificate:
            d["trust_server_certificate"] = True
        return d


def _truthy(v: Any) -> bool:
    return v is True or str(v).strip().lower() in {"1", "true", "yes", "on"}


def _make_target(raw: dict) -> Target:
    allowed = {"name", "server", "host", "port", "database", "auth", "user", "password_env",
               "trust_server_certificate", "read_intent"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"SQL_TARGETS: unknown field(s) {sorted(unknown)} (allowed: {sorted(allowed)}).")
    name = str(raw.get("name", "")).strip()
    if not _NAME.match(name):
        raise ValueError(f"SQL_TARGETS: target name {name!r} must be 1-40 letters, digits, '.', '_' or '-'.")
    host = str(raw.get("server") or raw.get("host") or "").strip()
    if not _HOST.match(host):
        raise ValueError(f"SQL_TARGETS: target {name!r} needs a valid server host name (letters, digits, '.', '-').")
    try:
        port = int(raw.get("port") or 1433)
    except (TypeError, ValueError):
        raise ValueError(f"SQL_TARGETS: target {name!r} has an invalid port.") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"SQL_TARGETS: target {name!r} has an invalid port.")
    database = str(raw.get("database") or "master").strip()
    if not database or any(c in database for c in ";{}\r\n\x00"):
        raise ValueError(f"SQL_TARGETS: target {name!r} has an invalid database name.")
    auth = str(raw.get("auth") or "entra").strip().lower()
    if auth not in {"entra", "sql"}:
        raise ValueError(f"SQL_TARGETS: target {name!r} auth must be 'entra' or 'sql', not {auth!r}.")
    user = str(raw.get("user") or "").strip()
    password_env = str(raw.get("password_env") or DEFAULT_PASSWORD_ENV).strip()
    if auth == "sql":
        if not user:
            raise ValueError(f"SQL_TARGETS: target {name!r} uses auth=sql and needs a 'user'.")
        if not _ENVNAME.match(password_env):
            raise ValueError(f"SQL_TARGETS: target {name!r} password_env must be an environment variable NAME "
                             "(never put the password itself in SQL_TARGETS).")
    elif user:
        raise ValueError(f"SQL_TARGETS: target {name!r} sets 'user' but auth=entra (the managed identity is used).")
    return Target(name, host, port, database, auth, user, password_env,
                  _truthy(raw.get("trust_server_certificate", False)), _truthy(raw.get("read_intent", True)))


def _parse_simple(text: str) -> list[dict]:
    out = []
    for entry in re.split(r"[;\n]", text):
        entry = entry.strip()
        if not entry:
            continue
        m = re.match(r"^([^=/?]+)=([^/?:]+)(?::(\d+))?(?:/([^?]*))?(?:\?(.*))?$", entry)
        if not m:
            raise ValueError(f"SQL_TARGETS: cannot read {entry!r}. Expected name=host[:port]/database[?auth=sql,user=...]")
        name, host, port, database, opts = m.groups()
        raw: dict[str, Any] = {"name": name.strip(), "server": host.strip()}
        if port:
            raw["port"] = port
        if database:
            raw["database"] = database.strip()
        for opt in filter(None, (o.strip() for o in (opts or "").split(","))):
            if "=" not in opt:
                raise ValueError(f"SQL_TARGETS: option {opt!r} in {name!r} must look like key=value.")
            k, v = opt.split("=", 1)
            raw[k.strip()] = v.strip()
        out.append(raw)
    return out


def parse_targets(text: str) -> dict[str, Target]:
    """Parse SQL_TARGETS (JSON or simple list). Raises ValueError with a readable message."""
    text = (text or "").strip()
    if not text:
        return {}
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"SQL_TARGETS looks like JSON but is not valid: {e}") from None
        if isinstance(data, dict):
            if "name" in data or "server" in data:
                data = [data]
            else:
                data = [{**v, "name": k} if isinstance(v, dict) else v for k, v in data.items()]
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            raise ValueError("SQL_TARGETS JSON must be a list of objects (or an object keyed by target name).")
        raws = data
    else:
        raws = _parse_simple(text)
    targets: dict[str, Target] = {}
    for raw in raws:
        t = _make_target(raw)
        if t.name.lower() in {n.lower() for n in targets}:
            raise ValueError(f"SQL_TARGETS: duplicate target name {t.name!r}.")
        targets[t.name] = t
    return targets


def _targets() -> dict[str, Target]:
    return parse_targets(config._get("SQL_TARGETS"))


def _max_rows() -> int:
    return max(1, min(int(config._get("SQL_MAX_ROWS", "500")), 10000))


def _query_timeout() -> int:
    return max(1, min(int(config._get("SQL_QUERY_TIMEOUT", "30")), 600))


def _target(name: str) -> Target:
    ts = _targets()
    if name in ts:
        return ts[name]
    ci = [t for n, t in ts.items() if n.lower() == (name or "").lower()]
    if ci:
        return ci[0]
    raise ValueError(f"Unknown SQL target {name!r}. Configured targets: {', '.join(ts) or 'none'}. "
                     "Call list_sql_targets to see them.")


# --------------------------------------------------------------------------------------------- connection
def _pyodbc():
    """Imported lazily so the server starts (and the rest of the tools work) where the ODBC driver is missing."""
    try:
        import pyodbc
    except ImportError as e:
        raise ToolError("The SQL tools need pyodbc with unixODBC and 'ODBC Driver 18 for SQL Server'. "
                        "The published container image includes them; for a local run install them "
                        f"(see docs/sql.md). Detail: {e}") from None
    return pyodbc


def _odbc_quote(value: str) -> str:
    return "{" + value.replace("}", "}}") + "}"


def _token_struct() -> bytes:
    token = az.credential().get_token(SQL_SCOPE).token.encode("utf-16-le")
    return struct.pack(f"<I{len(token)}s", len(token), token)


def build_connection(t: Target, *, read_only: bool = False) -> tuple[str, dict]:
    """(ODBC connection string, attrs_before). Entra auth passes an access token; no password is ever in the string."""
    parts = [f"DRIVER={{{DRIVER}}}", f"SERVER=tcp:{t.server},{t.port}", f"DATABASE={_odbc_quote(t.database)}",
             "Encrypt=yes", f"TrustServerCertificate={'yes' if t.trust_server_certificate else 'no'}",
             "Connection Timeout=20", "APP=azure-mcp-sql"]
    if read_only and t.read_intent:
        parts.append("ApplicationIntent=ReadOnly")
    attrs: dict[int, Any] = {}
    if t.auth == "entra":
        attrs[SQL_COPT_SS_ACCESS_TOKEN] = _token_struct()
    else:
        pw = os.environ.get(t.password_env, "")
        if not pw:
            raise ToolError(f"Target {t.name!r} uses SQL authentication but the environment variable "
                            f"{t.password_env} is empty or missing. Store the password as a Container Apps secret "
                            f"and reference it from {t.password_env}.")
        parts += [f"UID={_odbc_quote(t.user)}", f"PWD={_odbc_quote(pw)}"]
    return ";".join(parts) + ";", attrs


def _clean_error(e: Exception) -> str:
    msg = re.sub(r"\[(Microsoft|unixODBC)\]\[[^\]]*\](\[[^\]]*\])?", "", str(e))
    return re.sub(r"\s+", " ", msg).strip()[:600]


def _explain(e: Exception, t: Target | None = None) -> str:
    """Turn a driver error into an actionable one-liner (no connection strings, no passwords)."""
    msg = _clean_error(e)
    low = msg.lower()
    who = "the managed identity" if (t and t.auth == "entra") else "the SQL login"
    if "login failed" in low or "18456" in low or "token-identified principal" in low:
        return (f"Login failed for {who} on {t.server if t else 'the server'}. Create the database user "
                "(CREATE USER [<identity name>] FROM EXTERNAL PROVIDER) in the target database, or check the SQL "
                f"login and password. See docs/sql.md. Detail: {msg}")
    if "40615" in msg or "not allowed to access the server" in low or "client with ip address" in low:
        return ("The SQL server firewall blocked the connection. Allow Azure services (or the Container Apps "
                f"outbound addresses) in the server's networking settings. Detail: {msg}")
    if "40613" in msg or "not currently available" in low:
        return ("The database is not available right now - a serverless database may be resuming from auto-pause. "
                f"Try again in about a minute. Detail: {msg}")
    if "timeout expired" in low or "hyt00" in low or "hyt01" in low:
        return (f"The query or connection timed out (limit {_query_timeout()} s for queries). Narrow the query "
                f"or raise SQL_QUERY_TIMEOUT. Detail: {msg}")
    if "permission was denied" in low or "(229)" in msg or "(297)" in msg or "(300)" in msg or "(371)" in msg:
        return ("The database user lacks a permission this tool needs (e.g. VIEW DATABASE STATE, VIEW SERVER STATE, "
                f"msdb SQLAgentReaderRole). See the permissions table in docs/sql.md. Detail: {msg}")
    if "not yet supported" in low and "odbc sql type" in low:
        return f"A column has a data type the driver cannot return - CAST it to nvarchar in your query. Detail: {msg}"
    if "can't open lib" in low or "data source name not found" in low:
        return f"ODBC Driver 18 for SQL Server is not installed in this environment (see docs/sql.md). Detail: {msg}"
    return msg or type(e).__name__


def _handle_datetimeoffset(raw: bytes) -> dt.datetime:
    y, mo, d, h, mi, s, ns, tzh, tzm = struct.unpack("<6hI2h", raw)
    return dt.datetime(y, mo, d, h, mi, s, ns // 1000, dt.timezone(dt.timedelta(hours=tzh, minutes=tzm)))


@contextlib.contextmanager
def _connect(t: Target, *, read_only: bool = False):
    """Open a connection (retrying while a paused serverless database wakes up), yield (conn, engine info)."""
    pyodbc = _pyodbc()
    last: Exception | None = None
    conn = None
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        conn_str, attrs = build_connection(t, read_only=read_only)
        try:
            conn = pyodbc.connect(conn_str, attrs_before=attrs, timeout=20)
            break
        except pyodbc.Error as e:
            last = e
            if ("40613" in str(e) or "not currently available" in str(e).lower()) and attempt < CONNECT_ATTEMPTS:
                log.info("sql target %s not available yet (attempt %d) - waiting for resume", t.name, attempt)
                time.sleep(CONNECT_RETRY_SECONDS)
                continue
            raise ToolError(_explain(e, t)) from None
        except ToolError:
            raise
        except Exception as e:  # e.g. DefaultAzureCredential could not get a token
            if "credential" in type(e).__name__.lower() or "token" in str(e).lower():
                raise ToolError("Could not get an Entra access token for SQL from the managed identity "
                                f"(is AZURE_CLIENT_ID set and the identity attached?). Detail: {_clean_error(e)[:300]}") from None
            raise
    if conn is None:  # pragma: no cover
        raise ToolError(_explain(last, t) if last else "Could not connect.")
    try:
        conn.timeout = _query_timeout()
        with contextlib.suppress(Exception):
            conn.add_output_converter(-155, _handle_datetimeoffset)
        info = _engine_info(conn, t)
        yield conn, info
    except pyodbc.Error as e:
        raise ToolError(_explain(e, t)) from None
    finally:
        with contextlib.suppress(Exception):
            conn.rollback()
        with contextlib.suppress(Exception):
            conn.close()


_engine_cache: dict[str, dict] = {}


def engine_from_edition(edition_id: int | None) -> str:
    return ENGINES.get(edition_id or 0, "sql_server")


def _engine_info(conn, t: Target) -> dict:
    """Detect the engine on connect with SERVERPROPERTY('EngineEdition'): 5 = Azure SQL DB, 8 = Managed Instance,
    anything else = SQL Server on a VM / machine."""
    if t.name in _engine_cache:
        return _engine_cache[t.name]
    cur = conn.cursor()
    cur.execute("SELECT CAST(SERVERPROPERTY('EngineEdition') AS int), CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(50)), "
                "CAST(SERVERPROPERTY('Edition') AS nvarchar(100)), CAST(SERVERPROPERTY('ServerName') AS nvarchar(256)), DB_NAME()")
    edition_id, version, edition, server_name, db = cur.fetchone()
    engine = engine_from_edition(edition_id)
    info = {"engine": engine, "engine_label": ENGINE_LABELS[engine], "engine_edition_id": edition_id,
            "product_version": version, "edition": edition, "server_name": server_name, "database": db}
    if edition_id in (6, 9, 11):
        info["warning"] = f"Engine edition {edition_id} (Synapse / Azure SQL Edge) is not a supported target; tools may fail."
    _engine_cache[t.name] = info
    return info


# --------------------------------------------------------------------------------------------- result helpers
def _jsonable(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() and abs(v) < 10**15 else float(v)
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, dt.timedelta):
        return str(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        return "0x" + bytes(v[:32]).hex() + ("..." if len(v) > 32 else "")
    s = str(v)
    return s if len(s) <= MAX_CELL_CHARS else s[:MAX_CELL_CHARS] + f"...[+{len(s) - MAX_CELL_CHARS} chars]"


def _columns(cur) -> list[str]:
    seen: dict[str, int] = {}
    cols = []
    for i, d in enumerate(cur.description or []):
        n = d[0] or f"column{i + 1}"
        seen[n] = seen.get(n, 0) + 1
        cols.append(n if seen[n] == 1 else f"{n}_{seen[n]}")
    return cols


def _dicts(cur, limit: int | None = None) -> list[dict]:
    cols = _columns(cur)
    rows = cur.fetchmany(limit) if limit else cur.fetchall()
    return [{c: _jsonable(v) for c, v in zip(cols, r)} for r in rows]


def _query(conn, sql: str, *params: Any, limit: int | None = None) -> list[dict]:
    cur = conn.cursor()
    cur.execute(sql, *params)
    return _dicts(cur, limit)


def _meta(t: Target, info: dict) -> dict:
    return {"target": t.name, "engine": info["engine"], "database": info["database"]}


def _clamp(v: int, lo: int, hi: int, name: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool):
        raise ValueError(f"{name} must be a whole number.")
    return max(lo, min(v, hi))


# --------------------------------------------------------------------------------------------- query validator
_FORBIDDEN = {
    "insert", "update", "delete", "merge", "drop", "create", "alter", "truncate", "exec", "execute", "grant", "revoke",
    "deny", "backup", "restore", "shutdown", "kill", "dbcc", "openrowset", "openquery", "opendatasource", "openxml",
    "bulk", "waitfor", "into", "use", "set", "declare", "reconfigure", "checkpoint", "begin", "commit", "rollback",
    "save", "print", "raiserror", "throw", "goto", "while", "if", "return", "load", "readtext", "writetext",
    "updatetext", "xp_cmdshell", "sp_executesql", "open", "close", "deallocate",
}


def _scrub(sql: str) -> str:
    """Return the statement with comments removed and string / quoted-identifier contents blanked out,
    so keyword checks cannot be fooled by (or trip over) literals. Raises ValueError on unbalanced quotes/comments."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if c == "-" and nxt == "-":                       # line comment
            while i < n and sql[i] not in "\r\n":
                i += 1
            out.append(" ")
        elif c == "/" and nxt == "*":                     # block comment (T-SQL nests them)
            depth, i = 1, i + 2
            while i < n and depth:
                if sql.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif sql.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            if depth:
                raise ValueError("Unterminated /* comment.")
            out.append(" ")
        elif c in "'\"[":
            close = "]" if c == "[" else c
            i += 1
            while True:
                if i >= n:
                    raise ValueError("Unterminated quote in query.")
                if sql[i] == close:
                    if i + 1 < n and sql[i + 1] == close:   # doubled quote = escaped quote
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append("''" if c == "'" else "[x]")
        else:
            out.append(c)
            i += 1
    return "".join(out)


def validate_query(sql: str) -> str:
    """Accept exactly one SELECT / WITH...SELECT statement. Returns the scrubbed text; raises ValueError otherwise."""
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("Query is empty.")
    if len(sql) > 20000:
        raise ValueError("Query is too long (max 20000 characters).")
    if "\x00" in sql:
        raise ValueError("Query contains a NUL character.")
    scrubbed = _scrub(sql).strip()
    body = scrubbed.rstrip(";").strip()
    if ";" in body:
        raise ValueError("Only a single statement is allowed (no ';' between statements).")
    words = re.findall(r"[A-Za-z_@#][A-Za-z0-9_@#$]*", body)
    if not words or words[0].lower() not in {"select", "with"}:
        raise ValueError("Only SELECT (or WITH ... SELECT) queries are allowed.")
    for w in words:
        wl = w.lower()
        if wl in _FORBIDDEN:
            raise ValueError(f"'{w.upper()}' is not allowed: sql_run_query is read-only (SELECT / WITH only).")
        if wl.startswith(("xp_", "sp_")) and not wl.startswith("sp_helptext"):
            raise ValueError(f"System procedure '{w}' is not allowed.")
    if re.search(r"\b(select|with)\b.*\bfor\s+(browse|update)\b", body, re.I | re.S):
        raise ValueError("FOR BROWSE / FOR UPDATE are not allowed.")
    return body


_SIMPLE_SELECT = re.compile(r"^\s*SELECT\s+(DISTINCT\s+|ALL\s+)?", re.I)


def cap_rows(sql: str, scrubbed: str, limit: int) -> str:
    """Add TOP (limit) to a plain single SELECT so the server stops early. Anything more complex (WITH, UNION,
    existing TOP / OFFSET) runs unchanged; the row cap is then enforced while fetching."""
    if not re.match(r"^\s*select\b", scrubbed, re.I):
        return sql
    if re.search(r"\b(union|intersect|except|top|offset)\b", scrubbed, re.I):
        return sql
    m = _SIMPLE_SELECT.match(sql)
    if not m:  # e.g. leading comment: leave as is
        return sql
    return f"{sql[:m.end()]}TOP ({limit}) {sql[m.end():]}"


# --------------------------------------------------------------------------------------------- tools
def list_sql_targets(detect: bool = False) -> dict:
    """List the SQL targets this server may connect to (names, hosts, ports, databases, auth type).
    Use the 'name' as the `target` argument of the other sql_* tools. With detect=true each target is contacted to
    report its engine (Azure SQL Database / Managed Instance / SQL Server on a VM) and version - note that this wakes
    a paused serverless database. Default: no connection is made."""
    out = []
    for t in _targets().values():
        row = t.public()
        if detect:
            try:
                with _connect(t) as (_, info):
                    row.update({k: info[k] for k in ("engine", "engine_label", "product_version", "edition")})
            except ToolError as e:
                row["error"] = str(e)
        out.append(row)
    return {"targets": out, "max_rows": _max_rows(), "query_timeout_seconds": _query_timeout()}


def sql_server_info(target: str) -> dict:
    """Connect to a SQL target and report the engine (azure_sql_database / azure_sql_managed_instance / sql_server),
    version, edition, server and database name, compatibility level, Query Store state and which of the permissions
    these tools need the connected user has. Run this first when a target misbehaves."""
    t = _target(target)
    with _connect(t) as (conn, info):
        out = {"target": t.name, **info}
        row = _query(conn, "SELECT compatibility_level, collation_name, state_desc, is_read_committed_snapshot_on, "
                           "recovery_model_desc FROM sys.databases WHERE name = DB_NAME()")
        if row:
            out["database_options"] = row[0]
        try:
            qs = _query(conn, "SELECT actual_state_desc, desired_state_desc, readonly_reason, current_storage_size_mb, "
                              "max_storage_size_mb FROM sys.database_query_store_options")
            out["query_store"] = qs[0] if qs else {"actual_state_desc": "OFF"}
        except ToolError:
            raise
        except Exception:
            out["query_store"] = "unknown"
        perms = _query(conn, "SELECT "
                             "CAST(HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', 'VIEW DATABASE STATE') AS int) AS view_database_state, "
                             "CAST(HAS_PERMS_BY_NAME(NULL, NULL, 'VIEW SERVER STATE') AS int) AS view_server_state, "
                             "CAST(IS_MEMBER('db_datareader') AS int) AS db_datareader")
        out["permissions"] = perms[0] if perms else {}
        if info["engine"] != "azure_sql_database":
            try:
                out["sql_agent_reader_in_msdb"] = bool(_query(
                    conn, "SELECT CAST(HAS_PERMS_BY_NAME('msdb.dbo.sysjobs', 'OBJECT', 'SELECT') AS int) AS ok")[0]["ok"])
            except Exception:
                out["sql_agent_reader_in_msdb"] = None
        return out


_ORDER = {"cpu": "total_cpu_ms", "duration": "total_duration_ms", "reads": "total_logical_reads",
          "executions": "executions", "avg_duration": "avg_duration_ms", "avg_cpu": "avg_cpu_ms"}


def sql_top_queries(target: str, order_by: str = "cpu", hours: int = 24, top: int = 10) -> dict:
    """Most expensive queries from Query Store over the last `hours` (default 24): total and average CPU, duration,
    logical reads, executions, last run, and the (truncated) query text. order_by: cpu | duration | reads | executions |
    avg_duration | avg_cpu. If Query Store is off the tool says so and how to turn it on (it never changes anything).
    Query text may contain literal values - treat it as sensitive."""
    order = _ORDER.get((order_by or "").lower())
    if not order:
        raise ValueError(f"order_by must be one of: {', '.join(_ORDER)}.")
    hours = _clamp(hours, 1, 24 * 30, "hours")
    top = _clamp(top, 1, 50, "top")
    t = _target(target)
    with _connect(t) as (conn, info):
        state = _query(conn, "SELECT actual_state_desc, readonly_reason FROM sys.database_query_store_options")
        actual = state[0]["actual_state_desc"] if state else "OFF"
        if actual in ("OFF", None):
            return {**_meta(t, info), "query_store": "OFF", "queries": [],
                    "message": ("Query Store is OFF for this database, so there is no query history to analyse. "
                                "An administrator can enable it with: ALTER DATABASE [<db>] SET QUERY_STORE = ON "
                                "(OPERATION_MODE = READ_WRITE). It is on by default in Azure SQL Database and Managed "
                                "Instance and for new databases on SQL Server 2022. Meanwhile try sql_active_sessions "
                                "and sql_wait_stats for what is happening right now.")}
        rows = _query(conn, f"""
SELECT TOP (?)
       q.query_id,
       COUNT(DISTINCT p.plan_id) AS plans,
       SUM(rs.count_executions) AS executions,
       CAST(SUM(rs.avg_cpu_time * rs.count_executions) / 1000.0 AS decimal(18,1)) AS total_cpu_ms,
       CAST(SUM(rs.avg_duration * rs.count_executions) / 1000.0 AS decimal(18,1)) AS total_duration_ms,
       CAST(SUM(rs.avg_logical_io_reads * rs.count_executions) AS decimal(18,0)) AS total_logical_reads,
       CAST(SUM(rs.avg_cpu_time * rs.count_executions) / NULLIF(SUM(rs.count_executions), 0) / 1000.0 AS decimal(18,2)) AS avg_cpu_ms,
       CAST(SUM(rs.avg_duration * rs.count_executions) / NULLIF(SUM(rs.count_executions), 0) / 1000.0 AS decimal(18,2)) AS avg_duration_ms,
       CAST(SWITCHOFFSET(MAX(rs.last_execution_time), '+00:00') AS datetime2(0)) AS last_execution_utc,
       OBJECT_NAME(MAX(q.object_id)) AS object_name,
       LEFT(MAX(qt.query_sql_text), 1000) AS query_text
FROM sys.query_store_query q
JOIN sys.query_store_query_text qt ON qt.query_text_id = q.query_text_id
JOIN sys.query_store_plan p ON p.query_id = q.query_id
JOIN sys.query_store_runtime_stats rs ON rs.plan_id = p.plan_id
JOIN sys.query_store_runtime_stats_interval i ON i.runtime_stats_interval_id = rs.runtime_stats_interval_id
WHERE i.start_time >= DATEADD(hour, -?, SYSDATETIMEOFFSET())
  AND qt.query_sql_text NOT LIKE '%sys.query_store%'
GROUP BY q.query_id
ORDER BY {order} DESC""", top, hours)
        res = {**_meta(t, info), "query_store": actual, "window_hours": hours, "order_by": order_by.lower(), "queries": rows}
        if state and state[0].get("readonly_reason"):
            res["note"] = "Query Store is READ_ONLY (no new data is being captured) - results may be stale."
        if not rows:
            res["message"] = f"Query Store is on but has no recorded executions in the last {hours} h."
        return res


def sql_active_sessions(target: str, min_seconds: int = 5, max_rows: int = 50) -> dict:
    """Right-now view of the database: running requests that have been going for at least `min_seconds` or that are
    blocked, plus the sessions blocking them (including idle sessions holding an open transaction), the head
    blockers, wait types and the SQL text being run. Read-only. On Azure SQL Database it covers this database;
    on Managed Instance / SQL Server it needs VIEW SERVER STATE for the whole instance."""
    min_seconds = _clamp(min_seconds, 0, 86400, "min_seconds")
    max_rows = _clamp(max_rows, 1, 200, "max_rows")
    t = _target(target)
    with _connect(t) as (conn, info):
        reqs = _query(conn, """
SELECT TOP (?)
       r.session_id, r.blocking_session_id, r.status, r.command, r.wait_type, r.wait_time AS wait_ms,
       r.total_elapsed_time / 1000 AS elapsed_s, r.cpu_time AS cpu_ms, r.logical_reads, r.open_transaction_count,
       DB_NAME(r.database_id) AS db, s.login_name, s.host_name, s.program_name,
       CAST(SWITCHOFFSET(r.start_time, '+00:00') AS datetime2(0)) AS start_utc,
       LEFT(tx.text, 1000) AS sql_text
FROM sys.dm_exec_requests r
JOIN sys.dm_exec_sessions s ON s.session_id = r.session_id
OUTER APPLY sys.dm_exec_sql_text(r.sql_handle) tx
WHERE r.session_id <> @@SPID AND s.is_user_process = 1
  AND (r.blocking_session_id <> 0 OR r.total_elapsed_time >= ? * 1000)
ORDER BY CASE WHEN r.blocking_session_id <> 0 THEN 0 ELSE 1 END, r.total_elapsed_time DESC""", max_rows, min_seconds)
        blocker_ids = sorted({r["blocking_session_id"] for r in reqs if r["blocking_session_id"]})
        blockers = []
        if blocker_ids:
            marks = ",".join("?" * len(blocker_ids))
            blockers = _query(conn, f"""
SELECT s.session_id, s.status, s.login_name, s.host_name, s.program_name, s.open_transaction_count,
       CAST(SWITCHOFFSET(s.last_request_start_time, '+00:00') AS datetime2(0)) AS last_request_start_utc,
       (SELECT COUNT(*) FROM sys.dm_exec_requests w WHERE w.blocking_session_id = s.session_id) AS sessions_blocked,
       LEFT(tx.text, 1000) AS last_sql_text
FROM sys.dm_exec_sessions s
LEFT JOIN sys.dm_exec_connections c ON c.session_id = s.session_id
OUTER APPLY sys.dm_exec_sql_text(c.most_recent_sql_handle) tx
WHERE s.session_id IN ({marks})""", *blocker_ids)
        blocked_ids = {r["session_id"] for r in reqs if r["blocking_session_id"]}
        head = [b for b in blocker_ids if b not in blocked_ids]
        res = {**_meta(t, info), "min_seconds": min_seconds, "requests": reqs, "blocked_request_count": len(blocked_ids),
               "blockers": blockers, "head_blocker_session_ids": head}
        if not reqs:
            res["message"] = f"No user request has been running for {min_seconds}+ s and nothing is blocked right now."
        elif head:
            res["message"] = ("Head blocker session(s) listed in head_blocker_session_ids. An idle blocker usually means "
                              "an application left a transaction open - check its open_transaction_count and last_sql_text.")
        return res


_BENIGN_WAITS = (
    "BROKER_EVENTHANDLER", "BROKER_RECEIVE_WAITFOR", "BROKER_TASK_STOP", "BROKER_TO_FLUSH", "BROKER_TRANSMITTER",
    "CHECKPOINT_QUEUE", "CHKPT", "CLR_AUTO_EVENT", "CLR_MANUAL_EVENT", "CLR_SEMAPHORE", "DBMIRROR_EVENTS_QUEUE",
    "DIRTY_PAGE_POLL", "DISPATCHER_QUEUE_SEMAPHORE", "FT_IFTS_SCHEDULER_IDLE_WAIT", "HADR_CLUSAPI_CALL",
    "HADR_FILESTREAM_IOMGR_IOCOMPLETION", "HADR_LOGCAPTURE_WAIT", "HADR_NOTIFICATION_DEQUEUE", "HADR_TIMER_TASK",
    "HADR_WORK_QUEUE", "LAZYWRITER_SLEEP", "LOGMGR_QUEUE", "ONDEMAND_TASK_QUEUE", "PARALLEL_REDO_DRAIN_WORKER",
    "PARALLEL_REDO_LOG_CACHE", "PARALLEL_REDO_TRAN_LIST", "PARALLEL_REDO_WORKER_SYNC", "PARALLEL_REDO_WORKER_WAIT_WORK",
    "PREEMPTIVE_OS_FLUSHFILEBUFFERS", "PWAIT_ALL_COMPONENTS_INITIALIZED", "PWAIT_DIRECTLOGCONSUMER_GETNEXT",
    "QDS_ASYNC_QUEUE", "QDS_CLEANUP_STALE_QUERIES_TASK_MAIN_LOOP_SLEEP", "QDS_PERSIST_TASK_MAIN_LOOP_SLEEP",
    "QDS_SHUTDOWN_QUEUE", "REDO_THREAD_PENDING_WORK", "REQUEST_FOR_DEADLOCK_SEARCH", "RESOURCE_QUEUE",
    "SERVER_IDLE_CHECK", "SLEEP_BPOOL_FLUSH", "SLEEP_DBSTARTUP", "SLEEP_DCOMSTARTUP", "SLEEP_MASTERDBREADY",
    "SLEEP_MASTERMDREADY", "SLEEP_MASTERUPGRADED", "SLEEP_MSDBSTARTUP", "SLEEP_SYSTEMTASK", "SLEEP_TASK",
    "SLEEP_TEMPDBSTARTUP", "SNI_HTTP_ACCEPT", "SOS_WORK_DISPATCHER", "SP_SERVER_DIAGNOSTICS_SLEEP",
    "SQLTRACE_BUFFER_FLUSH", "SQLTRACE_INCREMENTAL_FLUSH_SLEEP", "SQLTRACE_WAIT_ENTRIES", "VDI_CLIENT_OTHER",
    "WAIT_FOR_RESULTS", "WAITFOR", "WAITFOR_TASKSHUTDOWN", "WAIT_XTP_RECOVERY", "WAIT_XTP_HOST_WAIT",
    "WAIT_XTP_OFFLINE_CKPT_NEW_LOG", "WAIT_XTP_CKPT_CLOSE", "XE_DISPATCHER_JOIN", "XE_DISPATCHER_WAIT",
    "XE_TIMER_EVENT", "XE_LIVE_TARGET_TVF", "DIRTY_PAGE_TABLE_LOCK", "HADR_FABRIC_CALLBACK",
)


def sql_wait_stats(target: str, top: int = 15) -> dict:
    """Top wait types (what the engine has been waiting on, cumulative since the last restart/failover) with
    benign idle waits filtered out, plus the share of total wait time. Typical readings: PAGEIOLATCH_* = disk reads,
    LCK_M_* = blocking, CXPACKET/CXCONSUMER = parallelism, WRITELOG/LOG_RATE_GOVERNOR = log write throttling,
    RESOURCE_SEMAPHORE = memory grants. Uses sys.dm_db_wait_stats on Azure SQL Database, sys.dm_os_wait_stats elsewhere
    (needs VIEW SERVER STATE)."""
    top = _clamp(top, 1, 50, "top")
    t = _target(target)
    with _connect(t) as (conn, info):
        view = "sys.dm_db_wait_stats" if info["engine"] == "azure_sql_database" else "sys.dm_os_wait_stats"
        marks = ",".join("?" * len(_BENIGN_WAITS))
        rows = _query(conn, f"""
WITH w AS (
  SELECT wait_type, waiting_tasks_count, wait_time_ms, signal_wait_time_ms, max_wait_time_ms
  FROM {view} WHERE wait_type NOT IN ({marks}) AND wait_type NOT LIKE 'SLEEP[_]%' AND waiting_tasks_count > 0)
SELECT TOP (?) wait_type, waiting_tasks_count, wait_time_ms, signal_wait_time_ms,
       wait_time_ms - signal_wait_time_ms AS resource_wait_ms, max_wait_time_ms,
       CAST(wait_time_ms * 1.0 / NULLIF(waiting_tasks_count, 0) AS decimal(18,2)) AS avg_wait_ms,
       CAST(100.0 * wait_time_ms / NULLIF(SUM(wait_time_ms) OVER (), 0) AS decimal(5,2)) AS pct_of_waits
FROM w ORDER BY wait_time_ms DESC""", *_BENIGN_WAITS, top)
        return {**_meta(t, info), "source": view, "waits": rows,
                "note": "Cumulative since the engine/database last restarted or failed over; compare two readings for a rate."}


def sql_database_size(target: str, top_tables: int = 10) -> dict:
    """Size of the current database: data and log files (size, used, free, growth), totals, % of the maximum size
    on Azure SQL Database, log space used, and the largest tables by reserved space with row counts."""
    top_tables = _clamp(top_tables, 0, 50, "top_tables")
    t = _target(target)
    with _connect(t) as (conn, info):
        files = _query(conn, """
SELECT name AS file_name, type_desc, CAST(size / 128.0 AS decimal(18,1)) AS size_mb,
       CAST(FILEPROPERTY(name, 'SpaceUsed') / 128.0 AS decimal(18,1)) AS used_mb,
       CASE WHEN max_size = -1 THEN NULL ELSE CAST(max_size / 128.0 AS decimal(18,1)) END AS max_size_mb,
       CASE WHEN is_percent_growth = 1 THEN CAST(growth AS varchar(10)) + ' %'
            ELSE CAST(CAST(growth / 128.0 AS decimal(18,1)) AS varchar(20)) + ' MB' END AS growth
FROM sys.database_files""")
        data = [f for f in files if f["type_desc"] == "ROWS"]
        data_size = sum(f["size_mb"] or 0 for f in data)
        data_used = sum(f["used_mb"] or 0 for f in data)
        res = {**_meta(t, info), "files": files,
               "data_mb": {"allocated": round(data_size, 1), "used": round(data_used, 1),
                           "free": round(data_size - data_used, 1)}}
        mx = _query(conn, "SELECT CAST(DATABASEPROPERTYEX(DB_NAME(), 'MaxSizeInBytes') AS bigint) AS b")
        max_bytes = mx[0]["b"] if mx else None
        if max_bytes and max_bytes > 0 and info["engine"] == "azure_sql_database":
            max_mb = max_bytes / 1048576
            res["max_size_mb"] = round(max_mb, 1)
            res["used_percent_of_max"] = round(100 * data_used / max_mb, 1)
        try:
            lg = _query(conn, "SELECT CAST(total_log_size_in_bytes / 1048576.0 AS decimal(18,1)) AS total_mb, "
                              "CAST(used_log_space_in_bytes / 1048576.0 AS decimal(18,1)) AS used_mb, "
                              "CAST(used_log_space_in_percent AS decimal(5,1)) AS used_percent "
                              "FROM sys.dm_db_log_space_usage")
            if lg:
                res["log_space"] = lg[0]
        except ToolError as e:
            res["log_space"] = f"unavailable: {e}"
        if top_tables:
            res["largest_tables"] = _query(conn, """
SELECT TOP (?) s.name + '.' + o.name AS table_name,
       SUM(CASE WHEN ps.index_id IN (0, 1) THEN ps.row_count ELSE 0 END) AS row_count,
       CAST(SUM(ps.reserved_page_count) * 8 / 1024.0 AS decimal(18,1)) AS reserved_mb,
       CAST(SUM(ps.used_page_count) * 8 / 1024.0 AS decimal(18,1)) AS used_mb
FROM sys.dm_db_partition_stats ps
JOIN sys.objects o ON o.object_id = ps.object_id AND o.type = 'U' AND o.is_ms_shipped = 0
JOIN sys.schemas s ON s.schema_id = o.schema_id
GROUP BY s.name, o.name ORDER BY SUM(ps.reserved_page_count) DESC""", top_tables)
        return res


def sql_index_health(target: str, top: int = 15, min_fragmentation: int = 30, min_pages: int = 1000) -> dict:
    """Cheap index health check for the current database: (1) the missing-index suggestions with the biggest
    estimated impact, and (2) fragmented indexes - only the `top` largest indexes with at least `min_pages` pages are
    sampled (LIMITED mode, so it reads very little), reporting those at or above `min_fragmentation` %.
    Rule of thumb: 5-30 % reorganize, over 30 % rebuild (only for indexes over ~1000 pages). Suggestions are hints, not commands -
    nothing is created or changed."""
    top = _clamp(top, 1, 50, "top")
    min_fragmentation = _clamp(min_fragmentation, 1, 100, "min_fragmentation")
    min_pages = _clamp(min_pages, 1, 10**9, "min_pages")
    t = _target(target)
    with _connect(t) as (conn, info):
        missing = _query(conn, """
SELECT TOP (?) OBJECT_SCHEMA_NAME(d.object_id) + '.' + OBJECT_NAME(d.object_id) AS table_name,
       d.equality_columns, d.inequality_columns, d.included_columns,
       gs.user_seeks, gs.user_scans, CAST(gs.avg_total_user_cost AS decimal(18,2)) AS avg_query_cost,
       CAST(gs.avg_user_impact AS decimal(5,1)) AS est_improvement_pct,
       CAST(gs.avg_total_user_cost * gs.avg_user_impact * (gs.user_seeks + gs.user_scans) AS decimal(38,0)) AS impact_score
FROM sys.dm_db_missing_index_group_stats gs
JOIN sys.dm_db_missing_index_groups g ON g.index_group_handle = gs.group_handle
JOIN sys.dm_db_missing_index_details d ON d.index_handle = g.index_handle
WHERE d.database_id = DB_ID()
ORDER BY gs.avg_total_user_cost * gs.avg_user_impact * (gs.user_seeks + gs.user_scans) DESC""", top)
        frag = _query(conn, """
WITH big AS (
  SELECT TOP (?) ps.object_id, ps.index_id, SUM(ps.used_page_count) AS pages
  FROM sys.dm_db_partition_stats ps
  JOIN sys.objects o ON o.object_id = ps.object_id AND o.type = 'U' AND o.is_ms_shipped = 0
  WHERE ps.index_id > 0
  GROUP BY ps.object_id, ps.index_id
  HAVING SUM(ps.used_page_count) >= ?
  ORDER BY SUM(ps.used_page_count) DESC)
SELECT s.name + '.' + o.name AS table_name, i.name AS index_name, i.type_desc, b.pages AS index_pages,
       fs.partition_number, CAST(fs.avg_fragmentation_in_percent AS decimal(5,1)) AS fragmentation_pct,
       CASE WHEN fs.avg_fragmentation_in_percent >= 30 THEN 'REBUILD' ELSE 'REORGANIZE' END AS suggestion
FROM big b
JOIN sys.objects o ON o.object_id = b.object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
JOIN sys.indexes i ON i.object_id = b.object_id AND i.index_id = b.index_id
CROSS APPLY sys.dm_db_index_physical_stats(DB_ID(), b.object_id, b.index_id, NULL, 'LIMITED') fs
WHERE fs.index_level = 0 AND fs.alloc_unit_type_desc = 'IN_ROW_DATA' AND fs.avg_fragmentation_in_percent >= ?
ORDER BY fs.avg_fragmentation_in_percent DESC""", top, min_pages, min_fragmentation)
        return {**_meta(t, info), "missing_indexes": missing, "fragmented_indexes": frag,
                "checked": f"largest {top} indexes with >= {min_pages} pages, fragmentation >= {min_fragmentation}%",
                "note": ("Missing-index data resets when the engine restarts and ignores overlap with existing indexes - "
                         "review before creating anything.")}


AGENT_UNSUPPORTED_SQLDB = ("SQL Agent isn't available on Azure SQL Database. Use Elastic Jobs (or Azure Automation / "
                           "Logic Apps) for scheduled work, and check their job history in the Azure portal or in the "
                           "Elastic Jobs database (jobs.job_executions).")


def sql_agent_job_failures(target: str, hours: int = 24, max_rows: int = 50) -> dict:
    """Failed SQL Agent job runs and job steps from msdb over the last `hours` (default 24), newest first, with the
    error message. Works on Managed Instance and SQL Server on a VM (needs SQLAgentReaderRole in msdb). On Azure SQL
    Database it returns a clear 'not available, use Elastic Jobs' message instead of an error."""
    hours = _clamp(hours, 1, 24 * 90, "hours")
    max_rows = _clamp(max_rows, 1, 200, "max_rows")
    t = _target(target)
    with _connect(t) as (conn, info):
        if info["engine"] == "azure_sql_database":
            return {**_meta(t, info), "supported": False, "failures": [], "message": AGENT_UNSUPPORTED_SQLDB}
        rows = _query(conn, """
SELECT TOP (?) j.name AS job_name, h.step_id, h.step_name,
       CASE h.step_id WHEN 0 THEN 'job outcome' ELSE 'step' END AS kind,
       msdb.dbo.agent_datetime(h.run_date, h.run_time) AS run_time_server_local,
       h.run_duration AS duration_hhmmss, h.sql_severity, LEFT(h.message, 1000) AS message
FROM msdb.dbo.sysjobhistory h
JOIN msdb.dbo.sysjobs j ON j.job_id = h.job_id
WHERE h.run_status = 0
  AND msdb.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(hour, -?, GETDATE())
ORDER BY msdb.dbo.agent_datetime(h.run_date, h.run_time) DESC, h.step_id DESC""", max_rows, hours)
        res = {**_meta(t, info), "supported": True, "window_hours": hours, "failures": rows}
        if "express" in str(info.get("edition", "")).lower():
            res["message"] = "SQL Server Express has no SQL Agent, so there are no jobs to report."
        elif not rows:
            res["message"] = f"No failed job runs or steps in the last {hours} h."
        return res


def sql_run_query(target: str, query: str, max_rows: int | None = None) -> dict:
    """Run ONE read-only T-SQL query (SELECT or WITH ... SELECT) on a SQL target and return columns and rows.
    Rejected: INSERT/UPDATE/DELETE/MERGE/DDL/EXEC/INTO/multiple statements (a column named like a T-SQL keyword
    must be written in [brackets]). Rows are capped (SQL_MAX_ROWS, default 500)
    and the query times out after SQL_QUERY_TIMEOUT seconds (default 30). Uses a read-intent connection when the target
    allows it. Prefer narrow, specific queries (COUNT, TOP, WHERE); avoid SELECT * on big tables. Cast
    sql_variant / geography / hierarchyid columns to nvarchar. The database user's permissions are the real boundary."""
    scrubbed = validate_query(query)
    cap = _max_rows() if max_rows is None else _clamp(max_rows, 1, _max_rows(), "max_rows")
    t = _target(target)
    run = cap_rows(query.strip().rstrip(";").strip(), scrubbed, cap + 1)
    audit_log.info(json.dumps({"event": "sql_query", "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                               "caller": caller(), "target": t.name, "query": query.strip()[:500]}))
    started = time.monotonic()
    with _connect(t, read_only=True) as (conn, info):
        cur = conn.cursor()
        cur.execute(run)
        if not cur.description:
            raise ValueError("The statement returned no result set. Only queries that return rows are supported.")
        cols = _columns(cur)
        fetched = cur.fetchmany(cap + 1)
        truncated = len(fetched) > cap
        rows = [[_jsonable(v) for v in r] for r in fetched[:cap]]
        with contextlib.suppress(Exception):
            cur.cancel()
        res = {**_meta(t, info), "columns": cols, "rows": rows, "row_count": len(rows), "truncated": truncated,
               "max_rows": cap, "elapsed_ms": int((time.monotonic() - started) * 1000)}
        if truncated:
            res["message"] = f"Result cut at {cap} rows. Add a WHERE / TOP, or aggregate, to see the rest."
        return res


TOOLS = (list_sql_targets, sql_server_info, sql_top_queries, sql_active_sessions, sql_wait_stats,
         sql_database_size, sql_index_health, sql_agent_job_failures, sql_run_query)


def register(mcp) -> None:
    """Loaded only when SQL_TARGETS is set (otherwise no SQL tool exists and pyodbc is never imported)."""
    raw = config._get("SQL_TARGETS")
    if not raw:
        return
    try:
        targets = parse_targets(raw)
    except ValueError as e:      # -> the HTTP server starts in setup mode and names SQL_TARGETS
        raise config.ConfigError(str(e), names=["SQL_TARGETS"]) from None
    if not targets:
        return
    for fn in TOOLS:
        _reg(mcp, fn)
    log.info("SQL tools enabled for targets: %s", ", ".join(targets))
