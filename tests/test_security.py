# -*- coding: utf-8 -*-
"""Tests for the security controls. No Revit required.

* revit_mcp/auth.py   shared token between the MCP server and the Revit routes
* revit_mcp/paths.py  validation of file paths sent to Revit
* http_guard.py       Host / Origin / bearer checks for the HTTP transports
* main.RevitClient    sends the token, re-reads it after a 401
* execute_revit_code  off unless REVIT_MCP_ALLOW_CODE=1
"""

import asyncio
import inspect
import types

import httpx
import pytest

import main
from http_guard import HTTPGuard, allowed_hosts, check_startup, hostname_of
from revit_mcp import auth, paths
from tools import code_execution_tools


def run(coro):
    return asyncio.run(coro)


def fake_request(**headers):
    return types.SimpleNamespace(headers=headers, data=None)


# --- revit_mcp/auth.py ----------------------------------------------------------

def test_valid_token_is_accepted():
    assert auth.check_request(fake_request(**{"x-revit-mcp-token": "s3cret"}), "s3cret") is None


@pytest.mark.parametrize("headers,status", [
    ({}, 401),
    ({"X-Revit-MCP-Token": "wrong!"}, 401),
    ({"X-Revit-MCP-Token": "s3cre"}, 401),
    ({"X-Revit-MCP-Token": "s3cret", "Origin": "https://evil.example"}, 403),
])
def test_bad_requests_are_refused(headers, status):
    assert auth.check_request(fake_request(**headers), "s3cret")[0] == status


def test_request_without_headers_attribute_is_refused():
    assert auth.check_request(types.SimpleNamespace(), "s3cret")[0] == 401


def test_constant_time_equals():
    assert auth.constant_time_equals("abc", "abc")
    assert not auth.constant_time_equals("abc", "abd")
    assert not auth.constant_time_equals("abc", "")
    assert not auth.constant_time_equals(None, "abc")


def test_token_file_is_created_once_and_reused(tmp_path, monkeypatch):
    monkeypatch.delenv("REVIT_MCP_TOKEN", raising=False)
    path = tmp_path / "sub" / "token"
    first = auth.load_or_create_token(str(path))
    assert len(first) == 64 and path.read_text() == first
    assert auth.load_or_create_token(str(path)) == first


def test_token_env_var_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("REVIT_MCP_TOKEN", "from-env")
    assert auth.load_or_create_token(str(tmp_path / "token")) == "from-env"
    assert not (tmp_path / "token").exists()


def respond(data, status=200):
    """Same signature as pyRevit's routes.make_response(data, status=OK, headers=None)."""
    return ("response", status, data)


def test_guarded_handler_keeps_argument_names_pyrevit_reads():
    def handler(doc, uidoc, request):
        return ("ran", doc, uidoc)

    guarded = auth.guard_handler(handler, "tok", respond)
    assert inspect.getfullargspec(guarded).args == ["doc", "uidoc", "request"]
    ok = guarded(doc="D", uidoc="U", request=fake_request(**{"X-Revit-MCP-Token": "tok"}))
    assert ok == ("ran", "D", "U")
    denied = guarded(doc="D", uidoc="U", request=fake_request())
    assert denied[:2] == ("response", 401)


def test_guard_adds_request_when_handler_lacks_it():
    def handler(doc):
        return "ran"

    guarded = auth.guard_handler(handler, "tok", respond)
    assert inspect.getfullargspec(guarded).args == ["doc", "request"]
    assert guarded(doc=None, request=fake_request(**{"X-Revit-MCP-Token": "tok"})) == "ran"
    assert guarded(doc=None, request=fake_request())[1] == 401


class RecordingAPI(object):
    def __init__(self):
        self.routes = {}

    def route(self, pattern, methods=None):
        def register(func):
            self.routes[pattern] = func
            return func
        return register


