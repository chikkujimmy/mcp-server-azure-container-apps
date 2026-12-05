"""Microsoft SQL tools against a mocked pyodbc (no driver, no database)."""
import asyncio
import datetime as dt
import decimal
import re
import struct
import uuid

import pytest
from test_tools import call

TARGETS = "sales=myserver.database.windows.net/SalesDb"
SQL_TOOLS = {"list_sql_targets", "sql_server_info", "sql_top_queries", "sql_active_sessions", "sql_wait_stats",
             "sql_database_size", "sql_index_health", "sql_agent_job_failures", "sql_run_query"}


# ------------------------------------------------------------------------------------------------ fake pyodbc
class FakeError(Exception):
    pass


class FakeCursor:
    def __init__(self, db):
        self.db, self.description, self._rows = db, None, []

    def execute(self, sql, *params):
        self.db.executed.append((" ".join(sql.split()), params))
        for pattern, result in self.db.routes:
            if re.search(pattern, sql, re.S | re.I):
                if isinstance(result, Exception):
                    raise result
                cols, rows = result(sql, params) if callable(result) else result
                self.description = [(c,) for c in cols]
                self._rows = list(rows)
                return self
        raise AssertionError(f"unrouted SQL: {sql[:120]}")

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows

    def fetchmany(self, n):
        rows, self._rows = self._rows[:n], self._rows[n:]
        return rows


class FakeConn:
    def __init__(self, db):
        self.db, self.timeout, self.converters, self.closed, self.rolled_back = db, None, {}, False, False

    def cursor(self):
        return FakeCursor(self.db)

    def add_output_converter(self, t, fn):
        self.converters[t] = fn

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class FakeDb:
    """Stands in for the pyodbc module: records connections and executed SQL, answers from routes."""
    Error = FakeError

    def __init__(self, edition=5, edition_name="Azure SQL Database"):
        self.connects, self.executed, self.conns, self.fail_connect = [], [], [], []
        self.routes = [(r"SERVERPROPERTY\('EngineEdition'\)",
                        (["e", "v", "ed", "sn", "db"], [(edition, "12.0.2000.8", edition_name, "srv", "SalesDb")])),
                       (r"sys\.databases", (["compatibility_level"], [(160,)])),
                       (r"database_query_store_options", (["actual_state_desc"], [("READ_WRITE",)])),
                       (r"HAS_PERMS_BY_NAME\(DB_NAME", (["a", "b", "c"], [(1, 0, 1)])),
                       (r"msdb\.dbo\.sysjobs", (["ok"], [(1,)]))]

    def on(self, pattern, result):
        self.routes.insert(0, (pattern, result))
        return self

    def connect(self, conn_str, attrs_before=None, timeout=None):
        self.connects.append({"conn_str": conn_str, "attrs": attrs_before or {}, "timeout": timeout})
        if self.fail_connect:
            raise self.fail_connect.pop(0)
        c = FakeConn(self)
        self.conns.append(c)
        return c


@pytest.fixture
def sqlmod(env, monkeypatch):
    import tools.sql as sql
    sql._engine_cache.clear()
    env(SQL_TARGETS=TARGETS)
    import azure_client

    class Tok:
        token = "tok-abc"

    class Cred:
        def get_token(self, scope):
            assert scope == "https://database.windows.net/.default"
            return Tok()
    monkeypatch.setattr(azure_client, "credential", lambda: Cred())
    monkeypatch.setattr(sql.time, "sleep", lambda s: None)
    return sql


