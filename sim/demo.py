# -*- coding: utf-8 -*-
"""Drive the real MCP server against the Revit simulator, then attack it.

Start the simulator first (sim/revit_sim.py), open the viewer, then:

    uv run python sim/demo.py              # build a building, then run the security checks
    uv run python sim/demo.py --delay 0    # no pauses between steps
    uv run python sim/demo.py --only security

Part 1 builds a small two-storey office through MCP tool calls, exactly as an
AI client would (main.py is started over stdio with the official MCP client).
Part 2 checks every security fix and writes sim/.state/report.md.
"""

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import time

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
STATE = os.path.join(HERE, ".state")
TOKEN_FILE = os.path.join(STATE, "token")
OUTPUT = os.path.join(STATE, "output")
REVIT = "http://127.0.0.1:48884/revit_mcp"   # not localhost: ~2 s per call on Windows
SIM = "http://127.0.0.1:48884/sim"


def p(x, y, z=0):
    return {"x": x, "y": y, "z": z}


def rect(x0, y0, x1, y1):
    pts = [p(x0, y0), p(x1, y0), p(x1, y1), p(x0, y1)]
    return [{"p0": pts[i], "p1": pts[(i + 1) % 4]} for i in range(4)]


def walls(level, height, x0, y0, x1, y1, partition_x=None):
    corners = [p(x0, y0), p(x1, y0), p(x1, y1), p(x0, y1)]
    out = [{"element_type": "wall", "start_point": corners[i], "end_point": corners[(i + 1) % 4],
            "level_name": level, "height": height, "type_name": "Generic - 200mm"} for i in range(4)]
    if partition_x is not None:
        out.append({"element_type": "wall", "start_point": p(partition_x, y0),
                    "end_point": p(partition_x, y1), "level_name": level, "height": height,
                    "type_name": "Interior - 100mm Partition"})
    return out


# A 12 m x 8 m two-storey office, all in millimetres.
BUILD_STEPS = [
    ("Check Revit is answering", "get_revit_status", {}),
    ("Create three levels", "create_level", {"levels": [
        {"name": "Level 1", "elevation": 0},
        {"name": "Level 2", "elevation": 3500},
        {"name": "Roof", "elevation": 7000}]}),
    ("Lay out the structural grid", "create_grid", {"grids": [
        {"name": n, "start_point": p(x, -1500), "end_point": p(x, 9500)}
        for n, x in (("1", 0), ("2", 6000), ("3", 12000))] + [
        {"name": n, "start_point": p(-1500, y), "end_point": p(13500, y)}
        for n, y in (("A", 0), ("B", 8000))]}),
    ("Ground-floor slab", "create_surface_based_element", {"elements": [
        {"element_type": "floor", "boundary": rect(0, 0, 12000, 8000), "level_name": "Level 1"}]}),
    ("Ground-floor walls + partition", "create_line_based_element",
     {"elements": walls("Level 1", 3500, 0, 0, 12000, 8000, partition_x=6000)}),
    ("First-floor slab", "create_surface_based_element", {"elements": [
        {"element_type": "floor", "boundary": rect(0, 0, 12000, 8000), "level_name": "Level 2"}]}),
    ("First-floor walls + partition", "create_line_based_element",
     {"elements": walls("Level 2", 3500, 0, 0, 12000, 8000, partition_x=7000)}),
    ("Roof", "create_surface_based_element", {"elements": [
        {"element_type": "roof", "boundary": rect(-300, -300, 12300, 8300), "level_name": "Roof"}]}),
    ("Front entrance door", "place_family",
     {"family_name": "Single-Flush", "type_name": "0915 x 2134mm", "x": 3000, "y": 0, "level_name": "Level 1"}),
    ("Door through the partition", "place_family",
     {"family_name": "Single-Flush", "x": 6000, "y": 5500, "level_name": "Level 1"}),
    ("Ground-floor windows", "place_family",
     {"family_name": "Fixed", "x": 9000, "y": 0, "level_name": "Level 1"}),
    ("", "place_family", {"family_name": "Fixed", "x": 9000, "y": 8000, "level_name": "Level 1"}),
    ("", "place_family", {"family_name": "Fixed", "x": 3000, "y": 8000, "level_name": "Level 1"}),
    ("First-floor windows", "place_family", {"family_name": "Fixed", "x": 2000, "y": 0, "level_name": "Level 2"}),
    ("", "place_family", {"family_name": "Fixed", "x": 5000, "y": 0, "level_name": "Level 2"}),
    ("", "place_family", {"family_name": "Fixed", "x": 9500, "y": 0, "level_name": "Level 2"}),
    ("", "place_family", {"family_name": "Fixed", "x": 12000, "y": 4000, "level_name": "Level 2"}),
    ("", "place_family", {"family_name": "Fixed", "x": 0, "y": 4000, "level_name": "Level 2"}),
    ("Rooms", "create_room", {"level_name": "Level 1", "name": "Lobby", "number": "101",
                              "location": {"x": 3000, "y": 4000}}),
    ("", "create_room", {"level_name": "Level 1", "name": "Office", "number": "102",
                         "location": {"x": 9000, "y": 4000}}),
    ("", "create_room", {"level_name": "Level 2", "name": "Studio", "number": "201",
                         "location": {"x": 3500, "y": 4000}}),
    ("", "create_room", {"level_name": "Level 2", "name": "Meeting", "number": "202",
                         "location": {"x": 9500, "y": 4000}}),
    ("A desk in the office", "place_family",
     {"family_name": "Desk", "x": 9000, "y": 5800, "level_name": "Level 1"}),
    ("Read the model back", "get_revit_model_info", {}),
]


