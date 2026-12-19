# -*- coding: utf-8 -*-
"""Protection for the HTTP transports (--http, --sse, --combined).

The pinned MCP SDK (<1.10) has no DNS-rebinding protection and no auth, so a
web page could reach the server through a rebound hostname, and anyone who can
reach the port could drive Revit. ``HTTPGuard`` wraps the ASGI app and:

* refuses requests whose ``Host`` is not an allowed host (DNS rebinding);
* refuses browser requests whose ``Origin`` is not an allowed host;
* requires ``Authorization: Bearer <MCP_AUTH_TOKEN>`` when a token is set.

``check_startup`` refuses to serve beyond loopback without a token.

Environment:
    MCP_AUTH_TOKEN     bearer token clients must send (required when exposed)
    MCP_ALLOWED_HOSTS  comma-separated extra hostnames, e.g. a tunnel's domain
"""

import hmac
import json
from urllib.parse import urlsplit

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


def hostname_of(host_header):
    """'localhost:8000' -> 'localhost'; '[::1]:8000' -> '::1'; 'localhost.' -> 'localhost'."""
    host = (host_header or "").strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return host.rstrip(".")


def allowed_hosts(bind_host, extra=""):
    """Loopback names, the bind address (unless it is a wildcard), and extras."""
    hosts = set(LOOPBACK_HOSTS)
    if bind_host and bind_host not in ("0.0.0.0", "::"):
        hosts.add(bind_host.lower())
    hosts.update(h.strip().lower() for h in (extra or "").split(",") if h.strip())
    return hosts


def check_startup(bind_host, extra_hosts, token):
    """Return an error message if this configuration would expose Revit unauthenticated."""
    exposed = hostname_of(bind_host) not in LOOPBACK_HOSTS or bool((extra_hosts or "").strip())
    if exposed and not token:
        return (
            "Refusing to start: MCP_HOST={} / MCP_ALLOWED_HOSTS={!r} expose the server "
            "beyond this machine, which would give anyone who reaches it full control "
            "of Revit. Set MCP_AUTH_TOKEN to a long random value and configure your "
            "client to send 'Authorization: Bearer <token>'.".format(bind_host, extra_hosts or "")
        )
    return None


class HTTPGuard(object):
    """ASGI middleware enforcing the Host, Origin and bearer-token checks."""

    def __init__(self, app, hosts, token=None):
        self.app = app
        self.hosts = set(hosts)
        self.token = token or None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":  # no websocket transport: refuse rather than skip the checks
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return None

        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}

        if hostname_of(headers.get("host")) not in self.hosts:
            return await _reject(send, 403, "Host not allowed. Add it to MCP_ALLOWED_HOSTS "
                                            "if this server should answer to that name.")

        origin = headers.get("origin")
        if origin and (urlsplit(origin).hostname or "").lower() not in self.hosts:
            return await _reject(send, 403, "Origin not allowed")

        if self.token:
            scheme, _, supplied = headers.get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(
                    supplied.strip().encode("utf-8"), self.token.encode("utf-8")):
                return await _reject(send, 401, "Missing or invalid bearer token",
                                     [(b"www-authenticate", b"Bearer")])

        return await self.app(scope, receive, send)


async def _reject(send, status, message, extra_headers=()):
    body = json.dumps({"error": message}).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii"))] + list(extra_headers),
    })
    await send({"type": "http.response.body", "body": body})
