"""Azure MCP server - entry point.

  MCP_TRANSPORT=http  (default, used in Azure Container Apps): Streamable HTTP on MCP_HOST:MCP_PORT at MCP_PATH,
                      plus GET /healthz (no auth) for health probes. AUTH_MODE must be entra or apikey.
  MCP_TRANSPORT=stdio (local development only): an MCP client starts this process directly.
"""
from __future__ import annotations

import logging
import sys

from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse

import config
import tools

INSTRUCTIONS = (
    "Tools for exploring and (if enabled) managing Azure resources the server's managed identity can access. "
    "Use resource_graph_query to find resources of any type and get their IDs; get_resource for full details; "
    "get_metrics (after list_metric_definitions) for performance; activity_log for who changed what; "
    "cost_summary and advisor_recommendations for cost and best practice. Write tools, if present, need the "
    "user's explicit agreement and confirm=true."
)


def _setup_logging(level: str) -> None:
    logging.basicConfig(stream=sys.stderr, level=level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for noisy in ("azure", "urllib3", "msal", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("audit").setLevel(logging.INFO)


def create_server(settings: config.Settings | None = None) -> FastMCP:
    s = settings or config.load()
    s.validate()
    auth = None
    if s.transport != "stdio" and s.auth_mode == "entra":
        from auth import build_entra_provider

        auth = build_entra_provider(s)
    mcp = FastMCP("azure-mcp", instructions=INSTRUCTIONS, auth=auth)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    tools.register_all(mcp)
    return mcp


def create_http_app(mcp: FastMCP, settings: config.Settings):
    middleware = []
    if settings.auth_mode == "apikey":
        from auth import ApiKeyMiddleware

        middleware.append(Middleware(ApiKeyMiddleware, api_key=settings.api_key))
    return mcp.http_app(path=settings.path, middleware=middleware)


def main() -> None:
    s = config.load()
    _setup_logging(s.log_level)
    log = logging.getLogger("mcp")
    try:
        mcp = create_server(s)
    except ValueError as e:
        log.error("Configuration error: %s", e)
        raise SystemExit(2) from None
    if s.transport == "stdio":
        mcp.run(transport="stdio")
        return
    import uvicorn

    log.info("Starting azure-mcp on %s:%s%s auth=%s writes=%s subscriptions=%s", s.host, s.port, s.path,
             s.auth_mode, "ON" if s.allow_write else "off", len(s.subscription_ids) or "all visible")
    uvicorn.run(create_http_app(mcp, s), host=s.host, port=s.port, proxy_headers=True,
                forwarded_allow_ips="*", log_level="warning")


if __name__ == "__main__":
    main()