@pytest.fixture
def db(sqlmod, monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr(sqlmod, "_pyodbc", lambda: fake)
    return fake


def server():
    import app
    return app.create_server()


def tool_names():
    return {t.name for t in asyncio.run(server().list_tools())}


# ------------------------------------------------------------------------------------------------ module gating
def test_sql_tools_absent_without_sql_targets(env, fake_azure):
    assert not (tool_names() & SQL_TOOLS)


def test_sql_tools_present_with_targets_and_read_only(env, fake_azure):
    env(SQL_TARGETS=TARGETS)
    tools = {t.name: t for t in asyncio.run(server().list_tools())}
    assert SQL_TOOLS <= set(tools)
    for n in SQL_TOOLS:
        assert tools[n].annotations.read_only_hint is True


def test_sql_module_can_be_disabled(env, fake_azure):
    env(SQL_TARGETS=TARGETS, DISABLED_TOOL_MODULES="sql")
    assert not (tool_names() & SQL_TOOLS)


def test_pyodbc_not_imported_by_loading_the_module(env, fake_azure):
    import sys
    sys.modules.pop("pyodbc", None)
    env(SQL_TARGETS=TARGETS)
    tool_names()
    assert "pyodbc" not in sys.modules


def test_bad_sql_targets_stops_the_server_with_a_clear_error(env, fake_azure):
    env(SQL_TARGETS="not a valid entry")
    with pytest.raises(ValueError, match="SQL_TARGETS"):
        server()


# ------------------------------------------------------------------------------------------------ SQL_TARGETS parsing
def test_parse_simple_format(sqlmod):
    ts = sqlmod.parse_targets("sales=a.database.windows.net/SalesDb;"
                              "mi=m1.public.abc.database.windows.net:3342/master;\n"
                              "vm=10.0.0.4/master?auth=sql,user=reader,password_env=SQL_VM_PASSWORD,trust_server_certificate=true")
    assert ts["sales"].port == 1433 and ts["sales"].auth == "entra" and ts["sales"].database == "SalesDb"
    assert ts["mi"].port == 3342 and ts["mi"].server == "m1.public.abc.database.windows.net"
    vm = ts["vm"]
    assert (vm.auth, vm.user, vm.password_env, vm.trust_server_certificate) == ("sql", "reader", "SQL_VM_PASSWORD", True)


def test_parse_json_list_and_dict(sqlmod):
    lst = sqlmod.parse_targets('[{"name": "a", "server": "h1", "database": "d"}, {"name": "b", "server": "h2", "port": 3342}]')
    assert lst["a"].database == "d" and lst["b"].port == 3342 and lst["b"].database == "master"
    dct = sqlmod.parse_targets('{"a": {"server": "h1", "database": "d"}}')
    assert dct["a"].server == "h1"
    one = sqlmod.parse_targets('{"name": "solo", "server": "h"}')
    assert list(one) == ["solo"]


@pytest.mark.parametrize("text, needle", [
    ("a=h/d?auth=kerberos", "auth must be"),
    ("a=h/d?auth=sql", "needs a 'user'"),
    ("a=h/d?auth=sql,user=u,password_env=hunter2!", "environment variable NAME"),
    ("a=h/d?user=u", "auth=entra"),
    ("a=h:99999/d", "invalid port"),
    ("a=h/d;a=h2/d", "duplicate"),
    ("bad name=h/d", "target name"),
    ("a=h;x/d", "name=host"),
    ('[{"name": "a", "server": "h", "password": "x"}]', "unknown field"),
    ('[{"name": "a"}]', "server host"),
    ('[{"name": "a", "server": "h"', "not valid"),
    ("a=h/d?bogus", "key=value"),
])
def test_parse_errors(sqlmod, text, needle):
    with pytest.raises(ValueError, match=needle):
        sqlmod.parse_targets(text)


def test_host_injection_rejected(sqlmod):
    for host in ("evil;Server=other", "h{x}", "a b"):
        with pytest.raises(ValueError):
            sqlmod.parse_targets(f'[{{"name": "a", "server": "{host}"}}]')


# ------------------------------------------------------------------------------------------------ query validator
OK_QUERIES = [
    "SELECT 1",
    "select count(*) from Sales.Orders;",
    "SELECT TOP 5 * FROM dbo.t WHERE name = 'DROP TABLE x; DELETE'",
    "WITH c AS (SELECT id FROM t) SELECT * FROM c",
    "SELECT [delete], [update] FROM t",
    'SELECT "Insert" FROM t',
    "SELECT a -- ; DROP TABLE t\n FROM t",
    "SELECT /* ; delete */ a /* /* nested */ */ FROM t",
    "SELECT 'it''s; fine' AS x",
    "SELECT * FROM t ORDER BY id OFFSET 10 ROWS FETCH NEXT 5 ROWS ONLY",
    "SELECT name FROM sys.objects WHERE name LIKE '%update%'",
    "SELECT * FROM t FOR JSON AUTO",
    "SELECT created_on, updated_by FROM t",   # identifiers merely containing keywords
]


@pytest.mark.parametrize("q", OK_QUERIES)
def test_validator_accepts_reads(sqlmod, q):
    assert sqlmod.validate_query(q)


@pytest.mark.parametrize("q, needle", [
    ("INSERT INTO t VALUES (1)", "Only SELECT"),
    ("UPDATE t SET a = 1", "Only SELECT"),
    ("DELETE FROM t", "Only SELECT"),
    ("DROP TABLE t", "Only SELECT"),
    ("EXEC sp_who", "Only SELECT"),
    ("exec('select 1')", "Only SELECT"),
    ("SELECT 1; DROP TABLE t", "single statement"),
    ("SELECT 1; SELECT 2", "single statement"),
    ("SELECT 1 DROP TABLE t", "DROP"),
    ("SELECT 1 INSERT INTO t VALUES (1)", "INSERT"),
    ("SELECT * INTO newtable FROM t", "INTO"),
    ("WITH c AS (SELECT 1 AS a) DELETE FROM t", "DELETE"),
    ("WITH c AS (SELECT 1 AS a) UPDATE t SET a = 1", "UPDATE"),
    ("SELECT * FROM OPENROWSET('SQLNCLI', 'x', 'select 1')", "OPENROWSET"),
    ("SELECT * FROM OPENQUERY(srv, 'select 1')", "OPENQUERY"),
    ("SELECT 1 WAITFOR DELAY '00:01'", "WAITFOR"),
    ("SELECT 1 /* x */ ; /* y */ DROP TABLE t", "single statement"),
    ("SELECT 1 -- ok\n DELETE FROM t", "DELETE"),
    ("DECLARE @a int = 1 SELECT @a", "Only SELECT"),
    ("SELECT 1 DECLARE @a int", "DECLARE"),
    ("SELECT xp_cmdshell('dir')", "XP_CMDSHELL"),
    ("SELECT sp_who()", "System procedure"),
    ("SELECT 'unterminated", "Unterminated"),
    ("SELECT 1 /* unterminated", "Unterminated"),
    ("SELECT [unterminated", "Unterminated"),
    ("", "empty"),
    ("   ", "empty"),
    ("-- just a comment", "Only SELECT"),
    ("BACKUP DATABASE x TO DISK='y'", "Only SELECT"),
    ("SELECT 1 KILL 55", "KILL"),
    ("SELECT 1 SHUTDOWN", "SHUTDOWN"),
    ("SELECT 1 GRANT CONTROL TO x", "GRANT"),
])
def test_validator_rejects_everything_else(sqlmod, q, needle):
    with pytest.raises(ValueError, match=needle):
        sqlmod.validate_query(q)


def test_cap_rows_injects_top_only_for_plain_select(sqlmod):
    def cap(q):
        return sqlmod.cap_rows(q, sqlmod.validate_query(q), 501)
    assert cap("SELECT a FROM t") == "SELECT TOP (501) a FROM t"
    assert cap("select distinct a from t") == "select distinct TOP (501) a from t"
    assert cap("SELECT TOP 3 a FROM t") == "SELECT TOP 3 a FROM t"
    assert cap("SELECT a FROM t UNION SELECT b FROM u") == "SELECT a FROM t UNION SELECT b FROM u"
    assert cap("WITH c AS (SELECT 1 a) SELECT * FROM c").startswith("WITH")
    assert cap("SELECT a FROM t ORDER BY a OFFSET 1 ROWS").startswith("SELECT a")
    assert cap("/* hi */ SELECT a FROM t") == "/* hi */ SELECT a FROM t"


# ------------------------------------------------------------------------------------------------ connection
def test_entra_connection_uses_access_token_not_password(db, sqlmod):
    call(server(), "sql_server_info", target="sales")
    c = db.connects[0]
    assert "Encrypt=yes" in c["conn_str"] and "TrustServerCertificate=no" in c["conn_str"]
    assert "ODBC Driver 18 for SQL Server" in c["conn_str"] and "SERVER=tcp:myserver.database.windows.net,1433" in c["conn_str"]
    assert "UID=" not in c["conn_str"] and "PWD=" not in c["conn_str"] and "Authentication=" not in c["conn_str"]
    packed = c["attrs"][1256]
    n = struct.unpack("<I", packed[:4])[0]
    assert packed[4:] == "tok-abc".encode("utf-16-le") and n == len(packed[4:])
    assert db.conns[0].closed and db.conns[0].rolled_back
    assert db.conns[0].timeout == 30
    assert -155 in db.conns[0].converters


def test_sql_auth_password_comes_from_env_and_is_escaped(db, sqlmod, env):
    env(SQL_TARGETS="vm=10.0.0.4:1500/master?auth=sql,user=rd,password_env=SQL_VM_PASSWORD,trust_server_certificate=true",
        SQL_VM_PASSWORD="p;w}d")
    call(server(), "sql_server_info", target="vm")
    cs = db.connects[0]["conn_str"]
    assert "UID={rd}" in cs and "PWD={p;w}}d}" in cs and "SERVER=tcp:10.0.0.4,1500" in cs
    assert "TrustServerCertificate=yes" in cs and 1256 not in db.connects[0]["attrs"]


def test_sql_auth_missing_password_env_is_a_clear_error(db, sqlmod, env):
    env(SQL_TARGETS="vm=h/master?auth=sql,user=rd,password_env=SQL_VM_PASSWORD")
    err, msg = call(server(), "sql_server_info", target="vm")
    assert err and "SQL_VM_PASSWORD" in msg and db.connects == []


def test_read_intent_only_for_run_query_and_can_be_disabled(db, sqlmod, env):
    db.on(r"^SELECT TOP", (["a"], [(1,)]))
    call(server(), "sql_server_info", target="sales")
    assert "ApplicationIntent" not in db.connects[-1]["conn_str"]
    call(server(), "sql_run_query", target="sales", query="SELECT 1")
    assert "ApplicationIntent=ReadOnly" in db.connects[-1]["conn_str"]
    env(SQL_TARGETS="sales=h/d?read_intent=false")
    call(server(), "sql_run_query", target="sales", query="SELECT 1")
    assert "ApplicationIntent" not in db.connects[-1]["conn_str"]


def test_query_timeout_setting(db, sqlmod, env):
    env(SQL_QUERY_TIMEOUT="7")
    call(server(), "sql_server_info", target="sales")
    assert db.conns[0].timeout == 7


def test_unknown_target(db):
    err, msg = call(server(), "sql_server_info", target="nope")
    assert err and "Unknown SQL target" in msg and "sales" in msg and db.connects == []
    err, _ = call(server(), "sql_server_info", target="SALES")  # case-insensitive
    assert not err


def test_serverless_resume_is_retried(db):
    db.fail_connect = [FakeError("40613", "Database 'x' on server 'y' is not currently available"), FakeError("40613 not currently available")]
    err, data = call(server(), "sql_server_info", target="sales")
    assert not err and len(db.connects) == 3


def test_serverless_still_paused_gives_friendly_message(db):
    db.fail_connect = [FakeError("40613 not currently available")] * 5
    err, msg = call(server(), "sql_server_info", target="sales")
    assert err and "resuming from auto-pause" in msg and len(db.connects) == 3


@pytest.mark.parametrize("raw, needle", [
    ("('28000', \"[28000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Login failed for user '<token-identified principal>'. (18456)\")", "CREATE USER"),
    ("Cannot open server 'x' requested by the login. Client with IP address '1.2.3.4' is not allowed to access the server (40615)", "firewall"),
    ("[HYT00] Login timeout expired", "timed out"),
    ("The SELECT permission was denied on the object 'sysjobs' (229)", "lacks a permission"),
])
def test_connect_errors_are_actionable_and_hide_driver_noise(db, raw, needle):
    db.fail_connect = [FakeError(raw)]
    err, msg = call(server(), "sql_server_info", target="sales")
    assert err and needle in msg and "[Microsoft][ODBC" not in msg


# ------------------------------------------------------------------------------------------------ engine detection
@pytest.mark.parametrize("edition_id, engine", [(5, "azure_sql_database"), (8, "azure_sql_managed_instance"),
                                                (2, "sql_server"), (3, "sql_server"), (4, "sql_server")])
def test_engine_detection(sqlmod, monkeypatch, edition_id, engine):
    fake = FakeDb(edition=edition_id)
    fake.on(r"sys\.databases", (["compatibility_level", "collation_name", "state_desc", "x", "y"], [(160, "SQL_Latin1", "ONLINE", 0, "FULL")]))
    fake.on(r"database_query_store_options", (["actual_state_desc"], [("READ_WRITE",)]))
    fake.on(r"HAS_PERMS_BY_NAME\(DB_NAME", (["view_database_state", "view_server_state", "db_datareader"], [(1, 0, 1)]))
    fake.on(r"msdb\.dbo\.sysjobs", (["ok"], [(1,)]))
    monkeypatch.setattr(sqlmod, "_pyodbc", lambda: fake)
    err, data = call(server(), "sql_server_info", target="sales")
    assert not err and data["engine"] == engine and data["engine_edition_id"] == edition_id
    assert data["permissions"] == {"view_database_state": 1, "view_server_state": 0, "db_datareader": 1}
    assert ("sql_agent_reader_in_msdb" in data) == (engine != "azure_sql_database")
    assert data["query_store"]["actual_state_desc"] == "READ_WRITE"
    # a second call reuses the cached engine (one detection query only)
    call(server(), "sql_server_info", target="sales")
    assert sum("EngineEdition" in sql for sql, _ in fake.executed) == 1


def test_list_sql_targets_does_not_connect_unless_asked(db, env):
    env(SQL_TARGETS=TARGETS + ";vm=10.0.0.4/master?auth=sql,user=rd")
    err, data = call(server(), "list_sql_targets")
    assert not err and [t["name"] for t in data["targets"]] == ["sales", "vm"] and db.connects == []
    assert data["targets"][1]["password_env"] == "SQL_PASSWORD" and "password" not in str(data).replace("password_env", "")
    env(SQL_TARGETS=TARGETS)
    err, data = call(server(), "list_sql_targets", detect=True)
    assert data["targets"][0]["engine"] == "azure_sql_database" and data["targets"][0]["engine_label"] == "Azure SQL Database"


def test_list_sql_targets_detect_reports_per_target_errors(db, env):
    db.fail_connect = [FakeError("Login failed for user 'x'. (18456)")]
    err, data = call(server(), "list_sql_targets", detect=True)
    assert not err and "CREATE USER" in data["targets"][0]["error"]


# ------------------------------------------------------------------------------------------------ SQL Agent
def test_agent_not_available_on_azure_sql_database(db):
    err, data = call(server(), "sql_agent_job_failures", target="sales")
    assert not err and data["supported"] is False and "Elastic Jobs" in data["message"] and data["failures"] == []
    assert not any("msdb" in sql for sql, _ in db.executed)


def test_agent_failures_on_managed_instance(sqlmod, monkeypatch):
    fake = FakeDb(edition=8)
    fake.on(r"msdb\.dbo\.sysjobhistory", (["job_name", "step_id", "step_name", "kind", "run_time_server_local", "duration_hhmmss", "sql_severity", "message"],
                                         [("Nightly ETL", 0, "(Job outcome)", "job outcome", dt.datetime(2026, 1, 2, 3, 4, 5), 130, 0, "The job failed.")]))
    monkeypatch.setattr(sqlmod, "_pyodbc", lambda: fake)
    err, data = call(server(), "sql_agent_job_failures", target="sales", hours=48)
    assert not err and data["supported"] is True and data["failures"][0]["job_name"] == "Nightly ETL"
    assert data["failures"][0]["run_time_server_local"] == "2026-01-02T03:04:05"
    assert fake.executed[-1][1] == (50, 48)


def test_agent_on_express_says_no_agent(sqlmod, monkeypatch):
    fake = FakeDb(edition=4, edition_name="Express Edition (64-bit)")
    fake.on(r"msdb\.dbo\.sysjobhistory", (["job_name"], []))
    monkeypatch.setattr(sqlmod, "_pyodbc", lambda: fake)
    err, data = call(server(), "sql_agent_job_failures", target="sales")
    assert "Express" in data["message"]


# ------------------------------------------------------------------------------------------------ Query Store
def test_top_queries_friendly_message_when_query_store_off(db):
    db.on(r"database_query_store_options", (["actual_state_desc", "readonly_reason"], [("OFF", 0)]))
    err, data = call(server(), "sql_top_queries", target="sales")
    assert not err and data["query_store"] == "OFF" and "QUERY_STORE = ON" in data["message"] and data["queries"] == []
    assert not any("query_store_runtime_stats" in sql for sql, _ in db.executed)


def test_top_queries_orders_and_binds_parameters(db):
    db.on(r"database_query_store_options", (["actual_state_desc", "readonly_reason"], [("READ_WRITE", 0)]))
    db.on(r"query_store_runtime_stats", (["query_id", "executions", "total_cpu_ms", "query_text"],
                                         [(7, 120, decimal.Decimal("1500.5"), "SELECT * FROM big")]))
    err, data = call(server(), "sql_top_queries", target="sales", order_by="reads", hours=6, top=3)
    assert not err and data["queries"][0] == {"query_id": 7, "executions": 120, "total_cpu_ms": 1500.5, "query_text": "SELECT * FROM big"}
    sql, params = db.executed[-1]
    assert "ORDER BY total_logical_reads DESC" in sql and params == (3, 6)
    err, msg = call(server(), "sql_top_queries", target="sales", order_by="name; DROP TABLE x")
    assert err and "order_by must be one of" in msg


def test_top_queries_readonly_query_store_is_flagged(db):
    db.on(r"database_query_store_options", (["actual_state_desc", "readonly_reason"], [("READ_ONLY", 8)]))
    db.on(r"query_store_runtime_stats", (["query_id"], []))
    err, data = call(server(), "sql_top_queries", target="sales")
    assert "READ_ONLY" in data["note"] and "no recorded executions" in data["message"]


# ------------------------------------------------------------------------------------------------ other read tools
def test_active_sessions_finds_head_blocker(db):
    cols = ["session_id", "blocking_session_id", "status", "elapsed_s"]
    db.on(r"FROM sys\.dm_exec_requests r", (cols, [(61, 55, "suspended", 40), (62, 61, "suspended", 30)]))
    db.on(r"FROM sys\.dm_exec_sessions s\s+LEFT JOIN", (["session_id", "status", "sessions_blocked"], [(55, "sleeping", 1), (61, "running", 1)]))
    err, data = call(server(), "sql_active_sessions", target="sales")
    assert not err and data["head_blocker_session_ids"] == [55] and data["blocked_request_count"] == 2
    blockers_params = db.executed[-1][1]
    assert sorted(blockers_params) == [55, 61]


def test_active_sessions_quiet(db):
    db.on(r"FROM sys\.dm_exec_requests r", (["session_id", "blocking_session_id"], []))
    err, data = call(server(), "sql_active_sessions", target="sales", min_seconds=10)
    assert data["requests"] == [] and "nothing is blocked" in data["message"]


@pytest.mark.parametrize("edition_id, view", [(5, "sys.dm_db_wait_stats"), (8, "sys.dm_os_wait_stats"), (3, "sys.dm_os_wait_stats")])
def test_wait_stats_view_depends_on_engine(sqlmod, monkeypatch, edition_id, view):
    fake = FakeDb(edition=edition_id)
    fake.on(r"wait_type", (["wait_type", "wait_time_ms"], [("PAGEIOLATCH_SH", 123)]))
    monkeypatch.setattr(sqlmod, "_pyodbc", lambda: fake)
    err, data = call(server(), "sql_wait_stats", target="sales", top=5)
    assert not err and data["source"] == view and data["waits"][0]["wait_type"] == "PAGEIOLATCH_SH"
    assert view in fake.executed[-1][0] and fake.executed[-1][1][-1] == 5 and "SLEEP_TASK" in fake.executed[-1][1]


def test_database_size_totals(db):
    db.on(r"FROM sys\.database_files", (["file_name", "type_desc", "size_mb", "used_mb", "max_size_mb", "growth"],
                                        [("data", "ROWS", decimal.Decimal("100.0"), decimal.Decimal("60.5"), None, "64 MB"),
                                         ("log", "LOG", decimal.Decimal("20.0"), None, None, "64 MB")]))
    db.on(r"MaxSizeInBytes", (["b"], [(2 * 1073741824,)]))
    db.on(r"dm_db_log_space_usage", (["total_mb", "used_mb", "used_percent"], [(20, 3, 15)]))
    db.on(r"dm_db_partition_stats", (["table_name", "row_count", "reserved_mb", "used_mb"], [("SalesLT.Product", 295, 0.3, 0.2)]))
    err, data = call(server(), "sql_database_size", target="sales", top_tables=5)
    assert not err and data["data_mb"] == {"allocated": 100.0, "used": 60.5, "free": 39.5}
    assert data["max_size_mb"] == 2048.0 and data["used_percent_of_max"] == 3.0
    assert data["log_space"]["used_percent"] == 15 and data["largest_tables"][0]["table_name"] == "SalesLT.Product"


def test_index_health_binds_limits(db):
    db.on(r"dm_db_missing_index_group_stats", (["table_name", "impact_score"], [("dbo.t", 99)]))
    db.on(r"dm_db_index_physical_stats", (["table_name", "fragmentation_pct", "suggestion"], [("dbo.t", 45.5, "REBUILD")]))
    err, data = call(server(), "sql_index_health", target="sales", top=7, min_fragmentation=20, min_pages=500)
    assert not err and data["missing_indexes"][0]["table_name"] == "dbo.t" and data["fragmented_indexes"][0]["suggestion"] == "REBUILD"
    sql, params = db.executed[-1]
    assert "'LIMITED'" in sql and params == (7, 500, 20)
    err, msg = call(server(), "sql_index_health", target="sales", top="x")
    assert err


# ------------------------------------------------------------------------------------------------ sql_run_query
def test_run_query_rejects_writes_before_connecting(db):
    for q in ("DELETE FROM t", "SELECT 1; DROP TABLE t", "EXEC sp_who"):
        err, msg = call(server(), "sql_run_query", target="sales", query=q)
        assert err
    assert db.connects == []


def test_run_query_returns_rows_and_serializes_types(db):
    when = dt.datetime(2026, 5, 1, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))
    db.on(r"^SELECT TOP \(501\)", (["n", "amount", "at", "id", "raw", "n"],
                                   [(1, decimal.Decimal("12.50"), when, uuid.UUID(int=1), b"\x01\x02", None)]))
    err, data = call(server(), "sql_run_query", target="sales", query="SELECT n FROM t;")
    assert not err
    assert data["columns"] == ["n", "amount", "at", "id", "raw", "n_2"]
    assert data["rows"] == [[1, 12.5, "2026-05-01T12:00:00+05:30", "00000000-0000-0000-0000-000000000001", "0x0102", None]]
    assert data["engine"] == "azure_sql_database" and data["truncated"] is False and data["row_count"] == 1
    assert db.executed[-1][0] == "SELECT TOP (501) n FROM t"


