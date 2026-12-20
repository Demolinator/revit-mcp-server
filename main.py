# -*- coding: utf-8 -*-
"""Revit MCP Server - entry point.

Exposes Revit to MCP clients. Every tool forwards to an HTTP endpoint served by
the revit-mcp pyRevit extension (``startup.py`` + ``revit_mcp/``) running
inside Revit.

Usage:
    uv run main.py                     # stdio (Claude Desktop / Claude Code)
    uv run main.py --http              # streamable HTTP on /mcp
    uv run main.py --sse               # legacy SSE on /sse + /messages/
    uv run main.py --combined          # streamable HTTP and SSE together

Environment:
    REVIT_HOST  host running Revit + pyRevit Routes   (default: 127.0.0.1)
    REVIT_PORT  pyRevit Routes port                   (default: 48884)
    MCP_HOST    bind address for --http/--sse modes   (default: 127.0.0.1)
    MCP_PORT    port for --http/--sse modes           (default: 8000)

Security (see SECURITY.md):
    REVIT_MCP_TOKEN       shared secret for the Revit routes; by default it is
                          read from REVIT_MCP_TOKEN_FILE or
                          %APPDATA%\\revit-mcp\\token, which the extension creates
    REVIT_MCP_ALLOW_CODE  set to 1 to enable execute_revit_code (off by default)
    MCP_AUTH_TOKEN        bearer token required by the HTTP transports
                          (mandatory when they are reachable beyond localhost)
    MCP_ALLOWED_HOSTS     extra Host names the HTTP transports accept
"""

import argparse
import base64
import os
from typing import Any, Dict, Optional, Union

import httpx
from mcp.server.fastmcp import FastMCP, Image

from http_guard import HTTPGuard, allowed_hosts, check_startup

# 127.0.0.1, not "localhost": on Windows "localhost" tries IPv6 ::1 first, and
# pyRevit Routes listens on IPv4 only, so every request waited ~2 s for the
# refused IPv6 attempt before falling back (measured: 2.04 s vs 0.006 s).
REVIT_HOST = os.environ.get("REVIT_HOST", "127.0.0.1")
REVIT_PORT = int(os.environ.get("REVIT_PORT", "48884"))
MCP_HOST = os.environ.get("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("MCP_PORT", "8000"))

MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN") or None
MCP_ALLOWED_HOSTS = os.environ.get("MCP_ALLOWED_HOSTS", "")

API_ROOT = "http://{}:{}/revit_mcp".format(REVIT_HOST, REVIT_PORT)
TOKEN_HEADER = "X-Revit-MCP-Token"
DEFAULT_TIMEOUT = 30.0
IMAGE_TIMEOUT = 60.0

UNREACHABLE_HINT = (
    "Error: cannot reach Revit at {root}.\n"
    "Check that:\n"
    "  1. Revit is open with a project (not just the start screen)\n"
    "  2. pyRevit Routes Server is enabled (pyRevit tab > Settings > Routes)\n"
    "  3. the revit-mcp pyRevit extension is installed and loaded\n"
    "Test in a browser: {root}/status/"
)
NOT_FOUND_HINT = (
    "Error: Revit does not provide the route '{path}' (HTTP 404).\n"
    "The pyRevit extension loaded in Revit is probably missing or a different "
    "version from this server. Reinstall the extension from this repository "
    "and reload pyRevit."
)
UNAUTHORIZED_HINT = (
    "Error: Revit refused the request (HTTP {status}): {detail}\n"
    "The MCP server and the revit-mcp extension must share one token. The "
    "extension writes it to {path} when pyRevit loads; if Revit runs on another "
    "machine, copy that value into REVIT_MCP_TOKEN for this server."
)
TIMEOUT_HINT = (
    "Error: Revit did not answer '{path}' within {secs:.0f}s.\n"
    "Revit may be busy or blocked by an open dialog; check the Revit window. "
    "The operation may still complete inside Revit: check the model (for "
    "example with get_revit_model_info or list tools) before retrying, or the "
    "change may be applied twice."
)

Payload = Dict[str, Any]
Result = Union[Payload, str]


def token_path() -> str:
    """Where the extension keeps the shared token (mirrors revit_mcp/auth.py)."""
    explicit = os.environ.get("REVIT_MCP_TOKEN_FILE")
    if explicit:
        return explicit
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "revit-mcp", "token")


def read_revit_token() -> Optional[str]:
    """The shared token from REVIT_MCP_TOKEN or the token file, if available."""
    token = (os.environ.get("REVIT_MCP_TOKEN") or "").strip()
    if token:
        return token
    try:
        # utf-8-sig tolerates a BOM (e.g. a token pasted into Notepad).
        with open(token_path(), "r", encoding="utf-8-sig") as handle:
            return handle.read().strip() or None
    except (OSError, UnicodeError):
        return None


