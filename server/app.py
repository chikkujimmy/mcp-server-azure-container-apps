"""Azure MCP server - entry point.

  MCP_TRANSPORT=http  (default, used in Azure Container Apps): Streamable HTTP on MCP_HOST:MCP_PORT at MCP_PATH,
                      plus GET /healthz (no auth) for health probes. AUTH_MODE must be entra or apikey.
  MCP_TRANSPORT=stdio (local development only): an MCP client starts this process directly.

If the configuration is missing or invalid, the HTTP server starts in SETUP MODE instead of crash-looping:
no MCP server is created and no tool is reachable; /healthz answers 200 {"status": "setup_required", "missing": [names]},
/ shows what to set, every other path answers 503.
"""
from __future__ import annotations

import html
import logging
import sys

from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse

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


DOCS_URL = "https://github.com/chikkujimmy/mcp-server-azure-container-apps/blob/main/docs/deploy-portal.md"

SETUP_TEXT = (
    "This Azure MCP server is running in SETUP MODE: it is not configured yet, so it serves no tools.\n\n"
    "Missing or invalid settings: {names}\n\n"
    "Set environment variables on the Container App (Application > Revisions and replicas > Create new revision >\n"
    "container > Environment variables), then create the revision:\n\n"
    "  Entra ID (for Claude):  AUTH_MODE=entra   ENTRA_TENANT_ID   ENTRA_CLIENT_ID\n"
    "                         ENTRA_CLIENT_SECRET = secret reference\n"
    "  API key (other clients):  AUTH_MODE=apikey   MCP_API_KEY = secret reference (32+ random characters)\n\n"
    "Guide: " + DOCS_URL + "\n"
)


def create_setup_app(missing: list[str]):
    """A tiny app with NO MCP server in it: health probe, an explanation page, 503 for everything else.
    Only setting NAMES are ever shown - never values."""
    from starlette.applications import Starlette
    from starlette.routing import Route

    names = list(dict.fromkeys(missing)) or ["see container logs"]
    text = SETUP_TEXT.format(names=", ".join(names))
    headers = {"Cache-Control": "no-store"}
    html_body = (
        "<!doctype html><html><head><meta charset='utf-8'><title>Azure MCP server - setup required</title></head>"
        "<body style='font-family:system-ui,sans-serif;max-width:46rem;margin:2rem auto;line-height:1.5'>"
        "<h1>Setup required</h1><p>This Azure MCP server is running but not configured yet, so it serves no tools.</p>"
        "<p><b>Missing or invalid:</b> " + ", ".join(html.escape(n) for n in names) + "</p>"
        "<p>Set these environment variables on the Container App (<i>Application &gt; Revisions and replicas &gt; "
        "Create new revision &gt; container &gt; Environment variables</i>) and create the revision:</p><ul>"
        "<li><b>Entra ID (for Claude):</b> <code>AUTH_MODE=entra</code>, <code>ENTRA_TENANT_ID</code>, <code>ENTRA_CLIENT_ID</code>, "
        "and <code>ENTRA_CLIENT_SECRET</code> as a secret reference</li>"
        "<li><b>API key (other clients):</b> <code>AUTH_MODE=apikey</code>, <code>MCP_API_KEY</code> as a secret reference "
        "(32+ random characters)</li></ul>"
        f"<p>Step-by-step guide: <a href='{DOCS_URL}'>{DOCS_URL}</a></p></body></html>"
    )

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "setup_required", "missing": names}, headers=headers)

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(html_body, headers=headers)

    async def unavailable(_: Request) -> PlainTextResponse:
        return PlainTextResponse(text, status_code=503, headers={**headers, "Retry-After": "60"})

    methods = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    return Starlette(routes=[
        Route("/healthz", healthz, methods=["GET", "HEAD"]),
        Route("/", index, methods=["GET", "HEAD"]),
        Route("/{path:path}", unavailable, methods=methods),
    ])


def _serve(asgi_app, s: config.Settings) -> None:
    import uvicorn

    uvicorn.run(asgi_app, host=s.host, port=s.port, proxy_headers=True, forwarded_allow_ips="*", log_level="warning")


def main() -> None:
    s = config.load()
    _setup_logging(s.log_level)
    log = logging.getLogger("mcp")
    try:
        mcp = create_server(s)
    except ValueError as e:
        names = getattr(e, "names", None) or []
        if s.transport == "stdio":
            log.error("Configuration error: %s", e)
            raise SystemExit(2) from None
        log.error("SETUP REQUIRED - the server is NOT serving any tools. Missing or invalid: %s. Details: %s. "
                  "Set the environment variables on the Container App and create a new revision. Guide: %s",
                  ", ".join(names) or "see details", e, DOCS_URL)
        log.warning("Starting setup page on %s:%s (/healthz returns status=setup_required)", s.host, s.port)
        _serve(create_setup_app(names), s)
        return
    if s.transport == "stdio":
        mcp.run(transport="stdio")
        return

    if s.jwt_signing_key_derived and s.auth_mode == "entra" and s.transport != "stdio":
        log.info("JWT_SIGNING_KEY not set: using a key derived from ENTRA_CLIENT_SECRET (rotating the secret signs users out)")
    log.info("Starting azure-mcp on %s:%s%s auth=%s writes=%s subscriptions=%s", s.host, s.port, s.path,
             s.auth_mode, "ON" if s.allow_write else "off", len(s.subscription_ids) or "all visible")
    _serve(create_http_app(mcp, s), s)


if __name__ == "__main__":
    main()