def test_run_query_caps_rows_even_when_server_returns_more(db, env):
    env(SQL_MAX_ROWS="3")
    db.on(r"WITH c", (["a"], [(i,) for i in range(10)]))
    err, data = call(server(), "sql_run_query", target="sales", query="WITH c AS (SELECT 1 AS a) SELECT a FROM c")
    assert not err and data["row_count"] == 3 and data["truncated"] is True and data["max_rows"] == 3 and "cut at 3 rows" in data["message"]
    # the caller may lower, never raise, the cap
    err, data = call(server(), "sql_run_query", target="sales", query="WITH c AS (SELECT 1 AS a) SELECT a FROM c", max_rows=2)
    assert data["row_count"] == 2
    err, data = call(server(), "sql_run_query", target="sales", query="WITH c AS (SELECT 1 AS a) SELECT a FROM c", max_rows=999999)
    assert data["max_rows"] == 3


def test_run_query_default_cap_is_500(db):
    db.on(r"^SELECT TOP \(501\)", (["a"], [(i,) for i in range(501)]))
    err, data = call(server(), "sql_run_query", target="sales", query="SELECT a FROM t")
    assert data["row_count"] == 500 and data["truncated"] is True


def test_run_query_timeout_error_message(db):
    db.on(r"^SELECT TOP", FakeError("('HYT00', '[HYT00] [Microsoft][ODBC Driver 18 for SQL Server]Query timeout expired (0) (SQLExecDirectW)')"))
    err, msg = call(server(), "sql_run_query", target="sales", query="SELECT a FROM big")
    assert err and "timed out" in msg and "30 s" in msg