def test_guarded_api_protects_everything_but_status():
    inner = RecordingAPI()
    api = auth.GuardedAPI(inner, "tok", respond)

    @api.route("/status/", methods=["GET"])
    def status():
        return "status"

    @api.route("/execute_code/", methods=["POST"])
    def execute_code(doc, request):
        return "executed"

    assert inner.routes["/status/"]() == "status"
    assert inner.routes["/execute_code/"](doc=None, request=fake_request())[1] == 401
    assert execute_code(None, None) == "executed"  # the module keeps the plain function


# --- revit_mcp/paths.py ---------------------------------------------------------

@pytest.mark.parametrize("path", [
    r"\\attacker\share\x.ifc",
    "//attacker/share/x.ifc",
    r"\\?\C:\x.ifc",
    r"\\?\UNC\attacker\share\x.ifc",
    "relative\\x.ifc",
    "/etc/passwd",
    "",
    None,
])
def test_unsafe_paths_are_refused(path):
    normalized, error = paths.check_path(path, allowed=[])
    assert normalized is None and error


def test_local_absolute_path_is_normalized():
    normalized, error = paths.check_path(r"C:\Models\..\Exports\a.ifc", extensions=(".ifc",), allowed=[])
    assert error is None and normalized == r"C:\Exports\a.ifc"


def test_extension_is_enforced():
    assert paths.check_path(r"C:\a.txt", extensions=(".ifc",), allowed=[])[1]


def test_allowed_dirs_restrict_paths():
    allowed = [r"C:\Projects"]
    assert paths.check_path(r"c:\projects\job\a.rvt", allowed=allowed)[1] is None
    assert paths.check_path(r"C:\Projects\..\Windows\a.rvt", allowed=allowed)[1]
    assert paths.check_path(r"C:\ProjectsEvil\a.rvt", allowed=allowed)[1]


def test_allowed_dirs_come_from_env(monkeypatch):
    monkeypatch.setenv("REVIT_MCP_ALLOWED_DIRS", r"D:\Work; E:\Shared")
    assert paths.check_path(r"E:\Shared\a.rvt")[1] is None
    assert paths.check_path(r"C:\a.rvt")[1]


# --- http_guard.py --------------------------------------------------------------

async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def guarded_client(token=None, extra=""):
    app = HTTPGuard(_ok_app, allowed_hosts("127.0.0.1", extra), token)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000")


def status_of(client, **headers):
    async def go():
        async with client:
            return (await client.post("/mcp", headers=headers)).status_code
    return run(go())


def test_loopback_request_passes():
    assert status_of(guarded_client()) == 200


def test_rebound_host_is_refused():
    assert status_of(guarded_client(), host="attacker.example:8000") == 403


def test_foreign_origin_is_refused():
    assert status_of(guarded_client(), origin="https://attacker.example") == 403
    assert status_of(guarded_client(), origin="http://localhost:6274") == 200


def test_bearer_token_is_required_when_set():
    assert status_of(guarded_client(token="t0k")) == 401
    assert status_of(guarded_client(token="t0k"), authorization="Bearer nope") == 401
    assert status_of(guarded_client(token="t0k"), authorization="Bearer t0k") == 200


def test_extra_hosts_for_tunnels():
    assert status_of(guarded_client(token="t", extra="abc.tunnel.example"),
                     host="abc.tunnel.example", authorization="Bearer t") == 200


@pytest.mark.parametrize("host,extra,token,refused", [
    ("127.0.0.1", "", None, False),
    ("localhost", "", None, False),
    ("0.0.0.0", "", None, True),
    ("0.0.0.0", "", "t", False),
    ("127.0.0.1", "abc.tunnel.example", None, True),
])
def test_startup_refuses_exposure_without_token(host, extra, token, refused):
    assert bool(check_startup(host, extra, token)) == refused


def test_hostname_of():
    assert hostname_of("localhost:8000") == "localhost"
    assert hostname_of("[::1]:8000") == "::1"
    assert hostname_of("EXAMPLE.com") == "example.com"


# --- RevitClient token handling -------------------------------------------------

