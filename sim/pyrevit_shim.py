# -*- coding: utf-8 -*-
"""A stand-in for pyRevit's Routes server, for testing without Revit.

It reproduces the parts of pyRevit Routes the security code depends on,
following pyrevitlib/pyrevit/routes/server (pyRevit master, 2026):

* ``routes.API(name).route(pattern, methods)`` registers handlers;
* the request body is parsed as JSON **only** when Content-Type is
  ``application/json``; otherwise the raw text reaches the handler (this is
  what made the browser text/plain attack possible);
* request headers are exposed case-insensitively as ``request.headers``;
* handler arguments (doc, uidoc, uiapp, request, route params, query params)
  are filled by name from ``inspect`` argspec, like ``modutils.filter_kwargs``;
* handlers run one at a time, like Revit's single API thread.

``install()`` puts a fake ``pyrevit`` package in ``sys.modules`` so the real
``startup.py`` / ``revit_mcp`` modules can be imported unchanged.
"""

import inspect
import json
import re
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

_ROUTES = {}  # (api_name, method) -> [(regex, handler)]
_LOCK = threading.Lock()  # Revit runs API calls on one thread


class Response(object):
    def __init__(self, status=200, data=None, headers=None):
        self.status = status
        self.data = data
        self.headers = headers or {}


def make_response(data, status=200, headers=None):
    return Response(status=status, data=data, headers=headers)


class CaseInsensitiveHeaders(dict):
    def __setitem__(self, key, value):
        super().__setitem__(key.lower(), value)

    def __getitem__(self, key):
        return super().__getitem__(key.lower())

    def get(self, key, default=None):
        return super().get(key.lower(), default)


class Request(object):
    def __init__(self, path, method, data, params, query_params):
        self.path = path
        self.method = method
        self.data = data
        self.params = params
        self.query_params = query_params
        self.headers = CaseInsensitiveHeaders()


def _compile(pattern):
    regex = re.sub(r"<(?:\w+:)?(\w+)>", r"(?P<\1>[^/]+)", pattern)
    return re.compile("^" + regex + "$")


class API(object):
    def __init__(self, name):
        self.name = name

    def route(self, pattern, methods=["GET"]):  # noqa: B006 (pyRevit's signature)
        def register(func):
            for method in methods:
                _ROUTES.setdefault((self.name, method), []).append((_compile(pattern), func))
            return func
        return register


def install(document):
    """Register fake ``pyrevit``, ``pyrevit.routes`` and ``pyrevit.revit`` modules."""
    pyrevit = types.ModuleType("pyrevit")
    routes = types.ModuleType("pyrevit.routes")
    routes.API = API
    routes.Response = Response
    routes.make_response = make_response
    revit = types.ModuleType("pyrevit.revit")
    revit.doc = document
    pyrevit.routes = routes
    pyrevit.revit = revit
    # No pyrevit.DB: route modules that need the Revit API fail to import, as
    # they would without Revit, and the simulator supplies its own versions.
    sys.modules.update({"pyrevit": pyrevit, "pyrevit.routes": routes, "pyrevit.revit": revit})


def _call(handler, request, document, route_params):
    available = {"request": request, "doc": document, "uidoc": None, "uiapp": None}
    available.update(request.query_params)
    available.update(route_params)
    names = inspect.getfullargspec(handler).args
    with _LOCK:
        return handler(**{n: available.get(n) for n in names})


def make_handler_class(document, on_request, extra_get=None):
    """Build the HTTP handler. ``on_request(info)`` sees every revit route call;
    ``extra_get(path_with_query)`` may serve non-route pages, returning
    (status, body, content_type)."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body, content_type="application/json", headers=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _route(self, method):
            url = urlsplit(self.path)
            parts = url.path.lstrip("/").split("/", 1)
            if method == "GET" and extra_get:
                served = extra_get(self.path)
                if served:
                    return self._send(*served)
            if len(parts) < 2:
                return self._send(404, b'{"error": "no api"}')
            api_name, path = parts[0], "/" + parts[1]

            data = None
            length = self.headers.get("content-length")
            if length and length.isdigit():
                data = self.rfile.read(int(length)).decode("utf-8", "replace")
                content_type = (self.headers.get("content-type") or "").split(";")[0].strip()
                if content_type == "application/json":
                    data = json.loads(data)

            query = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(url.query).items()}
            for regex, handler in _ROUTES.get((api_name, method), []):
                match = regex.match(unquote(path)) or regex.match(path)
                if match:
                    break
            else:
                on_request({"method": method, "path": path, "status": 404, "headers": dict(self.headers)})
                return self._send(404, json.dumps({"error": "route not found"}).encode())

            request = Request(path, method, data, match.groupdict(), query)
            for key, value in self.headers.items():
                request.headers[key] = value
            try:
                result = _call(handler, request, document, match.groupdict())
            except Exception as exc:  # pyRevit returns handler exceptions as 500
                result = Response(500, {"error": "{}: {}".format(type(exc).__name__, exc)})
            if not isinstance(result, Response):
                result = Response(200, result)
            on_request({"method": method, "path": path, "status": result.status,
                        "headers": dict(self.headers), "data": data, "response": result.data})
            body = json.dumps(result.data, default=str).encode("utf-8")
            self._send(result.status, body, headers=result.headers)

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

    return Handler


def serve(port, handler_class):
    server = ThreadingHTTPServer(("127.0.0.1", port), handler_class)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server