def test_run_query_unsupported_type_hint(db):
    db.on(r"^SELECT TOP", FakeError("ODBC SQL type -150 is not yet supported.  column-index=0  type=-150"))
    err, msg = call(server(), "sql_run_query", target="sales", query="SELECT v FROM t")
    assert err and "CAST it to nvarchar" in msg


def test_run_query_audit_logged(db, caplog):
    import logging
    db.on(r"^SELECT TOP", (["a"], [(1,)]))
    with caplog.at_level(logging.INFO, logger="audit"):
        call(server(), "sql_run_query", target="sales", query="SELECT a FROM t")
    line = [r.message for r in caplog.records if r.name == "audit"][0]
    assert '"event": "sql_query"' in line and '"target": "sales"' in line and "SELECT a FROM t" in line


def test_datetimeoffset_converter(sqlmod):
    raw = struct.pack("<6hI2h", 2026, 5, 1, 12, 0, 0, 500000000, 5, 30)
    assert sqlmod._handle_datetimeoffset(raw) == dt.datetime(2026, 5, 1, 12, 0, 0, 500000, dt.timezone(dt.timedelta(hours=5, minutes=30)))


def test_missing_pyodbc_gives_install_hint(sqlmod, monkeypatch):
    import builtins
    real = builtins.__import__

    def fake_import(name, *a, **k):
        if name == "pyodbc":
            raise ImportError("libodbc.so.2: cannot open shared object file")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(sqlmod.ToolError, match="ODBC Driver 18"):
        sqlmod._pyodbc()