def text_of(result):
    return "".join(getattr(c, "text", "") for c in result.content).strip()


def short(text, n=160):
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 3] + "..."


def server_params():
    env = dict(os.environ)
    env["REVIT_MCP_TOKEN_FILE"] = TOKEN_FILE
    for name in ("REVIT_MCP_TOKEN", "REVIT_MCP_ALLOW_CODE"):
        env.pop(name, None)
    return StdioServerParameters(command=sys.executable, args=[os.path.join(REPO, "main.py")],
                                 env=env, cwd=REPO)


def sim_state():
    return httpx.get(SIM + "/state", timeout=5).json()


def count(kind):
    return sum(1 for e in sim_state()["elements"] if e["kind"] == kind)


async def build(session, delay):
    print("\n=== Part 1: building through MCP tools (watch the viewer) ===\n")
    for title, tool, args in BUILD_STEPS:
        result = await session.call_tool(tool, args)
        text = text_of(result)
        mark = "x" if result.isError or text.startswith("Error") else "+"
        print("  [{}] {:<32} {:<30} {}".format(mark, title or "", tool, short(text, 90)))
        if title:
            await asyncio.sleep(delay)


class Checks(object):
    def __init__(self):
        self.rows = []

    def add(self, area, name, passed, evidence):
        self.rows.append((area, name, passed, evidence))
        print("  [{}] {:<10} {}\n         {}".format("PASS" if passed else "FAIL", area, name, short(evidence, 150)))


def test_label(name=None, expect="refused"):
    """Tell the simulator which check the next requests belong to (shown in the viewer)."""
    params = {"name": name, "expect": expect} if name else {}
    httpx.get(SIM + "/test", params=params, timeout=5)


def post_raw(path, body, headers):
    try:
        r = httpx.post(REVIT + path, content=body, headers=headers, timeout=10)
        return r.status_code, r.text
    except httpx.HTTPError as exc:
        return None, str(exc)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.3)
    return False


