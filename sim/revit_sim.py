# -*- coding: utf-8 -*-
"""Revit simulator: test the MCP server and its security without Revit.

    uv run python sim/revit_sim.py              # secured (the hardening branch)
    uv run python sim/revit_sim.py --insecure   # routes without the token check,
                                                # i.e. how master behaves

What is real and what is simulated:

* REAL: startup.py (token loading, GuardedAPI wiring), revit_mcp/auth.py,
  revit_mcp/paths.py, revit_mcp/status.py, and the whole MCP server (main.py,
  tools/) that talks to this process exactly as it talks to Revit.
* SIMULATED: pyRevit Routes (see pyrevit_shim.py) and the Revit model. The
  routes below accept the same payloads as revit_mcp/*.py and keep a simple
  in-memory model (mm units) instead of calling the Revit API.
  /execute_code/ NEVER runs code: it only records what Revit would have run.

Pages:
    http://localhost:48884/viewer/   live 3D view of the model + request log
    http://localhost:48886/          "attacker" page that tries the browser attack
"""

import argparse
import json
import math
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
STATE = os.path.join(HERE, ".state")
TOKEN_FILE = os.path.join(STATE, "token")
OUTPUT_DIR = os.path.join(STATE, "output")

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import pyrevit_shim  # noqa: E402


class Document(object):
    Title = "Simulated Project.rvt"
    PathName = ""


DOC = Document()
MODEL = {"version": 0, "elements": {}, "next_id": 100000}
EVENTS = []
EVENT_LOCK = threading.Lock()
SETTINGS = {"secured": True, "token": None}
# Label set by demo.py around each security check, so the viewer can show
# deliberately refused requests as passing tests rather than failures.
CURRENT_TEST = {"name": None, "expect": None}


# --- model helpers --------------------------------------------------------------

def bump():
    MODEL["version"] += 1


def add(kind, **props):
    eid = MODEL["next_id"]
    MODEL["next_id"] += 1
    MODEL["elements"][eid] = dict(props, id=eid, kind=kind)
    bump()
    return eid


def of_kind(*kinds):
    return [e for e in MODEL["elements"].values() if e["kind"] in kinds]


def level_by_name(name):
    levels = sorted(of_kind("level"), key=lambda l: l["elevation"])
    if not levels:
        return None
    if not name:
        return levels[0]
    for level in levels:
        if level["name"].lower() == str(name).lower():
            return level
    return None


def body(request):
    data = request.data
    if isinstance(data, str):
        data = json.loads(data or "{}")
    return data or {}


def ok(message, **data):
    return pyrevit_shim.make_response(dict({"status": "success", "message": message}, **data))


def fail(message, status=400):
    return pyrevit_shim.make_response({"error": message}, status=status)


def pt(p):
    return {"x": float(p.get("x", 0)), "y": float(p.get("y", 0)), "z": float(p.get("z", 0))}