class RevitClient(object):
    """Async HTTP client for the revit-mcp routes.

    One pooled connection is shared by all tool calls. Methods never raise:
    failures come back as an ``"Error: ..."`` string the model can read.
    """

    def __init__(self, root: str = API_ROOT, token_loader=read_revit_token):
        self.root = root
        self._http: Optional[httpx.AsyncClient] = None
        self._load_token = token_loader
        self._token: Optional[str] = None

    def _session(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                base_url=self.root,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._http

    async def _send(self, method: str, path: str, timeout: float, **kwargs) -> Union[httpx.Response, str]:
        response = await self._request(method, path, timeout, **kwargs)
        if isinstance(response, httpx.Response) and response.status_code == 401:
            # The token file may have been created or rotated since we read it.
            self._token = None
            response = await self._request(method, path, timeout, **kwargs)
        return response

    async def _request(self, method: str, path: str, timeout: float, **kwargs) -> Union[httpx.Response, str]:
        if self._token is None:
            self._token = self._load_token()
        headers = {TOKEN_HEADER: self._token} if self._token else {}
        try:
            return await self._session().request(method, path, timeout=timeout, headers=headers, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return UNREACHABLE_HINT.format(root=self.root)
        except httpx.TimeoutException:
            return TIMEOUT_HINT.format(path=path, secs=timeout)
        except httpx.HTTPError as exc:
            return "Error: request to {} failed: {}".format(path, exc)

    @staticmethod
    def _decode(path: str, response: Union[httpx.Response, str]) -> Result:
        if isinstance(response, str):
            return response
        if response.status_code == 404:
            # Routes answer 404 with a JSON {"error": ...} for ordinary "not
            # found" cases (unknown view, level, element); only a bare 404
            # means the route itself is missing.
            try:
                body = response.json()
            except ValueError:
                body = None
            if not (isinstance(body, dict) and body.get("error")):
                return NOT_FOUND_HINT.format(path=path)
            return body
        if response.status_code in (401, 403):
            try:
                detail = response.json().get("error", response.text)
            except ValueError:
                detail = response.text
            return UNAUTHORIZED_HINT.format(status=response.status_code, detail=detail, path=token_path())
        try:
            body = response.json()
        except ValueError:
            return "Error: {} - {}".format(response.status_code, response.text)
        if response.status_code >= 400 and isinstance(body, dict) and "error" not in body:
            body = dict(body, error="HTTP {}".format(response.status_code))
        return body

    async def get(self, path: str, ctx=None, timeout: float = DEFAULT_TIMEOUT,
                  params: Optional[Payload] = None) -> Result:
        """GET a route and return its decoded JSON (or an error string)."""
        return self._decode(path, await self._send("GET", path, timeout, params=params))

    async def post(self, path: str, data: Optional[Payload] = None, ctx=None,
                   timeout: float = DEFAULT_TIMEOUT) -> Result:
        """POST a JSON body to a route and return its decoded JSON (or an error string)."""
        return self._decode(path, await self._send("POST", path, timeout, json=data or {}))

    async def image(self, path: str, ctx=None) -> Union[Image, str]:
        """GET a route that returns ``{"image_data": <base64 png>}`` as an MCP image."""
        result = self._decode(path, await self._send("GET", path, IMAGE_TIMEOUT))
        if isinstance(result, str):
            return result
        encoded = result.get("image_data") if isinstance(result, dict) else None
        if not encoded:
            if isinstance(result, dict):   # keep the route's hints (available_views, ...)
                from tools.utils import format_response
                return format_response(result)
            return "Error: {}".format(result)
        return Image(data=base64.b64decode(encoded), format="png")


revit = RevitClient()
from tools.context_tools import INSTRUCTIONS  # noqa: E402

mcp = FastMCP(
    "Revit MCP Server",
    instructions=INSTRUCTIONS,
    host=MCP_HOST,
    port=MCP_PORT,
    stateless_http=True,
    json_response=True,
)

from tools import register_tools  # noqa: E402  (needs `mcp` defined first)

register_tools(mcp, revit.get, revit.post, revit.image)


def build_http_app(transport: str):
    """The ASGI app for an HTTP transport, wrapped in the Host/Origin/token guard.

    For "combined" the streamable-HTTP app owns the lifespan that starts its
    session manager, so the SSE routes are mounted onto it rather than the
    other way round.
    """
    if transport == "sse":
        app = mcp.sse_app()
    else:
        app = mcp.streamable_http_app()
        if transport == "combined":
            app.routes.extend(mcp.sse_app().routes)
    hosts = allowed_hosts(MCP_HOST, MCP_ALLOWED_HOSTS)
    return HTTPGuard(app, hosts, MCP_AUTH_TOKEN)


async def serve_http(transport: str) -> None:
    """Serve an HTTP transport through the guard."""
    import uvicorn

    config = uvicorn.Config(build_http_app(transport), host=MCP_HOST, port=MCP_PORT,
                            log_level=mcp.settings.log_level.lower())
    await uvicorn.Server(config).serve()


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Revit MCP Server")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--http", "--streamable-http", dest="transport", action="store_const",
                      const="streamable-http", help="serve streamable HTTP on /mcp")
    mode.add_argument("--sse", dest="transport", action="store_const", const="sse",
                      help="serve legacy SSE on /sse and /messages/")
    mode.add_argument("--combined", dest="transport", action="store_const", const="combined",
                      help="serve streamable HTTP and SSE together")
    parser.set_defaults(transport="stdio")
    return parser.parse_args(argv)


if __name__ == "__main__":
    transport = parse_args().transport
    if transport == "stdio":
        mcp.run(transport="stdio")
    else:
        import sys

        import anyio

        problem = check_startup(MCP_HOST, MCP_ALLOWED_HOSTS, MCP_AUTH_TOKEN)
        if problem:
            sys.exit(problem)
        paths = {"streamable-http": "/mcp", "sse": "/sse", "combined": "/mcp and /sse"}[transport]
        print("Serving {} on http://{}:{} ({})".format(
            paths, MCP_HOST, MCP_PORT,
            "bearer token required" if MCP_AUTH_TOKEN else "localhost only, no token"), file=sys.stderr)
        anyio.run(serve_http, transport)