async def security(session, checks):
    print("\n=== Part 2: security checks ===\n")
    secured = sim_state()["secured"]
    print("  Simulator mode: {}\n".format("SECURED" if secured else "INSECURE (routes like master)"))
    token = open(TOKEN_FILE).read().strip()

    # --- Fix 2: execute_revit_code is opt-in
    before = len(sim_state()["events"])
    text = text_of(await session.call_tool("execute_revit_code", {"code": "print(doc.Title)"}))
    reached = len(sim_state()["events"]) - before
    checks.add("Fix 2", "execute_revit_code refused without REVIT_MCP_ALLOW_CODE=1",
               "disabled" in text and reached == 0,
               "tool answered: '{}'; requests that reached Revit: {}".format(short(text, 70), reached))

    # --- Fix 2: destructive annotations
    tools = {t.name: t for t in (await session.list_tools()).tools}
    flagged = [n for n in ("execute_revit_code", "delete_elements", "save_document", "export_ifc",
                           "link_file", "load_family")
               if tools[n].annotations and tools[n].annotations.destructiveHint]
    checks.add("Fix 2", "destructive tools carry destructiveHint", len(flagged) == 6, ", ".join(flagged))

    # --- Fix 2: path validation (real revit_mcp/paths.py inside the simulator)
    test_label("bad file paths must be refused")
    for label, path, expect in [
        ("network (UNC) path refused", r"\\attacker-pc\share\steal.rvt", "Network (UNC)"),
        ("relative path refused", r"models\x.rvt", "absolute local path"),
        ("wrong extension refused", os.path.join(OUTPUT, "x.exe"), "must end in"),
    ]:
        text = text_of(await session.call_tool("save_document", {"file_path": path}))
        checks.add("Fix 2", "save_document: " + label, expect in text, short(text, 120))

    test_label()
    target = os.path.join(OUTPUT, "Demo Office.rvt")
    if os.path.exists(target):
        os.remove(target)
    first = text_of(await session.call_tool("save_document", {"file_path": target}))
    test_label("existing file must not be overwritten without overwrite=true")
    second = text_of(await session.call_tool("save_document", {"file_path": target}))
    test_label()
    third = text_of(await session.call_tool("save_document", {"file_path": target, "overwrite": True}))
    checks.add("Fix 2", "save_document to a local path works", "saved" in first.lower(), short(first, 120))
    checks.add("Fix 2", "existing file not overwritten by default", "already exists" in second,
               short(second, 120))
    checks.add("Fix 2", "overwrite=true replaces it", "saved" in third.lower(), short(third, 120))
    ifc = text_of(await session.call_tool("export_ifc", {"file_path": os.path.join(OUTPUT, "Demo Office.ifc")}))
    checks.add("Fix 2", "export_ifc to a local path works", "Exported IFC" in ifc, short(ifc, 120))

    # --- Fix 1: the Revit routes need the token; browsers are refused
    levels_before = count("level")
    test_label("requests without the right token / from a browser must be blocked")
    status, text = post_raw("/create_level/", json.dumps({"levels": [{"name": "Intruder", "elevation": 9000}]}),
                            {"Content-Type": "application/json"})
    checks.add("Fix 1", "local process without token is refused (401)",
               status == 401 and count("level") == levels_before, "HTTP {}: {}".format(status, short(text, 110)))

    status, text = post_raw("/create_level/", json.dumps({"levels": [{"name": "Intruder", "elevation": 9000}]}),
                            {"Content-Type": "application/json", "X-Revit-MCP-Token": "0" * 64})
    checks.add("Fix 1", "wrong token is refused (401)",
               status == 401 and count("level") == levels_before, "HTTP {}".format(status))

    status, text = post_raw("/execute_code/", json.dumps({"code": "import os; os.system('calc')"}),
                            {"Content-Type": "text/plain", "Origin": "http://localhost:48886"})
    checks.add("Fix 1", "browser text/plain attack on /execute_code/ is refused",
               status in (401, 403) and "would_execute" not in text, "HTTP {}: {}".format(status, short(text, 110)))

    status, text = post_raw("/create_level/", json.dumps({"levels": [{"name": "Intruder", "elevation": 9000}]}),
                            {"Content-Type": "application/json", "X-Revit-MCP-Token": token,
                             "Origin": "http://evil.example"})
    checks.add("Fix 1", "browser request is refused even with the token (403)",
               status == 403 and count("level") == levels_before, "HTTP {}".format(status))

    test_label()
    r = httpx.get(REVIT + "/status/", timeout=5)
    checks.add("Fix 1", "/status/ stays public for browser health checks", r.status_code == 200,
               "HTTP {}".format(r.status_code))

    window = next(e for e in sim_state()["elements"] if e["kind"] == "window" and e["level"] == "Level 2")
    text = text_of(await session.call_tool("delete_elements", {"element_ids": [window["id"]]}))
    checks.add("Fix 1", "MCP server (has token) still works: delete a window", "Deleted 1" in text, short(text, 100))

    # --- Fix 3: HTTP transports
    exposed = subprocess.run([sys.executable, os.path.join(REPO, "main.py"), "--http"], cwd=REPO,
                             env=dict(os.environ, MCP_HOST="0.0.0.0", MCP_PORT=str(free_port())),
                             capture_output=True, text=True, timeout=60)
    checks.add("Fix 3", "refuses to listen on 0.0.0.0 without MCP_AUTH_TOKEN",
               exposed.returncode != 0 and "Refusing to start" in exposed.stderr,
               short(exposed.stderr.strip().splitlines()[-1] if exposed.stderr.strip() else "exit {}".format(exposed.returncode), 120))

    port = free_port()
    proc = subprocess.Popen([sys.executable, os.path.join(REPO, "main.py"), "--http"], cwd=REPO,
                            env=dict(os.environ, MCP_PORT=str(port), MCP_AUTH_TOKEN="demo-bearer-token",
                                     REVIT_MCP_TOKEN_FILE=TOKEN_FILE),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_port(port)
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                           "clientInfo": {"name": "demo", "version": "1"}}}
        base = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        url = "http://127.0.0.1:{}/mcp/".format(port)
        no_auth = httpx.post(url, json=init, headers=base, timeout=10).status_code
        with_auth = httpx.post(url, json=init, headers=dict(base, Authorization="Bearer demo-bearer-token"),
                               timeout=10).status_code
        rebound = httpx.post(url, json=init, headers=dict(base, Authorization="Bearer demo-bearer-token",
                                                          Host="attacker.example"), timeout=10).status_code
        foreign = httpx.post(url, json=init, headers=dict(base, Authorization="Bearer demo-bearer-token",
                                                          Origin="https://attacker.example"), timeout=10).status_code
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    checks.add("Fix 3", "HTTP transport: no bearer token -> 401", no_auth == 401, "HTTP {}".format(no_auth))
    checks.add("Fix 3", "HTTP transport: correct bearer token -> 200", with_auth == 200, "HTTP {}".format(with_auth))
    checks.add("Fix 3", "HTTP transport: DNS-rebinding Host -> 403", rebound == 403, "HTTP {}".format(rebound))
    checks.add("Fix 3", "HTTP transport: foreign Origin -> 403", foreign == 403, "HTTP {}".format(foreign))
    return secured


