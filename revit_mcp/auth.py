# -*- coding: UTF-8 -*-
"""Shared-secret authentication for the revit-mcp routes.

pyRevit Routes has no authentication of its own: anything that can reach the
port (another local process, or a web page in a browser on this machine) could
drive Revit. Every route except the public ones therefore requires the header

    X-Revit-MCP-Token: <token>

The token is read from the ``REVIT_MCP_TOKEN`` environment variable when set,
otherwise from a file (``REVIT_MCP_TOKEN_FILE``, default
``%APPDATA%\\revit-mcp\\token``) that is created with a random value on first
load. The MCP server reads the same file. Delete it and reload pyRevit to rotate.

Requests that carry an ``Origin`` header come from a browser and are refused
outright: the MCP server never sends one.

Runs under IronPython 2.7 inside Revit and CPython in tests: no Python 3 syntax.
"""

import binascii
import logging
import os

logger = logging.getLogger(__name__)

TOKEN_HEADER = "X-Revit-MCP-Token"
TOKEN_ENV = "REVIT_MCP_TOKEN"
TOKEN_FILE_ENV = "REVIT_MCP_TOKEN_FILE"
# Routes reachable without the token: a browser health check only.
PUBLIC_ROUTES = ("/status/",)


def default_token_path():
    """Where the token lives unless REVIT_MCP_TOKEN_FILE says otherwise."""
    explicit = os.environ.get(TOKEN_FILE_ENV)
    if explicit:
        return explicit
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "revit-mcp", "token")


def load_or_create_token(path=None):
    """Return the shared token, creating the token file on first use."""
    from_env = (os.environ.get(TOKEN_ENV) or "").strip()
    if from_env:
        return from_env

    path = path or default_token_path()
    if os.path.exists(path):
        with open(path, "r") as handle:
            token = handle.read().strip()
        if token:
            return token

    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    token = binascii.hexlify(os.urandom(32)).decode("ascii")
    with open(path, "w") as handle:
        handle.write(token)
    logger.info("Created revit-mcp token file at %s", path)
    return token


def constant_time_equals(a, b):
    """Compare two strings without leaking where they first differ."""
    a = a or ""
    b = b or ""
    if len(a) != len(b):
        return False
    result = 0
    for x, y in zip(a, b):
        result |= ord(x) ^ ord(y)
    return result == 0


def _header(request, name):
    """Read a request header, ignoring the case of its name."""
    headers = getattr(request, "headers", None)
    if not headers:
        return None
    wanted = name.lower()
    try:
        items = headers.items()
    except Exception:
        return None
    for key, value in items:
        if str(key).lower() == wanted:
            return value
    return None


def check_request(request, token):
    """Return None when the request may proceed, else ``(status, message)``."""
    if _header(request, "Origin"):
        return 403, "Browser requests are not accepted by revit-mcp routes."
    supplied = _header(request, TOKEN_HEADER)
    if not supplied or not constant_time_equals(str(supplied).strip(), token):
        return 401, (
            "Missing or invalid {} header. The MCP server reads the token from "
            "{} (or the {} environment variable); make sure both sides use the "
            "same one.".format(TOKEN_HEADER, default_token_path(), TOKEN_ENV)
        )
    return None


def guard_handler(func, token, respond):
    """Wrap a route handler so it runs only for authenticated requests.

    pyRevit decides what to pass a handler (doc, uidoc, uiapp, request, route
    params) from the argument names that ``inspect.getargspec`` reports, so the
    wrapper is generated with exactly the same argument names, plus ``request``
    if the handler did not ask for it.

    ``respond(data, status=...)`` builds the denial response: pyRevit's
    ``routes.make_response(data, status=OK, headers=None)`` inside Revit.
    """
    import inspect

    # getargspec is what pyRevit uses under IronPython 2.7; it no longer
    # exists in CPython 3.11+, where the tests run.
    argspec = getattr(inspect, "getfullargspec", None) or inspect.getargspec
    arg_names = list(argspec(func)[0])
    wrapper_args = list(arg_names)
    if "request" not in wrapper_args:
        wrapper_args.append("request")

    source = (
        "def {name}({params}):\n"
        "    denied = _check(request, _token)\n"
        "    if denied is not None:\n"
        "        return _respond({{'error': denied[1]}}, status=denied[0])\n"
        "    return _func({call})\n"
    ).format(
        name="guarded_" + func.__name__,
        params=", ".join(wrapper_args),
        call=", ".join("{0}={0}".format(n) for n in arg_names),
    )
    namespace = {"_check": check_request, "_token": token,
                 "_respond": respond, "_func": func}
    exec(source, namespace)
    wrapper = namespace["guarded_" + func.__name__]
    wrapper.__doc__ = func.__doc__
    return wrapper


class GuardedAPI(object):
    """A pyRevit ``routes.API`` whose routes all require the shared token.

    Route modules call ``api.route(...)`` as usual; nothing in them changes.
    """

    def __init__(self, api, token, respond, public_routes=PUBLIC_ROUTES):
        self._api = api
        self._token = token
        self._respond = respond
        self._public = tuple(public_routes)

    def route(self, pattern, methods=None):
        register = self._api.route(pattern, methods=methods or ["GET"])

        def decorator(func):
            if pattern in self._public:
                register(func)
            else:
                register(guard_handler(func, self._token, self._respond))
            return func

        return decorator

    def __getattr__(self, name):
        return getattr(self._api, name)
