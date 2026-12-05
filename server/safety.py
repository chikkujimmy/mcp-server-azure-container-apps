"""Guards shared by all tools: error handling, who is calling, the write-action switch, the audit log."""
from __future__ import annotations

import datetime as dt
import functools
import json
import logging
from typing import Any
from collections.abc import Callable

from fastmcp.exceptions import ToolError

import config
from azure_client import AzureError

log = logging.getLogger("mcp")
audit_log = logging.getLogger("audit")

WRITE_DISABLED = ("Write actions are disabled on this server. An administrator can enable them with the "
                  "environment variable ALLOW_WRITE_ACTIONS=true (and must also grant the managed identity a role that allows it).")


def caller() -> str:
    """Who is calling: the signed-in Entra user, or the kind of client."""
    try:
        from fastmcp.server.dependencies import get_access_token

        tok = get_access_token()
    except Exception:  # no request context (stdio / tests)
        tok = None
    if tok is None:
        return "local" if config.settings.transport == "stdio" else "api-key-client"
    claims = getattr(tok, "claims", None) or {}
    return str(claims.get("preferred_username") or claims.get("upn") or claims.get("email")
               or claims.get("oid") or claims.get("sub") or getattr(tok, "client_id", None) or "authenticated-user")


def check_user() -> None:
    """Optional allow-list (ALLOWED_USERS) on top of Entra sign-in."""
    allowed = config.settings.allowed_users
    if not allowed or config.settings.auth_mode != "entra":
        return
    try:
        from fastmcp.server.dependencies import get_access_token

        tok = get_access_token()
    except Exception:
        tok = None
    claims = (getattr(tok, "claims", None) or {}) if tok else {}
    ids = {str(claims.get(k, "")).lower() for k in ("preferred_username", "upn", "email", "oid")} - {""}
    if not ids & set(allowed):
        raise ToolError("Your account is signed in but is not in this server's ALLOWED_USERS list.")


def azure_tool(fn: Callable) -> Callable:
    """Wrap a tool: user allow-list, friendly Azure errors, no stack traces to the client."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        check_user()
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except AzureError as e:
            raise ToolError(str(e)) from None
        except ValueError as e:
            raise ToolError(str(e)) from None
        except Exception as e:  # pragma: no cover - unexpected
            log.exception("tool %s failed", fn.__name__)
            raise ToolError(f"{fn.__name__} failed ({type(e).__name__}). See the container logs.") from None

    return wrapper


def require_write(confirm: bool) -> None:
    """Every write tool calls this first."""
    if not config.settings.allow_write:
        raise ToolError(WRITE_DISABLED)
    if confirm is not True:
        raise ToolError("This changes Azure resources. Describe exactly what will happen, ask the user, and only "
                        "after they agree call the tool again with confirm=true.")


def audit(tool: str, target: str, params: dict, outcome: str) -> None:
    """One JSON line per write action: who, what, when, result. Goes to the container log (and Log Analytics)."""
    audit_log.warning(json.dumps({
        "event": "write_action", "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "caller": caller(), "tool": tool, "target": target, "params": params, "outcome": outcome,
    }, default=str))


def register(mcp, fn: Callable, *, write: bool = False, destructive: bool = False, idempotent: bool = False) -> None:
    """Register a tool with MCP annotations so clients can tell read tools from write tools."""
    mcp.tool(azure_tool(fn), annotations={
        "readOnlyHint": not write,
        "destructiveHint": destructive,
        "idempotentHint": idempotent or not write,
        "openWorldHint": True,
    })