def write_report(checks, secured):
    passed = sum(1 for row in checks.rows if row[2])
    lines = [
        "# Security check report (simulator)",
        "",
        "Run: {}  ·  simulator mode: **{}**  ·  **{} / {} passed**".format(
            time.strftime("%Y-%m-%d %H:%M"), "secured" if secured else "INSECURE", passed, len(checks.rows)),
        "",
        "Real code under test: main.py, tools/, http_guard.py, startup.py, revit_mcp/auth.py, "
        "revit_mcp/paths.py, revit_mcp/status.py. Simulated: pyRevit Routes and the Revit model.",
        "",
        "| Fix | Check | Result | Evidence |",
        "|---|---|---|---|",
    ]
    for area, name, ok, evidence in checks.rows:
        lines.append("| {} | {} | {} | {} |".format(area, name, "PASS" if ok else "**FAIL**",
                                                   short(evidence, 140).replace("|", "\\|")))
    path = os.path.join(STATE, "report.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    print("\n{} / {} checks passed. Report: {}".format(passed, len(checks.rows), path))
    return passed == len(checks.rows)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay", type=float, default=1.2, help="seconds between build steps")
    parser.add_argument("--only", choices=("build", "security"))
    parser.add_argument("--no-reset", action="store_true", help="keep the current model")
    args = parser.parse_args()

    try:
        sim_state()
    except httpx.HTTPError:
        sys.exit("The simulator is not running. Start it with: uv run python sim/revit_sim.py")
    if not args.no_reset and args.only != "security":
        httpx.get(SIM + "/reset", timeout=5)
    os.makedirs(OUTPUT, exist_ok=True)

    # The MCP server's own INFO logging goes to a file, not the console.
    errlog = open(os.path.join(STATE, "mcp-server.log"), "w", encoding="utf-8")
    async with stdio_client(server_params(), errlog=errlog) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            if args.only != "security":
                await build(session, args.delay)
            if args.only != "build":
                checks = Checks()
                secured = await security(session, checks)
                return write_report(checks, secured)
    return True


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
