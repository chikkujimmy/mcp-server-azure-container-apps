"""Optional smoke test against a REAL SQL Server (for example the mssql Docker container) using SQL authentication.

Skipped unless SQL_LIVE_PASSWORD is set and pyodbc + ODBC Driver 18 are installed. See docs/sql.md ("Local development and testing").
Environment: SQL_LIVE_PASSWORD (required), SQL_LIVE_HOST (default localhost), SQL_LIVE_PORT (default 1433), SQL_LIVE_USER (default sa).
"""
import os

import pytest
from test_tools import call, server

PASSWORD = os.environ.get("SQL_LIVE_PASSWORD")

try:
    import pyodbc
    HAVE_DRIVER = "ODBC Driver 18 for SQL Server" in pyodbc.drivers()
except Exception:
    HAVE_DRIVER = False

pytestmark = pytest.mark.skipif(not (PASSWORD and HAVE_DRIVER), reason="set SQL_LIVE_PASSWORD and install ODBC Driver 18 to run")


@pytest.fixture
def live(env):
    host, port, user = (os.environ.get("SQL_LIVE_HOST", "localhost"), os.environ.get("SQL_LIVE_PORT", "1433"),
                        os.environ.get("SQL_LIVE_USER", "sa"))
    env(SQL_TARGETS=f"live={host}:{port}/master?auth=sql,user={user},trust_server_certificate=true,read_intent=false",
        SQL_PASSWORD=PASSWORD, SQL_QUERY_TIMEOUT="20")
    import tools.sql as sql
    sql._engine_cache.clear()
    return server()


def test_info_and_engine(live):
    err, data = call(live, "sql_server_info", target="live")
    assert not err and data["engine"] == "sql_server" and data["permissions"]["view_server_state"] == 1


def test_run_query_and_guards(live):
    err, data = call(live, "sql_run_query", target="live", query="SELECT TOP 3 name FROM sys.objects ORDER BY name")
    assert not err and data["row_count"] == 3 and data["columns"] == ["name"]
    err, data = call(live, "sql_run_query", target="live", query="SELECT SYSDATETIMEOFFSET() AS now_with_offset")
    assert not err and "T" in data["rows"][0][0]
    err, msg = call(live, "sql_run_query", target="live", query="SELECT 1; DROP TABLE x")
    assert err


@pytest.mark.parametrize("tool", ["sql_wait_stats", "sql_active_sessions", "sql_database_size", "sql_index_health",
                                  "sql_agent_job_failures", "sql_top_queries"])
def test_diagnostic_tools_run(live, tool):
    err, data = call(live, tool, target="live")
    assert not err, data