def arc_points(a, b, m, step_deg=6.0):
    """Points along the circular arc from a to b through m (plan only; z from a).

    Mirrors DB.Arc.Create(start, end, pointOnArc). Raises ValueError for
    collinear points, as Revit does.
    """
    ax, ay, bx, by, mx, my = a["x"], a["y"], b["x"], b["y"], m["x"], m["y"]
    d = 2 * (ax * (by - my) + bx * (my - ay) + mx * (ay - by))
    if abs(d) < 1e-6:
        raise ValueError("arc points are collinear")
    ux = ((ax * ax + ay * ay) * (by - my) + (bx * bx + by * by) * (my - ay) + (mx * mx + my * my) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (mx - bx) + (bx * bx + by * by) * (ax - mx) + (mx * mx + my * my) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    t0, t1, tm = (math.atan2(q[1] - uy, q[0] - ux) for q in ((ax, ay), (bx, by), (mx, my)))
    sweep = (t1 - t0) % (2 * math.pi)            # counter-clockwise sweep a -> b
    if (tm - t0) % (2 * math.pi) > sweep:         # m is not on it: go clockwise instead
        sweep -= 2 * math.pi
    n = max(2, int(abs(math.degrees(sweep)) / step_deg) + 1)
    z = a.get("z", 0)
    return [{"x": ux + r * math.cos(t0 + sweep * i / n), "y": uy + r * math.sin(t0 + sweep * i / n), "z": z}
            for i in range(n + 1)]


def path_of(wall):
    """A wall's plan polyline: two points, or many for an arc."""
    return wall.get("path") or [wall["start"], wall["end"]]


def dist_point_path(p, path):
    """(distance, point on path, (a, b) piece) for the closest piece of a polyline."""
    best = None
    for a, b in zip(path, path[1:]):
        d, t = dist_point_segment(p, a, b)
        if best is None or d < best[0]:
            best = (d, {"x": a["x"] + t * (b["x"] - a["x"]), "y": a["y"] + t * (b["y"] - a["y"]), "z": 0})
    return best


def dist_point_segment(p, a, b):
    ax, ay, bx, by = a["x"], a["y"], b["x"], b["y"]
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy or 1e-9
    t = max(0.0, min(1.0, ((p["x"] - ax) * dx + (p["y"] - ay) * dy) / length2))
    return math.hypot(p["x"] - (ax + t * dx), p["y"] - (ay + t * dy)), t


# --- routes (same paths and payloads as revit_mcp/*.py) ---------------------------

def register_sim_routes(api):

    @api.route("/model_info/", methods=["GET"])
    def model_info(doc):
        counts = {}
        for e in MODEL["elements"].values():
            counts[e["kind"]] = counts.get(e["kind"], 0) + 1
        levels = [{"name": l["name"], "elevation_mm": l["elevation"], "id": l["id"]}
                  for l in sorted(of_kind("level"), key=lambda l: l["elevation"])]
        return ok("Model '{}' (simulated)".format(doc.Title), element_counts=counts, levels=levels)

    @api.route("/model_statistics/", methods=["GET"])
    def model_statistics(doc):
        walls = of_kind("wall")
        total = sum(math.hypot(w["end"]["x"] - w["start"]["x"], w["end"]["y"] - w["start"]["y"])
                    for w in walls)
        return ok("Model statistics (simulated)", total_elements=len(MODEL["elements"]),
                  wall_count=len(walls), total_wall_length_m=round(total / 1000.0, 2))

    @api.route("/list_levels/", methods=["GET"])
    def list_levels(doc):
        return ok("{} levels".format(len(of_kind("level"))), levels=[
            {"id": l["id"], "name": l["name"], "elevation_mm": l["elevation"]}
            for l in sorted(of_kind("level"), key=lambda l: l["elevation"])])

    @api.route("/create_level/", methods=["POST"])
    def create_level(doc, request):
        created = []
        for spec in body(request).get("levels", []):
            name = spec.get("name") or "Level {}".format(len(of_kind("level")) + 1)
            if level_by_name(name) and level_by_name(name)["name"].lower() == name.lower():
                return fail("A level named '{}' already exists".format(name))
            created.append({"id": add("level", name=name, elevation=float(spec["elevation"])),
                            "name": name})
        return ok("Created {} level(s)".format(len(created)), levels=created)

    @api.route("/create_grid/", methods=["POST"])
    def create_grid(doc, request):
        created = []
        for i, spec in enumerate(body(request).get("grids", [])):
            name = spec.get("name") or chr(ord("A") + len(of_kind("grid")))
            created.append({"id": add("grid", name=name, start=pt(spec["start_point"]),
                                      end=pt(spec["end_point"])), "name": name})
        return ok("Created {} grid(s)".format(len(created)), grids=created)

    @api.route("/create_line/", methods=["POST"])
    def create_line(doc, request):
        created = []
        for spec in body(request).get("elements", []):
            kind = (spec.get("element_type") or "wall").lower()
            if kind not in ("wall", "beam"):
                return fail("element_type must be 'wall' or 'beam'")
            level = level_by_name(spec.get("level_name"))
            if not level:
                return fail("Level not found: {}".format(spec.get("level_name")))
            start, end = pt(spec["start_point"]), pt(spec["end_point"])
            path = None
            if spec.get("mid_point"):
                try:
                    path = arc_points(start, end, pt(spec["mid_point"]))
                except ValueError:
                    return fail("invalid arc: mid_point must not lie on the line from start to end")
            eid = add(kind, level=level["name"], base=level["elevation"] + float(spec.get("offset", 0)),
                      start=start, end=end, path=path,
                      height=float(spec.get("height", 3000)),
                      type_name=spec.get("type_name") or "Generic - 200mm",
                      name=spec.get("name"))
            created.append({"id": eid, "element_type": kind, "level": level["name"]})
        return ok("Created {} element(s)".format(len(created)), elements=created)

    @api.route("/create_surface/", methods=["POST"])
    def create_surface(doc, request):
        created = []
        for spec in body(request).get("elements", []):
            kind = (spec.get("element_type") or "floor").lower()
            if kind not in ("floor", "roof", "ceiling"):
                return fail("element_type must be floor, roof or ceiling")
            boundary = spec.get("boundary") or []
            if len(boundary) < 3 and not any(seg.get("mid") for seg in boundary):
                return fail("boundary needs at least 3 segments, or 2 when one is an arc")
            level = level_by_name(spec.get("level_name"))
            if not level:
                return fail("Level not found: {}".format(spec.get("level_name")))
            points = []
            for seg in boundary:
                if seg.get("mid"):
                    try:
                        points.extend(arc_points(pt(seg["p0"]), pt(seg["p1"]), pt(seg["mid"]))[:-1])
                    except ValueError:
                        return fail("invalid arc segment: mid must not lie on the line p0-p1")
                else:
                    points.append(pt(seg["p0"]))
            eid = add(kind, level=level["name"],
                      elevation=level["elevation"] + float(spec.get("offset", 0)),
                      points=points, type_name=spec.get("type_name") or kind.title(),
                      slope=spec.get("slope"),
                      gables=[i for i, seg in enumerate(boundary) if seg.get("defines_slope") is False],
                      edges=len(boundary), name=spec.get("name"))
            created.append({"id": eid, "element_type": kind, "level": level["name"]})
        return ok("Created {} element(s)".format(len(created)), elements=created)

    @api.route("/create_room/", methods=["POST"])
    def create_room(doc, request):
        data = body(request)
        level = level_by_name(data.get("level_name"))
        if not level:
            return fail("Level not found: {}".format(data.get("level_name")))
        location = pt(data.get("location") or {"x": 0, "y": 0})
        eid = add("room", level=level["name"], elevation=level["elevation"], location=location,
                  name=data.get("name") or "Room", number=data.get("number") or "")
        return ok("Created room '{}'".format(data.get("name") or "Room"), room_id=eid)

    @api.route("/list_families/", methods=["GET"])
    def list_families(doc):
        return ok("Loaded families (simulated)", families=[
            {"family_name": "Single-Flush", "category": "Doors",
             "types": ["0915 x 2134mm", "1100 x 2800mm Panelled", "1800 x 4500mm Great Door"]},
            {"family_name": "Fixed", "category": "Windows",
             "types": ["1200 x 1200mm", "1000 x 1800mm Sash", "1100 x 2600mm Sash", "1000 x 1500mm Sash",
                       "1500 x 6000mm Lancet", "1500 x 9000mm Lancet", "3000 x 9000mm Great West Window",
                       "1200 x 2400mm Arched"]},
            {"family_name": "Desk", "category": "Furniture", "types": ["1525 x 762mm"]},
            {"family_name": "Column - Round", "category": "Columns",
             "types": ["Ionic", "Doric", "Plain"], "parameters": ["Height", "Diameter"]},
            {"family_name": "Dome", "category": "Generic Models",
             "types": ["Hemispherical", "Onion"], "parameters": ["Diameter"]},
        ])

    @api.route("/place_family/", methods=["POST"])
    def place_family(doc, request):
        data = body(request)
        family = data.get("family_name") or ""
        lower = family.lower()
        category = ("door" if "door" in lower or "flush" in lower
                    else "window" if "window" in lower or "fixed" in lower
                    else "column" if "column" in lower
                    else "dome" if "dome" in lower else "furniture")
        level = level_by_name(data.get("level_name"))
        if not level:
            return fail("Level not found: {}".format(data.get("level_name")))
        location = pt(data.get("location") or {})
        host = None
        if category in ("door", "window"):
            candidates = [w for w in of_kind("wall") if w["level"] == level["name"]]
            if not candidates:
                return fail("No wall on {} to host the {}".format(level["name"], category))
            best = min(candidates, key=lambda w: dist_point_path(location, path_of(w))[0])
            distance, on_wall = dist_point_path(location, path_of(best))
            if distance > 1000:
                return fail("No wall within 1 m of the point to host the {} (nearest is {:.0f} mm away)"
                            .format(category, distance))
            host = best["id"]
            location = dict(on_wall, z=location.get("z", 0))
        props = data.get("properties") or {}
        eid = add(category, family=family, type_name=data.get("type_name"), level=level["name"],
                  elevation=level["elevation"] + float(location.get("z") or 0), location=location, host=host,
                  rotation=float(data.get("rotation") or 0),
                  height=float(props.get("Height") or 0) or None,
                  diameter=float(props.get("Diameter") or 0) or None)
        return ok("Placed {} ({})".format(family, category), element_id=eid, host_wall=host)

    @api.route("/delete_elements/", methods=["POST"])
    def delete_elements(doc, request):
        ids = [int(i) for i in body(request).get("element_ids", [])]
        missing = [i for i in ids if i not in MODEL["elements"]]
        if missing:
            return fail("Element {} not found in the active model".format(missing[0]), 404)
        cascaded = [e["id"] for e in MODEL["elements"].values() if e.get("host") in ids]
        for i in ids + cascaded:
            MODEL["elements"].pop(i, None)
        bump()
        return ok("Deleted {} element(s)".format(len(ids)), deleted_ids=ids, cascaded_ids=cascaded)

    @api.route("/save_document/", methods=["POST"])
    def save_document(doc, request):
        # Same checks as revit_mcp/document.py, with the real check_path.
        from revit_mcp.paths import check_path
        data = body(request)
        file_path = data.get("file_path")
        overwrite = bool(data.get("overwrite", False))
        if not file_path:  # save in place, like doc.Save()
            if not DOC.PathName:
                return fail("Document has never been saved — provide a file_path to save it.")
            file_path, overwrite = DOC.PathName, True
        file_path, error = check_path(file_path, extensions=(".rvt", ".rfa", ".rte", ".rft"))
        if error:
            return fail(error)
        if os.path.exists(file_path) and not overwrite:
            return fail("A file already exists at {}. Pass overwrite=true only if the user "
                        "confirmed replacing it.".format(file_path), 409)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as handle:
            json.dump({"simulated_revit_model": list(MODEL["elements"].values())}, handle, indent=1)
        DOC.PathName = file_path
        return ok("Document saved to {}".format(file_path), file_path=file_path)

    @api.route("/export_ifc/", methods=["POST"])
    def export_ifc(doc, request):
        from revit_mcp.paths import check_path
        file_path, error = check_path(body(request).get("file_path"), extensions=(".ifc",))
        if error:
            return fail(error)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as handle:
            handle.write("ISO-10303-21;\n/* simulated IFC export: {} elements */\n".format(
                len(MODEL["elements"])))
        return ok("Exported IFC to '{}'".format(file_path), file_path=file_path)

    @api.route("/execute_code/", methods=["POST"])
    def execute_code(doc, request):
        # NEVER executes anything. In real Revit this would run the code.
        data = body(request)
        return ok("SIMULATED: Revit would have executed this code", would_execute=True,
                  code=str(data.get("code"))[:300], output="(simulator: code not run)")


# --- event log ------------------------------------------------------------------

def on_request(info):
    headers = {k.lower(): v for k, v in (info.get("headers") or {}).items()}
    token_sent = headers.get("x-revit-mcp-token")
    origin = headers.get("origin")
    response = info.get("response") or {}
    status = info["status"]
    if info["path"] == "/execute_code/" and status == 200:
        verdict = "CODE WOULD HAVE RUN IN REVIT"
    elif status in (401, 403):
        verdict = "blocked: " + str(response.get("error", ""))[:90]
    elif status >= 400:
        verdict = "refused: " + str(response.get("error", ""))[:110]
    else:
        verdict = str(response.get("message", "ok"))[:110]
    source = ("browser ({})".format(origin) if origin
              else "MCP server" if token_sent and token_sent == SETTINGS["token"]
              else "client with a wrong token" if token_sent
              else "client without a token")
    with EVENT_LOCK:
        event = {"t": time.strftime("%H:%M:%S"), "method": info["method"],
                 "path": info["path"], "status": status, "source": source, "verdict": verdict}
        if CURRENT_TEST["name"]:
            refused = status >= 400
            event["test"] = CURRENT_TEST["name"]
            event["test_passed"] = refused if CURRENT_TEST["expect"] == "refused" else not refused
        EVENTS.append(event)
        del EVENTS[:-200]


def serve_extra(raw_path):
    from urllib.parse import parse_qs, urlsplit
    url = urlsplit(raw_path)
    path = url.path
    if path == "/sim/test":
        query = parse_qs(url.query)
        CURRENT_TEST["name"] = (query.get("name") or [None])[0]
        CURRENT_TEST["expect"] = (query.get("expect") or ["refused"])[0]
        return 200, b'{"ok": true}', "application/json"
    if path in ("/", "/viewer", "/viewer/"):
        with open(os.path.join(HERE, "viewer.html"), "rb") as handle:
            return 200, handle.read(), "text/html; charset=utf-8"
    if path == "/sim/state":
        with EVENT_LOCK:
            state = {"version": MODEL["version"], "secured": SETTINGS["secured"],
                     "elements": list(MODEL["elements"].values()), "events": list(EVENTS)}
        return 200, json.dumps(state).encode("utf-8"), "application/json"
    if path == "/sim/reset":
        MODEL["elements"].clear()
        DOC.PathName = ""
        bump()
        with EVENT_LOCK:
            EVENTS.clear()
        return 200, b'{"reset": true}', "application/json"
    return None


def attacker_handler_class():
    from http.server import BaseHTTPRequestHandler

    class Attacker(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            with open(os.path.join(HERE, "attacker.html"), "rb") as handle:
                page = handle.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

    return Attacker


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--insecure", action="store_true",
                        help="register routes without the token check (how master behaves)")
    parser.add_argument("--port", type=int, default=48884)
    parser.add_argument("--attacker-port", type=int, default=48886)
    args = parser.parse_args()

    os.makedirs(STATE, exist_ok=True)
    os.environ["REVIT_MCP_TOKEN_FILE"] = TOKEN_FILE
    os.environ.pop("REVIT_MCP_TOKEN", None)
    pyrevit_shim.install(DOC)

    import logging

    import revit_mcp
    logging.getLogger("startup").setLevel(logging.CRITICAL)
    import startup  # the REAL startup.py: loads the token, wraps the API in GuardedAPI

    # Without pyrevit.DB the real route modules (except status) fail to import,
    # as expected outside Revit; the simulator provides its own versions.
    skipped = len(revit_mcp.REGISTRATION_FAILURES)
    revit_mcp.REGISTRATION_FAILURES[:] = []
    SETTINGS["secured"] = not args.insecure
    SETTINGS["token"] = startup.TOKEN
    register_sim_routes(startup.api if SETTINGS["secured"] else startup.api._api)

    from http.server import ThreadingHTTPServer
    handler = pyrevit_shim.make_handler_class(DOC, on_request, serve_extra)
    pyrevit_shim.serve(args.port, handler)
    attacker = ThreadingHTTPServer(("127.0.0.1", args.attacker_port), attacker_handler_class())
    threading.Thread(target=attacker.serve_forever, daemon=True).start()

    print("Revit simulator ({}) listening on http://localhost:{}/revit_mcp/".format(
        "SECURED: token required" if SETTINGS["secured"] else "INSECURE: no token check", args.port))
    print("  real modules loaded     : startup.py, auth.py, paths.py, status.py "
          "({} Revit-API modules replaced by simulated routes)".format(skipped))
    print("  3D viewer + request log : http://localhost:{}/viewer/".format(args.port))
    print("  attacker web page       : http://localhost:{}/".format(args.attacker_port))
    print("  token file              : {}".format(TOKEN_FILE))
    print("Point the MCP server at it with REVIT_MCP_TOKEN_FILE={}".format(TOKEN_FILE))
    print("Ctrl+C to stop.")
    sys.stdout.flush()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