def test_client_sends_token_and_rereads_it_after_401():
    tokens = iter(["old", "new"])
    seen = []

    def handler(request):
        seen.append(request.headers.get(main.TOKEN_HEADER))
        if request.headers.get(main.TOKEN_HEADER) != "new":
            return httpx.Response(401, json={"error": "bad token"})
        return httpx.Response(200, json={"status": "success"})

    client = main.RevitClient("http://revit.test/revit_mcp", token_loader=lambda: next(tokens))
    client._http = httpx.AsyncClient(base_url=client.root, transport=httpx.MockTransport(handler))
    assert run(client.post("/x/", {})) == {"status": "success"}
    assert seen == ["old", "new"]


def test_persistent_401_explains_the_token():
    client = main.RevitClient("http://revit.test/revit_mcp", token_loader=lambda: None)
    client._http = httpx.AsyncClient(
        base_url=client.root,
        transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"error": "Missing token"})))
    text = run(client.get("/model_info/"))
    assert text.startswith("Error: Revit refused") and "Missing token" in text and "token" in text


# --- execute_revit_code gate and annotations ------------------------------------

def call_tool(name, args):
    return run(main.mcp.call_tool(name, args))


def tool_text(result):
    return "".join(getattr(part, "text", "") for part in result)


def test_code_execution_is_off_by_default(monkeypatch):
    from tools.utils import ToolError
    monkeypatch.delenv("REVIT_MCP_ALLOW_CODE", raising=False)
    with pytest.raises(ToolError) as caught:
        call_tool("execute_revit_code", {"code": "print(1)"})
    assert code_execution_tools.DISABLED_MESSAGE in str(caught.value)


def test_code_execution_can_be_enabled(monkeypatch):
    monkeypatch.setenv("REVIT_MCP_ALLOW_CODE", "1")
    assert code_execution_tools.code_execution_enabled()


@pytest.mark.parametrize("name", [
    "execute_revit_code", "delete_elements", "save_document",
    "export_ifc", "link_file", "load_family",
])
def test_destructive_tools_are_annotated(name):
    tool = {t.name: t for t in run(main.mcp.list_tools())}[name]
    assert tool.annotations and tool.annotations.destructiveHint is True


def test_save_document_does_not_overwrite_by_default():
    schema = {t.name: t for t in run(main.mcp.list_tools())}["save_document"].inputSchema
    assert schema["properties"]["overwrite"]["default"] is False



# --- review follow-ups ------------------------------------------------------------

def test_json_404_is_passed_through_not_reported_as_missing_route():
    client = main.RevitClient("http://revit.test/revit_mcp", token_loader=lambda: "t")
    client._http = httpx.AsyncClient(base_url=client.root, transport=httpx.MockTransport(
        lambda r: httpx.Response(404, json={"error": "View 'L9' not found", "available_views": ["Level 1"]})))
    body = run(client.get("/get_view/L9"))
    assert body["error"] == "View 'L9' not found" and body["available_views"] == ["Level 1"]


def test_bearer_scheme_is_case_insensitive_and_trailing_dot_host_ok():
    assert status_of(guarded_client(token="t0k"), authorization="bearer t0k") == 200
    assert status_of(guarded_client(), host="localhost.:8000") == 200


def test_status_tool_reports_a_rejected_token():
    from mcp.server.fastmcp import FastMCP
    from tools.status_tools import register_status_tools
    from tools.utils import ToolError

    async def fake_get(path, ctx=None, timeout=None, params=None):
        if path == "/status/":
            return {"status": "active", "health": "healthy"}
        return "Error: Revit refused the request (HTTP 401): bad token"

    server = FastMCP("t")
    register_status_tools(server, fake_get)
    with pytest.raises(ToolError) as caught:
        run(server.call_tool("get_revit_status", {}))
    assert "Authentication: FAILED" in str(caught.value)


def test_every_tool_is_annotated():
    for tool in run(main.mcp.list_tools()):
        assert tool.annotations is not None, tool.name
        assert tool.annotations.readOnlyHint is not None, tool.name
