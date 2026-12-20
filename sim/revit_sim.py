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
import base64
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


# --- simulated Revit state beyond the element list ----------------------------------

# Views that every project has: "{3D}" plus a floor plan per level, named after
# the level. They are derived from the levels (ids VIEW_ID_BASE + level id), not
# stored; views made with create_view are stored elements of kind "view".
VIEW_ID_BASE = 1000000
DEFAULT_3D = "{3D}"
SIM = {
    "active_view": DEFAULT_3D,  # name of the view open in the UI
    "selection": [],            # element ids selected in the UI (tests set this)
    "overrides": {},            # view name -> {element id: "#rrggbb"} (color_splash)
    "loaded_families": [],      # [{"family_name", "category", "types"}] from load_family
    "type_params": {},          # (kind, type name) -> {parameter: value}
}
# Where simulated C:\ paths live when the simulator does not run on Windows
# (None: sim/.state/output). On Windows paths are used as they are.
FS = {"root": None}

# kind -> (BuiltInCategory, category name, Revit API class)
KINDS = {
    "level": ("OST_Levels", "Levels", "Level"),
    "grid": ("OST_Grids", "Grids", "Grid"),
    "wall": ("OST_Walls", "Walls", "Wall"),
    "beam": ("OST_StructuralFraming", "Structural Framing", "FamilyInstance"),
    "floor": ("OST_Floors", "Floors", "Floor"),
    "roof": ("OST_Roofs", "Roofs", "FootPrintRoof"),
    "ceiling": ("OST_Ceilings", "Ceilings", "Ceiling"),
    "room": ("OST_Rooms", "Rooms", "Room"),
    "door": ("OST_Doors", "Doors", "FamilyInstance"),
    "window": ("OST_Windows", "Windows", "FamilyInstance"),
    "column": ("OST_Columns", "Columns", "FamilyInstance"),
    "dome": ("OST_GenericModel", "Generic Models", "FamilyInstance"),
    "furniture": ("OST_Furniture", "Furniture", "FamilyInstance"),
    "duct": ("OST_DuctCurves", "Ducts", "Duct"),
    "pipe": ("OST_PipeCurves", "Pipes", "Pipe"),
    "detail_line": ("OST_Lines", "Lines", "DetailLine"),
    "room_separation": ("OST_RoomSeparationLines", "<Room Separation>", "ModelLine"),
    "dimension": ("OST_Dimensions", "Dimensions", "Dimension"),
    "tag": ("OST_WallTags", "Wall Tags", "IndependentTag"),
    "view": ("OST_Views", "Views", "View"),
    "sheet": ("OST_Sheets", "Sheets", "ViewSheet"),
    "schedule": ("OST_Schedules", "Schedules", "ViewSchedule"),
    "mep_system": ("OST_DuctSystem", "Duct Systems", "MechanicalSystem"),
    "link": ("OST_RvtLinks", "RVT Links", "RevitLinkInstance"),
    # place_family kinds for other families
    "art": ("OST_GenericModel", "Generic Models", "FamilyInstance"),
    "light": ("OST_LightingFixtures", "Lighting Fixtures", "FamilyInstance"),
    "mechanical": ("OST_MechanicalEquipment", "Mechanical Equipment", "FamilyInstance"),
}
# Other valid BuiltInCategory names (empty in the simulated model).
EXTRA_CATEGORIES = {
    "OST_StructuralColumns": "Structural Columns", "OST_StructuralFoundation": "Structural Foundations",
    "OST_DuctFitting": "Duct Fittings", "OST_PipeFitting": "Pipe Fittings", "OST_CableTray": "Cable Trays",
    "OST_Conduit": "Conduits", "OST_MechanicalEquipment": "Mechanical Equipment",
    "OST_PlumbingFixtures": "Plumbing Fixtures", "OST_LightingFixtures": "Lighting Fixtures",
    "OST_Casework": "Casework", "OST_Stairs": "Stairs", "OST_Railings": "Railings", "OST_Areas": "Areas",
    "OST_TitleBlocks": "Title Blocks", "OST_DoorTags": "Door Tags", "OST_WindowTags": "Window Tags",
    "OST_RoomTags": "Room Tags", "OST_FloorTags": "Floor Tags",
    "OST_StructuralFramingTags": "Structural Framing Tags", "OST_StructuralColumnTags": "Structural Column Tags",
    "OST_PipingSystem": "Piping Systems", "OST_Topography": "Topography",
}
BIC_NAMES = dict(EXTRA_CATEGORIES, **{bic: name for bic, name, _ in KINDS.values()})
CATEGORY_NAMES = set(BIC_NAMES.values())
CATEGORY_IDS = {name: -2000000 - i for i, name in enumerate(sorted(CATEGORY_NAMES))}

# Aliases accepted by /clash_check/ (copied from revit_mcp/clash.py).
CLASH_ALIASES = {
    "walls": "OST_Walls", "floors": "OST_Floors", "roofs": "OST_Roofs", "ceilings": "OST_Ceilings",
    "columns": "OST_Columns", "structural columns": "OST_StructuralColumns",
    "structural framing": "OST_StructuralFraming", "framing": "OST_StructuralFraming",
    "beams": "OST_StructuralFraming", "foundations": "OST_StructuralFoundation",
    "ducts": "OST_DuctCurves", "duct fittings": "OST_DuctFitting", "pipes": "OST_PipeCurves",
    "pipe fittings": "OST_PipeFitting", "cable trays": "OST_CableTray", "conduits": "OST_Conduit",
    "plumbing fixtures": "OST_PlumbingFixtures", "mechanical equipment": "OST_MechanicalEquipment",
    "generic models": "OST_GenericModel", "doors": "OST_Doors", "windows": "OST_Windows",
}
CLASH_DEFAULT = [
    "OST_Walls", "OST_Floors", "OST_Roofs", "OST_Ceilings", "OST_StructuralFraming",
    "OST_StructuralColumns", "OST_StructuralFoundation", "OST_Columns", "OST_DuctCurves",
    "OST_DuctFitting", "OST_PipeCurves", "OST_PipeFitting", "OST_CableTray", "OST_Conduit",
    "OST_MechanicalEquipment",
]

# Types loaded in the simulated project.
DUCT_TYPES = {"Rectangular - Radius Elbows": "Rectangular", "Round - Taps": "Round",
              "Oval - Mitered Elbows": "Oval"}
PIPE_TYPES = ["Standard", "PVC - DWV", "Copper"]
MECHANICAL_SYSTEM_TYPES = ["Supply Air", "Return Air", "Exhaust Air"]
PIPING_SYSTEM_TYPES = ["Domestic Cold Water", "Domestic Hot Water", "Sanitary", "Hydronic Supply"]
FRAMING_TYPES = {"W12X26": "W Shapes", "W10X33": "W Shapes", "UB 305x165x40": "UB-Universal Beams"}
TITLE_BLOCKS = ["A1 metric", "A3 metric"]
LINE_STYLES = ["Thin Lines", "Medium Lines", "Wide Lines", "Hidden Lines", "Center Lines"]
TAG_TYPES = {  # element kind -> (tag category, tag types)
    "wall": ("Wall Tags", ["Standard", "Wall Tag - Type Mark"]),
    "door": ("Door Tags", ["Door Tag"]),
    "window": ("Window Tags", ["Window Tag"]),
    "room": ("Room Tags", ["Room Tag", "Room Tag With Area"]),
    "floor": ("Floor Tags", ["Floor Tag"]),
    "beam": ("Structural Framing Tags", ["Structural Framing Tag"]),
}
DEFAULT_TYPE_NAMES = {"wall": "Generic - 200mm", "floor": "Floor", "roof": "Roof", "ceiling": "Ceiling",
                      "beam": "W12X26", "duct": "Rectangular - Radius Elbows", "pipe": "Standard"}
FAMILY_NAMES = {"wall": "Basic Wall", "floor": "Floor", "roof": "Basic Roof", "ceiling": "Compound Ceiling",
                "duct": "Rectangular Duct", "pipe": "Pipe Types"}

PLAN_VIEW_TYPES = ("FloorPlan", "CeilingPlan", "AreaPlan", "EngineeringPlan")
ANNOTATION_KINDS = ("detail_line", "dimension", "tag")
NON_MODEL_KINDS = ANNOTATION_KINDS + ("view", "sheet", "schedule", "mep_system")


def is_instance(e):
    """A family instance placed by place_family (door, window, furniture, ...)."""
    return "family" in e and "location" in e


def reset_model():
    """Empty the model and the UI state (the viewer's Reset button, and tests)."""
    MODEL["elements"].clear()
    DOC.PathName = ""
    SIM.update(active_view=DEFAULT_3D, selection=[], overrides={}, loaded_families=[], type_params={})
    bump()


def local_path(path):
    """Where a simulated Revit path (C:\\...) is on this machine.

    On Windows the path itself. Elsewhere C:\\a\\b.rvt becomes
    <FS root>/C/a/b.rvt, so CI on Linux never writes outside that folder.
    """
    if os.name == "nt":
        return path
    parts = [p for p in path[2:].replace("\\", "/").split("/") if p not in ("", ".", "..")]
    return os.path.join(FS["root"] or OUTPUT_DIR, path[0].upper(), *parts)


def strict_level(name):
    """The level called exactly ``name`` (Revit name matching), or None."""
    for level in of_kind("level"):
        if level["name"] == name:
            return level
    return None


def level_names():
    return [l["name"] for l in sorted(of_kind("level"), key=lambda l: l["elevation"])]


def level_elevation(name):
    level = strict_level(name) if name else None
    return level["elevation"] if level else 0.0


def all_views():
    """Every non-template view: {3D}, a floor plan per level, then created views."""
    views = [{"id": VIEW_ID_BASE, "name": DEFAULT_3D, "view_type": "ThreeD", "scale": 100,
              "family_type": "3D View"}]
    for level in sorted(of_kind("level"), key=lambda l: l["elevation"]):
        views.append({"id": VIEW_ID_BASE + level["id"], "name": level["name"], "view_type": "FloorPlan",
                      "level": level["name"], "scale": 100, "family_type": "Floor Plan"})
    views.extend(sorted(of_kind("view", "sheet", "schedule"), key=lambda v: v["id"]))
    return views


def find_view(name, plans_only=False):
    """Like _find_view_by_name in revit_mcp: exact name, a FloorPlan wins a tie."""
    fallback = None
    for view in all_views():
        if view["name"] != name:
            continue
        if plans_only and view["view_type"] not in ("FloorPlan", "CeilingPlan", "AreaPlan"):
            continue
        if view["view_type"] == "FloorPlan":
            return view
        fallback = fallback or view
    return fallback


def active_view():
    return find_view(SIM["active_view"]) or find_view(DEFAULT_3D)


def category_of(e):
    """(BuiltInCategory, category name) of an element."""
    if e.get("bic"):
        return e["bic"], e.get("category") or BIC_NAMES.get(e["bic"], "Unknown")
    bic, name, _ = KINDS.get(e["kind"], ("OST_GenericModel", "Generic Models", None))
    return bic, name


def element_name(e):
    """What get_element_name() returns for the element (Element.Name)."""
    kind = e["kind"]
    if kind == "room":
        return "{} {}".format(e.get("name") or "Room", e.get("number") or "").strip()
    if kind in ("level", "grid", "view", "sheet", "schedule", "mep_system"):
        return e.get("name") or ""
    if kind == "link":
        return e.get("file_name") or ""
    return e.get("type_name") or DEFAULT_TYPE_NAMES.get(kind) or e.get("family") or kind.replace("_", " ").title()


def in_view(e, view):
    """Whether an element shows in a view (FilteredElementCollector(doc, view.Id))."""
    view_type = view["view_type"]
    if view_type in ("Schedule", "DrawingSheet", "DraftingView"):
        return e["kind"] in ANNOTATION_KINDS and e.get("view") == view["name"]
    if e["kind"] in ANNOTATION_KINDS:
        return e.get("view") == view["name"]
    if e["kind"] in NON_MODEL_KINDS:
        return False
    if view_type in PLAN_VIEW_TYPES:
        return e["kind"] != "level" and e.get("level") in (None, view.get("level"))
    if view_type == "ThreeD":
        return e["kind"] not in ("room", "room_separation")
    return True


def visible_elements(view):
    return [e for e in sorted(MODEL["elements"].values(), key=lambda e: e["id"]) if in_view(e, view)]


def polyline_length(points):
    return sum(math.hypot(b["x"] - a["x"], b["y"] - a["y"]) for a, b in zip(points, points[1:]))


def length_of(e):
    """Length in mm of a curve element (3D for ducts, pipes and beams)."""
    if e["kind"] == "wall":
        return polyline_length(path_of(e))
    if e.get("start") and e.get("end"):
        a, b = e["start"], e["end"]
        return math.sqrt((b["x"] - a["x"]) ** 2 + (b["y"] - a["y"]) ** 2 + (b.get("z", 0) - a.get("z", 0)) ** 2)
    return None


def polygon_area(points):
    return abs(sum(a["x"] * b["y"] - b["x"] * a["y"]
                   for a, b in zip(points, points[1:] + points[:1]))) / 2.0


def point_in_polygon(p, points):
    inside = False
    for a, b in zip(points, points[1:] + points[:1]):
        if (a["y"] > p["y"]) != (b["y"] > p["y"]):
            x = a["x"] + (p["y"] - a["y"]) * (b["x"] - a["x"]) / (b["y"] - a["y"])
            if p["x"] < x:
                inside = not inside
    return inside


def room_bounds(room):
    """The floor outline a room sits in (its boundary), or None if not enclosed."""
    for floor in of_kind("floor"):
        if floor.get("level") == room.get("level") and point_in_polygon(room["location"], floor["points"]):
            return floor["points"]
    return None


def thickness_of(e, default):
    """Wall/floor thickness in mm, read from a type name such as "Generic - 200mm"."""
    import re
    found = re.search(r"(\d+(?:\.\d+)?)\s*mm", e.get("type_name") or "")
    return float(found.group(1)) if found else default


def opening_size(e):
    import re
    found = re.search(r"(\d+)\s*x\s*(\d+)", e.get("type_name") or "")
    if found:
        return float(found.group(1)), float(found.group(2))
    return (915.0, 2134.0) if e["kind"] == "door" else (1200.0, 1200.0)


def bbox(e):
    """Axis-aligned bounding box ((min x, y, z), (max x, y, z)) in mm, or None."""
    kind = e["kind"]

    def around(points, half_xy, z0, z1):
        xs, ys = [p["x"] for p in points], [p["y"] for p in points]
        return ((min(xs) - half_xy, min(ys) - half_xy, z0), (max(xs) + half_xy, max(ys) + half_xy, z1))

    if kind == "wall":
        return around(path_of(e), thickness_of(e, 200) / 2, e["base"], e["base"] + e.get("height", 3000))
    if kind == "beam":
        top = e.get("base", 0)
        return around([e["start"], e["end"]], 150, top - 400, top)
    if kind in ("floor", "roof", "ceiling"):
        depth = {"floor": -thickness_of(e, 200), "roof": 300, "ceiling": -20}[kind]
        z0, z1 = sorted((e["elevation"], e["elevation"] + depth))
        return around(e["points"], 0, z0, z1)
    if kind in ("duct", "pipe"):
        half_w = (e.get("width") or e.get("diameter") or 0) / 2.0
        half_h = (e.get("height") or e.get("diameter") or 0) / 2.0
        a, b = e["start"], e["end"]
        z0, z1 = min(a["z"], b["z"]) - half_h, max(a["z"], b["z"]) + half_h
        return around([a, b], half_w, z0, z1)
    if is_instance(e):
        if kind in ("door", "window"):
            width, height = opening_size(e)
        elif kind == "column":
            width, height = e.get("diameter") or 400, e.get("height") or 3000
        elif kind == "dome":
            width = e.get("diameter") or 6000
            height = width / 2.0
        elif kind == "furniture":
            width, height = 1525, 760
        else:
            width, height = 600, 600
        return around([e["location"]], width / 2.0, e["elevation"], e["elevation"] + height)
    if kind == "room":
        points = room_bounds(e) or [e["location"]]
        return around(points, 0, e["elevation"], e["elevation"] + 3000)
    return None


# Parameters. Each is {"value", "storage", "read_only", "unit", "group", "field"}:
# "field" is the element key a writable parameter maps to; "unit" says how a
# Double is converted (length mm, area m2, volume m3).
def element_params(e):
    kind = e["kind"]
    stored = e.get("params") or {}
    params = {}

    def put(name, value, storage="String", read_only=False, unit=None, group="Identity Data", field=None):
        params[name] = {"value": value, "storage": storage, "read_only": read_only, "unit": unit,
                        "group": group, "field": field}

    put("Comments", stored.get("Comments", ""))
    put("Mark", stored.get("Mark", ""))
    length = length_of(e)
    if kind == "wall":
        put("Base Constraint", e.get("level"), "ElementId", group="Constraints")
        put("Unconnected Height", e.get("height", 3000), "Double", unit="length", group="Constraints",
            field="height")
        put("Room Bounding", stored.get("Room Bounding", 1), "Integer", group="Constraints")
        put("Length", length, "Double", True, "length", "Dimensions")
        put("Area", length * e.get("height", 3000) / 1e6, "Double", True, "area", "Dimensions")
        put("Volume", length * e.get("height", 3000) * thickness_of(e, 200) / 1e9, "Double", True, "volume",
            "Dimensions")
    elif kind in ("floor", "roof", "ceiling"):
        area = polygon_area(e["points"]) / 1e6
        put("Level", e.get("level"), "ElementId", group="Constraints")
        put("Area", area, "Double", True, "area", "Dimensions")
        put("Perimeter", polyline_length(e["points"] + e["points"][:1]), "Double", True, "length", "Dimensions")
    elif kind == "room":
        bounds = room_bounds(e)
        put("Name", e.get("name") or "Room", field="name")
        put("Number", e.get("number") or "", field="number")
        put("Department", stored.get("Department", ""))
        put("Level", e.get("level"), "ElementId", True, group="Constraints")
        put("Area", polygon_area(bounds) / 1e6 if bounds else 0.0, "Double", True, "area", "Dimensions")
        put("Perimeter", polyline_length(bounds + bounds[:1]) if bounds else 0.0, "Double", True, "length",
            "Dimensions")
    elif is_instance(e):
        put("Level", e.get("level"), "ElementId", True, group="Constraints")
        put("Elevation from Level", e["elevation"] - level_elevation(e.get("level")), "Double", True,
            "length", "Constraints")
        if kind in ("column", "dome"):
            put("Diameter", e.get("diameter") or (400 if kind == "column" else 6000), "Double", unit="length",
                group="Dimensions", field="diameter")
        if kind == "column":
            put("Height", e.get("height") or 3000, "Double", unit="length", group="Dimensions", field="height")
    elif kind in ("duct", "pipe"):
        put("Reference Level", e.get("level"), "ElementId", True, group="Constraints")
        put("System Type", e.get("system_type"), "ElementId", True, group="Mechanical")
        put("Length", length, "Double", True, "length", "Dimensions")
        if e.get("diameter"):
            put("Diameter", e["diameter"], "Double", unit="length", group="Dimensions", field="diameter")
        else:
            put("Width", e.get("width"), "Double", unit="length", group="Dimensions", field="width")
            put("Height", e.get("height"), "Double", unit="length", group="Dimensions", field="height")
    elif kind == "beam":
        put("Reference Level", e.get("level"), "ElementId", True, group="Constraints")
        put("Length", length, "Double", True, "length", "Dimensions")
    elif kind == "sheet":
        put("Sheet Number", e.get("sheet_number"), field="sheet_number")
        put("Sheet Name", e.get("name"), field="name")
    elif kind in ("view", "schedule"):
        put("View Name", e.get("name"), field="name")
    return params


def type_params(e):
    """Type parameters, or {} for elements without a type."""
    kind = e["kind"]
    if kind not in ("wall", "floor", "roof", "ceiling", "duct", "pipe", "beam") and not is_instance(e):
        return {}
    type_name = element_name(e)
    stored = SIM["type_params"].get((kind, type_name), {})
    params = {
        "Type Name": {"value": type_name, "storage": "String", "read_only": True, "unit": None,
                      "group": "Identity Data", "field": None},
        "Type Comments": {"value": stored.get("Type Comments", ""), "storage": "String", "read_only": False,
                          "unit": None, "group": "Identity Data", "field": None},
    }
    if kind in ("wall", "floor"):
        params["Width" if kind == "wall" else "Default Thickness"] = {
            "value": thickness_of(e, 200), "storage": "Double", "read_only": True, "unit": "length",
            "group": "Construction", "field": None}
    return params


INTERNAL_FACTORS = {"length": 1 / 304.8, "area": 1 / 92903.04 * 1e6, "volume": 1 / 28316.846592 * 1e9}


def internal_value(param):
    """A Double parameter in Revit's internal units (feet, sq ft, cu ft), as AsDouble() gives it."""
    value = param["value"] or 0.0
    return value * INTERNAL_FACTORS.get(param["unit"], 1.0)


def display_value(param):
    """AsValueString(): the value in project units (mm, m2, m3)."""
    value = param["value"]
    if value is None or value == "":
        return ""
    if param["storage"] == "Double":
        return "{:.0f}".format(value) if param["unit"] == "length" else "{:.3f}".format(value)
    return str(value)


def family_of(e):
    if e.get("family"):
        return e["family"]
    if e["kind"] == "beam":
        return FRAMING_TYPES.get(element_name(e), "Structural Framing")
    if e["kind"] == "duct":
        return {"Round": "Round Duct", "Oval": "Oval Duct"}.get(DUCT_TYPES.get(element_name(e)), "Rectangular Duct")
    return FAMILY_NAMES.get(e["kind"], "")


def set_param(e, name, param, value, type_level=False):
    """set_parameter_value() from revit_mcp/utils.py on the simulated element.

    Returns None or an error message; raises ValueError like Revit for a bad integer.
    """
    storage = param["storage"]
    if storage == "Double":
        try:
            number = float(value)
        except (TypeError, ValueError):
            import re
            found = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*mm\s*$", str(value))  # SetValueString in mm
            if not found:
                return "Could not parse '{}' for this parameter".format(value)
            number = float(found.group(1))
        value = number
    elif storage == "Integer":
        text = str(value).strip().lower()
        value = 1 if value is True or text in ("yes", "true") else 0 if value is False or text in ("no", "false") \
            else int(float(value))
    elif storage == "String":
        value = "" if value is None else str(value)
    if type_level:
        SIM["type_params"].setdefault((e["kind"], element_name(e)), {})[name] = value
    elif param["field"]:
        e[param["field"]] = value
    else:
        e.setdefault("params", {})[name] = value
    bump()
    return None


# Geometry transforms for /transform_elements/.
POINT_FIELDS = ("start", "end", "location")
LIST_FIELDS = ("path", "points")


def transform_point(p, op):
    kind = op[0]
    if kind == "move":
        v = op[1]
        return {"x": p["x"] + v["x"], "y": p["y"] + v["y"], "z": p.get("z", 0) + v["z"]}
    if kind == "rotate":
        c, angle = op[1], math.radians(op[2])
        dx, dy = p["x"] - c["x"], p["y"] - c["y"]
        return {"x": c["x"] + dx * math.cos(angle) - dy * math.sin(angle),
                "y": c["y"] + dx * math.sin(angle) + dy * math.cos(angle), "z": p.get("z", 0)}
    origin, n = op[1], op[2]  # mirror across the plane through origin with unit normal n
    d = (p["x"] - origin["x"]) * n["x"] + (p["y"] - origin["y"]) * n["y"] + (p.get("z", 0) - origin["z"]) * n["z"]
    return {"x": p["x"] - 2 * d * n["x"], "y": p["y"] - 2 * d * n["y"], "z": p.get("z", 0) - 2 * d * n["z"]}


def transform_element(e, op):
    for key in POINT_FIELDS:
        if e.get(key):
            e[key] = transform_point(e[key], op)
    for key in LIST_FIELDS:
        if e.get(key):
            e[key] = [transform_point(p, op) for p in e[key]]
    if op[0] == "move":
        for key in ("base", "elevation"):
            if key in e and e["kind"] != "level":
                e[key] += op[1]["z"]
    elif op[0] == "rotate" and "rotation" in e:
        e["rotation"] = (e["rotation"] + op[2]) % 360
    elif op[0] == "mirror" and "rotation" in e:
        e["rotation"] = (180 - e["rotation"]) % 360 if abs(op[2]["x"]) > abs(op[2]["y"]) else (-e["rotation"]) % 360


def tiny_png(width=96, height=64, seed=0):
    """A small valid PNG (what get_view's ImageExport would have written)."""
    import struct
    import zlib

    shade = 200 - (seed * 37) % 120
    rows = b"".join(b"\x00" + bytes((shade, shade, 255 - shade)) * width for _ in range(height))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def distinct_colors(count):
    palette = ["#e6194b", "#3cb44b", "#ffe119", "#4363d8", "#f58231", "#911eb4", "#46f0f0", "#f032e6",
               "#bcf60c", "#fabebe", "#008080", "#e6beff", "#9a6324", "#fffac8", "#800000", "#aaffc3"]
    return [palette[i % len(palette)] for i in range(count)]


def gradient_color(position):
    position = max(0.0, min(1.0, position))
    return "#{:02x}{:02x}{:02x}".format(int(255 * position), int(255 * (1 - abs(2 * position - 1))),
                                        int(255 * (1 - position)))


def hex_color(value):
    text = str(value).lstrip("#")
    try:
        rgb = tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, IndexError):
        rgb = (255, 0, 0)  # revit_mcp/colors.py falls back to red
    return "#{:02x}{:02x}{:02x}".format(*rgb)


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
            # Furniture and casework
            {"family_name": "Pew", "category": "Furniture", "types": ["4000 x 900mm Oak", "3000 x 900mm Oak"]},
            {"family_name": "Choir Stall", "category": "Furniture", "types": ["4000 x 900mm Canopied"]},
            {"family_name": "Altar", "category": "Furniture", "types": ["High Altar"]},
            {"family_name": "Pulpit", "category": "Furniture", "types": ["Hexagonal Oak"]},
            {"family_name": "Font", "category": "Furniture", "types": ["Octagonal Stone"]},
            {"family_name": "Candle Stand", "category": "Furniture", "types": ["Brass"]},
            {"family_name": "Sofa", "category": "Furniture", "types": ["2100 x 900mm Chesterfield"]},
            {"family_name": "Armchair", "category": "Furniture", "types": ["Wing Back"]},
            {"family_name": "Bed", "category": "Furniture", "types": ["1600 x 2000mm Four Poster", "1000 x 2000mm Single"]},
            {"family_name": "Dining Table", "category": "Furniture", "types": ["2400 x 1000mm 6 Seat", "3600 x 1200mm 10 Seat"]},
            {"family_name": "Bookcase", "category": "Furniture", "types": ["1200 x 400mm Library"]},
            {"family_name": "Wardrobe", "category": "Furniture", "types": ["Mahogany"]},
            {"family_name": "Piano", "category": "Furniture", "types": ["Grand"]},
            {"family_name": "Divan", "category": "Furniture", "types": ["3000 x 900mm Ottoman", "6000 x 900mm Ottoman"]},
            {"family_name": "Low Table", "category": "Furniture", "types": ["Brass Tray"]},
            {"family_name": "Carpet", "category": "Furniture", "types": ["3000 x 4000mm Ushak", "6000 x 9000mm Hereke"]},
            {"family_name": "Throne", "category": "Furniture", "types": ["Canopied Gilt"]},
            {"family_name": "Fountain", "category": "Plumbing Fixtures", "types": ["Octagonal Marble"]},
            {"family_name": "Kitchen Range", "category": "Casework", "types": ["Cast Iron"]},
            {"family_name": "Work Table", "category": "Furniture", "types": ["Scrubbed Pine"]},
            {"family_name": "Tree - Cypress", "category": "Planting", "types": ["11m"]},
            {"family_name": "Tree - Plane", "category": "Planting", "types": ["14m"]},
            # Lighting (z = mounting height above the level)
            {"family_name": "Chandelier", "category": "Lighting Fixtures", "types": ["Crystal 12 Arm", "Corona"]},
            {"family_name": "Lantern", "category": "Lighting Fixtures", "types": ["Ottoman Brass"]},
            # HVAC
            {"family_name": "AC Unit - Wall Split", "category": "Mechanical Equipment", "types": ["3.5 kW", "5.0 kW"]},
            {"family_name": "AC Unit - Floor Console", "category": "Mechanical Equipment", "types": ["3.5 kW"]},
            {"family_name": "Condenser Unit", "category": "Mechanical Equipment", "types": ["10 kW"]},
            {"family_name": "AHU - Air Handling Unit", "category": "Mechanical Equipment", "types": ["12000 m3/h"]},
            {"family_name": "Supply Diffuser", "category": "Air Terminals", "types": ["600 x 600mm Square"]},
            {"family_name": "Floor Grille", "category": "Air Terminals", "types": ["1200 x 300mm Bronze"]},
            # Wall-hosted art
            {"family_name": "Wall Art", "category": "Generic Models", "hosted": "wall",
             "types": ["3000 x 2000mm Fresco", "2000 x 1500mm Iznik Tile Panel", "2400 x 800mm Calligraphy",
                       "1500 x 6000mm Stained Glass", "8000 x 8000mm Rose Window", "1200 x 900mm Landscape",
                       "800 x 1000mm Portrait"]},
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
                    else "dome" if "dome" in lower
                    else "art" if "art" in lower.split() or "mural" in lower
                    else "light" if "chandelier" in lower or "lantern" in lower or "light" in lower
                    else "mechanical" if any(w in lower for w in ("ac unit", "condenser", "ahu", "diffuser", "grille"))
                    else "furniture")
        level = level_by_name(data.get("level_name"))
        if not level:
            return fail("Level not found: {}".format(data.get("level_name")))
        location = pt(data.get("location") or {})
        host = None
        if category in ("door", "window", "art"):
            # Like Revit: any wall whose height spans the insertion point can host it.
            at_z = level["elevation"] + float(location.get("z") or 0)
            candidates = [w for w in of_kind("wall")
                          if w["base"] - 1 <= at_z <= w["base"] + w["height"] + 1]
            if not candidates:
                return fail("No wall at {} mm to host the {}".format(int(at_z), category))
            best = min(candidates, key=lambda w: dist_point_path(location, path_of(w))[0])
            distance, on_wall = dist_point_path(location, path_of(best))
            if distance > 1000:
                return fail("No wall within 1 m of the point to host the {} (nearest is {:.0f} mm away)"
                            .format(category, distance))
            host = best["id"]
            # doors and windows sit in the wall; art keeps its side of the wall
            if category != "art":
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
        if os.path.exists(local_path(file_path)) and not overwrite:
            return fail("A file already exists at {}. Pass overwrite=true only if the user "
                        "confirmed replacing it.".format(file_path), 409)
        os.makedirs(os.path.dirname(local_path(file_path)), exist_ok=True)
        with open(local_path(file_path), "w", encoding="utf-8") as handle:
            json.dump({"simulated_revit_model": list(MODEL["elements"].values())}, handle, indent=1)
        DOC.PathName = file_path
        return ok("Document saved to {}".format(file_path), file_path=file_path)

    @api.route("/export_ifc/", methods=["POST"])
    def export_ifc(doc, request):
        from revit_mcp.paths import check_path
        file_path, error = check_path(body(request).get("file_path"), extensions=(".ifc",))
        if error:
            return fail(error)
        os.makedirs(os.path.dirname(local_path(file_path)), exist_ok=True)
        with open(local_path(file_path), "w", encoding="utf-8") as handle:
            handle.write("ISO-10303-21;\n/* simulated IFC export: {} elements */\n".format(
                len(MODEL["elements"])))
        return ok("Exported IFC to '{}'".format(file_path), file_path=file_path)

    @api.route("/execute_code/", methods=["POST"])
    def execute_code(doc, request):
        # NEVER executes anything. In real Revit this would run the code.
        data = body(request)
        return ok("SIMULATED: Revit would have executed this code", would_execute=True,
                  code=str(data.get("code"))[:300], output="(simulator: code not run)")

    # --- the remaining routes, each mirroring the route named in its comment -------

    def respond(data, status=200):
        return pyrevit_shim.make_response(data, status=status)

    def need(data, key, message):
        return None if data.get(key) else fail(message)

    # revit_mcp/views.py
    @api.route("/list_views/", methods=["GET"])
    def list_views(doc):
        groups = {"FloorPlan": "floor_plans", "CeilingPlan": "ceiling_plans", "Elevation": "elevations",
                  "Section": "sections", "ThreeD": "3d_views", "DraftingView": "drafting_views",
                  "Schedule": "schedules"}
        by_type = {key: [] for key in list(groups.values()) + ["other"]}
        for view in all_views():
            by_type[groups.get(view["view_type"], "other")].append(view["name"])
        for names in by_type.values():
            names.sort()
        return respond({"views_by_type": by_type,
                        "total_exportable_views": sum(len(v) for v in by_type.values()),
                        "status": "success"})

    @api.route("/get_view/<view_name>", methods=["GET"])
    def get_view(doc, view_name):
        from urllib.parse import unquote
        view_name = unquote(view_name)
        view = find_view(view_name)
        if not view:
            return respond({"error": "View '{}' not found".format(view_name),
                            "available_views": [v["name"] for v in all_views()][:20]}, 404)
        image = tiny_png(seed=view["id"])
        return respond({"image_data": base64.b64encode(image).decode("ascii"), "content_type": "image/png",
                        "view_name": view_name, "file_size_bytes": len(image), "export_success": True})

    @api.route("/current_view_info/", methods=["GET"])
    def current_view_info(doc):
        view = active_view()
        return ok_data(view_info={
            "view_name": view["name"], "view_type": view["view_type"], "view_id": view["id"],
            "is_template": False, "scale": view.get("scale", 100), "crop_box_active": False,
            "view_family_type": view.get("family_type", "Unknown"),
            "detail_level": "Coarse" if view["view_type"] in PLAN_VIEW_TYPES else "Medium",
            "discipline": "Coordination"})

    def ok_data(**data):
        return respond(dict({"status": "success"}, **data))

    def query_int(value, default, name):
        if value is None or value == "":
            return default, None
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None, "{} must be an integer, got '{}'".format(name, value)
        if parsed < 0:
            return None, "{} must not be negative".format(name)
        return parsed, None

    def mm(p):
        return {"x_mm": round(p["x"], 1), "y_mm": round(p["y"], 1), "z_mm": round(p.get("z", 0), 1)}

    @api.route("/current_view_elements/", methods=["GET"])
    def current_view_elements(doc, limit=None, offset=None, category=None):
        view = active_view()
        limit, error = query_int(limit, 200, "limit")
        if error is None:
            offset, error = query_int(offset, 0, "offset")
        if error:
            return fail(error)
        counts, matching = {}, []
        for e in visible_elements(view):
            name = category_of(e)[1]
            if category and name.lower() != category.lower():
                continue
            counts[name] = counts.get(name, 0) + 1
            matching.append(e)
        page = matching[offset:offset + limit]
        items = []
        for e in page:
            name = category_of(e)[1]
            info = {"element_id": e["id"], "name": element_name(e),
                    "element_type": KINDS.get(e["kind"], (0, 0, "Element"))[2] or "Element",
                    "category": name, "category_id": CATEGORY_IDS.get(name),
                    # FAMILY_LEVEL_PARAM: only family instances have it (as in Revit)
                    "level": e.get("level") if is_instance(e) else None,
                    "level_id": (strict_level(e.get("level")) or {}).get("id") if is_instance(e) else None}
            if e.get("location"):
                info["location"] = dict({"type": "point"}, **mm(dict(e["location"], z=e.get("elevation", 0))))
            elif e.get("start") and e.get("end") and not e.get("path"):
                info["location"] = {"type": "curve", "start": mm(e["start"]), "end": mm(e["end"])}
            else:
                info["location"] = {"type": "unknown"}
            items.append(info)
        total = len(matching)
        truncated = offset + len(page) < total
        result = {"message": "{} element{} in view '{}'{}; returned {} starting at offset {}".format(
                      total, "s" if total != 1 else "", view["name"],
                      " (category '{}')".format(category) if category else "", len(items), offset),
                  "view_name": view["name"], "view_id": view["id"], "total": total, "total_elements": total,
                  "offset": offset, "limit": limit, "returned": len(items), "truncated": truncated,
                  "elements": items, "category_counts": counts}
        if truncated:
            result["note"] = "More elements available: call again with offset={}".format(offset + len(page))
        return ok_data(**result)

    # revit_mcp/view_management.py
    @api.route("/create_view/", methods=["POST"])
    def create_view(doc, request):
        data = body(request)
        view_type, name = data.get("view_type"), data.get("name")
        if not view_type:
            return fail("view_type is required (floor_plan, ceiling_plan, section, elevation, 3d)")
        if not name:
            return fail("name is required")
        props = {}
        if view_type in ("floor_plan", "ceiling_plan"):
            if not data.get("level_name"):
                return fail("level_name is required for {} views".format(view_type))
            level = strict_level(data["level_name"])
            if not level:
                return respond({"error": "Level '{}' not found".format(data["level_name"]),
                                "available_levels": level_names()}, 404)
            props = {"view_type": "FloorPlan" if view_type == "floor_plan" else "CeilingPlan",
                     "level": level["name"],
                     "family_type": "Floor Plan" if view_type == "floor_plan" else "Ceiling Plan"}
        elif view_type == "section":
            box = data.get("section_box")
            if not box:
                return fail("section_box is required for section views")
            direction = box.get("direction", {"x": 0, "y": 1, "z": 0})
            up = box.get("up", {"x": 0, "y": 0, "z": 1})
            d = [float(direction.get("x", 0)), float(direction.get("y", 1)), float(direction.get("z", 0))]
            u = [float(up.get("x", 0)), float(up.get("y", 0)), float(up.get("z", 1))]
            if not any(abs(c) > 1e-9 for c in d) or not any(abs(c) > 1e-9 for c in u):
                return fail("section_box direction and up must be non-zero vectors")
            cross = [u[1] * d[2] - u[2] * d[1], u[2] * d[0] - u[0] * d[2], u[0] * d[1] - u[1] * d[0]]
            if math.sqrt(sum(c * c for c in cross)) < 1e-6 * math.sqrt(sum(c * c for c in d)) * \
                    math.sqrt(sum(c * c for c in u)):
                return fail("section_box direction must not be parallel to up "
                            "(vertical sections need a horizontal direction)")
            props = {"view_type": "Section", "section_box": box, "family_type": "Building Section"}
        elif view_type == "3d":
            props = {"view_type": "ThreeD", "family_type": "3D View"}
        elif view_type == "elevation":
            if not of_kind("level"):  # no floor plan to host the elevation marker
                return respond({"error": "No floor plan view found to host the elevation marker"}, 500)
            props = {"view_type": "Elevation", "family_type": "Building Elevation"}
        else:
            return fail("Unsupported view_type '{}'. Use: floor_plan, ceiling_plan, section, elevation, 3d"
                        .format(view_type))
        if any(v["name"] == name and v["view_type"] == props["view_type"] for v in all_views()):
            # View.Name setter throws for a duplicate name; the route reports it as a 500
            return respond({"error": "Name \"{}\" is already in use. Enter a unique name.".format(name)}, 500)
        eid = add("view", name=name, scale=100, **props)
        return ok("Created {} view '{}'".format(view_type, name), view_id=eid, name=name,
                  view_type=props["view_type"])

    @api.route("/set_active_view/", methods=["POST"])
    def set_active_view(doc, request):
        view_name = body(request).get("view_name")
        if not view_name:
            return fail("view_name is required")
        view = find_view(view_name)
        if not view:
            return respond({"error": "View '{}' not found".format(view_name),
                            "available_views": sorted(v["name"] for v in all_views())[:30]}, 404)
        SIM["active_view"] = view["name"]
        bump()
        return ok("Switched to view '{}'".format(view_name), view_id=view["id"], name=view_name,
                  view_type=view["view_type"])

    # revit_mcp/editing.py
    def key_param_value(param):
        # Doubles come back in Revit's internal units (feet), as the real route does.
        if param["storage"] == "Double":
            return str(round(internal_value(param), 4))
        return str(param["value"]) if param["value"] not in (None, "") else None

    @api.route("/selected_elements/", methods=["GET"])
    def selected_elements(doc):
        items = []
        for eid in SIM["selection"]:
            e = MODEL["elements"].get(eid)
            if not e:
                continue
            info = {"id": eid, "category": category_of(e)[1], "type": element_name(e)}
            if e.get("level"):
                info["level"] = e["level"]
            params = element_params(e)
            values = {n: key_param_value(params[n]) for n in
                      ("Mark", "Comments", "Length", "Area", "Volume", "Width", "Height") if n in params}
            values = {k: v for k, v in values.items() if v}
            if values:
                info["parameters"] = values
            items.append(info)
        count = len(items)
        message = ("No elements currently selected" if count == 0 else "1 element currently selected"
                   if count == 1 else "{} elements currently selected".format(count))
        return ok(message, elements=items, count=count)

    @api.route("/modify_element/", methods=["POST"])
    def modify_element(doc, request):
        data = body(request)
        if not data:
            return fail("No data provided")
        element_id, parameters = data.get("element_id"), data.get("parameters", {})
        if element_id is None:
            return fail("No element_id provided")
        if not parameters:
            return fail("No parameters provided")
        e = MODEL["elements"].get(int(element_id))
        if not e:
            return fail("Element {} not found in the active model".format(element_id), 404)
        changes, failed = [], []
        for name, value in parameters.items():
            if name == "Pinned":   # a property, not a parameter (as in the real route)
                pinned = str(value).strip().lower() in ("1", "true", "yes")
                changes.append({"parameter": "Pinned", "old_value": str(bool(e.get("pinned"))),
                                "new_value": str(pinned), "status": "set"})
                e["pinned"] = pinned
                continue
            params = element_params(e)  # instance parameters only (LookupParameter on the element)
            param = params.get(name)
            if not param:
                failed.append({"parameter": name, "reason": "not found",
                               "available_parameters": sorted(params)[:20]})
                continue
            if param["read_only"]:
                failed.append({"parameter": name, "reason": "read-only"})
                continue
            # old_value in tool units (mm, m2, m3, degrees), like new_value
            old = str(round(float(param["value"] or 0), 3)) if param["storage"] == "Double" else \
                str(param["value"] if param["value"] is not None else "")
            try:
                error = set_param(e, name, param, value)
            except (TypeError, ValueError) as exc:
                error = "set failed: {}".format(exc)
            if error:
                failed.append({"parameter": name, "reason": error})
                continue
            changes.append({"parameter": name, "old_value": old, "new_value": str(value), "status": "set"})
        if not changes and failed:
            return respond({"error": "No parameter was changed: " + "; ".join(
                "{}: {}".format(f["parameter"], f["reason"]) for f in failed[:10]), "failed": failed}, 400)
        return ok("Modified {} parameter{} on element {}".format(len(changes), "s" if len(changes) != 1 else "",
                                                                 element_id),
                  element_id=element_id, changes=changes, failed=failed)

    # revit_mcp/parameters.py
    @api.route("/element_properties/<element_id>", methods=["GET"])
    def element_properties(doc, element_id, include_type_params=None):
        e = MODEL["elements"].get(int(element_id))  # a non-integer id raises -> 500, like the real route
        if not e:
            return fail("Element not found.", 404)
        params = []
        skip_type = str(include_type_params).strip().lower() in ("false", "0", "no")
        for instance, table in ((True, element_params(e)), (False, {} if skip_type else type_params(e))):
            for name, param in table.items():
                if any(p["name"] == name for p in params):
                    continue
                params.append({"name": name, "value": display_value(param), "storage_type": param["storage"],
                               "read_only": param["read_only"], "group": param["group"],
                               "is_instance": instance})
        return ok("Found {} parameters on element {}".format(len(params), element_id),
                  element_id=int(element_id), category=category_of(e)[1], family=family_of(e),
                  type=element_name(e) if type_params(e) else "", parameters=params,
                  parameter_count=len(params))

    @api.route("/set_parameter/", methods=["POST"])
    def set_parameter(doc, request):
        data = body(request)
        element_id, name, value = data.get("element_id"), data.get("parameter_name"), data.get("value")
        if element_id is None:
            return fail("element_id is required")
        if not name:
            return fail("parameter_name is required")
        if value is None:
            return fail("value is required")
        e = MODEL["elements"].get(int(element_id))
        if not e:
            return fail("Element {} not found".format(element_id), 404)
        instance = element_params(e)
        param, type_level = instance.get(name), False
        if not param and name in type_params(e):
            param, type_level = type_params(e)[name], True
        if not param:
            return respond({"error": "Parameter '{}' not found on element {}".format(name, element_id),
                            "available_parameters": sorted(instance)[:30]}, 404)
        if param["read_only"]:
            return respond({"error": "Parameter '{}' is read-only and cannot be modified.".format(name)}, 400)
        old = display_value(param)
        error = set_param(e, name, param, value, type_level)
        if error:
            return fail("Could not set '{}': {}".format(name, error))
        return ok("Set '{}' from '{}' to '{}' on element {}".format(name, old, value, element_id),
                  element_id=int(element_id), parameter_name=name, old_value=old, new_value=str(value))

    # revit_mcp/analysis.py
    @api.route("/ai_filter/", methods=["POST"])
    def ai_filter(doc, request):
        data = body(request)
        category, type_name = data.get("category"), data.get("type_name")
        max_elements = data.get("max_elements", 50)
        low, high = data.get("bounding_box_min"), data.get("bounding_box_max")
        candidates = sorted(MODEL["elements"].values(), key=lambda e: e["id"])
        if data.get("visible_in_view"):
            view = active_view()
            if view["view_type"] in ("Schedule", "DrawingSheet"):
                return fail("Current view type '{}' does not support element filtering — switch to a plan, "
                            "section, or 3D view".format(view["view_type"]))
            candidates = [e for e in candidates if in_view(e, view)]
        if category:
            if category not in BIC_NAMES:
                return fail("Invalid category: {}. Use BuiltInCategory names like OST_Walls, OST_Doors"
                            .format(category))
            candidates = [e for e in candidates if category_of(e)[0] == category]
        if low and high:
            lo = [float(low.get(k, 0)) for k in "xyz"]
            hi = [float(high.get(k, 0)) for k in "xyz"]

            def touches(e):
                box = bbox(e)
                return box is not None and all(box[0][i] <= hi[i] and lo[i] <= box[1][i] for i in range(3))
            candidates = [e for e in candidates if touches(e)]
        items, total = [], 0
        for e in candidates:
            if type_name and type_name.lower() not in element_name(e).lower():
                continue
            total += 1
            if len(items) >= max_elements:
                continue
            info = {"id": e["id"], "category": category_of(e)[1], "type": element_name(e)}
            if e.get("level"):
                info["level"] = e["level"]
            params = element_params(e)
            if params.get("Length") and params["Length"]["value"] is not None:
                info["length_mm"] = round(params["Length"]["value"], 0)
            height = params.get("Height") or params.get("Unconnected Height")
            if height and height["value"]:
                info["height_mm"] = round(height["value"], 0)
            items.append(info)
        label = category.replace("OST_", "").lower() if category else ("element" if total == 1 else "elements")
        return ok("Found {} {} matching filters".format(total, label), elements=items, count=len(items),
                  total_matched=total)

    @api.route("/room_data/", methods=["GET"])
    def room_data(doc):
        rooms = []
        for room in sorted(of_kind("room"), key=lambda r: r["id"]):
            params = element_params(room)
            rooms.append({"id": room["id"], "name": room.get("name") or "", "number": room.get("number") or "",
                          "level": room.get("level") or "", "area_sqm": round(params["Area"]["value"], 2),
                          "perimeter_mm": round(params["Perimeter"]["value"], 0),
                          "department": params["Department"]["value"]})
        return ok("Exported data for {} room{}".format(len(rooms), "s" if len(rooms) != 1 else ""),
                  rooms=rooms, count=len(rooms))

    MATERIALS = {"wall": "Concrete Masonry Units", "floor": "Concrete, Cast-in-Place gray",
                 "roof": "Roofing - EPDM Membrane", "ceiling": "Plasterboard", "beam": "Steel ASTM A992",
                 "column": "Stone, Limestone"}

    @api.route("/material_quantities/", methods=["POST"])
    def material_quantities(doc, request):
        wanted = body(request).get("categories")
        if wanted:
            unknown = [c for c in wanted if c not in BIC_NAMES]
            if unknown:
                return fail("Unknown categor{} {}: use built-in names such as OST_Walls, OST_Floors, "
                            "OST_Roofs".format("y" if len(unknown) == 1 else "ies", ", ".join(unknown)))
            categories = list(wanted)
        else:
            categories = ["OST_Walls", "OST_Floors", "OST_Roofs", "OST_Ceilings", "OST_StructuralColumns",
                          "OST_StructuralFraming"]
        totals = {}
        for e in MODEL["elements"].values():
            if category_of(e)[0] not in categories or e["kind"] not in MATERIALS:
                continue
            params = element_params(e)
            if e["kind"] == "wall":
                area, volume = params["Area"]["value"], params["Volume"]["value"]
            elif e["kind"] in ("floor", "roof", "ceiling"):
                area = params["Area"]["value"]
                volume = area * {"floor": thickness_of(e, 200), "roof": 300, "ceiling": 20}[e["kind"]] / 1000.0
            else:
                area, volume = 0.0, (length_of(e) or 3000) * 0.3 * 0.4 / 1000.0
            entry = totals.setdefault(MATERIALS[e["kind"]], [0.0, 0.0, 0])
            entry[0] += area
            entry[1] += volume
            entry[2] += 1
        materials = [{"name": name, "area_sqm": round(a, 2), "volume_cum": round(v, 3), "element_count": n}
                     for name, (a, v, n) in sorted(totals.items())]
        return ok("Material quantities from {} material{} across all categories".format(
            len(materials), "s" if len(materials) != 1 else ""), materials=materials,
            total_materials=len(materials))

    # revit_mcp/annotation.py
    DIMENSIONABLE = ("wall", "grid", "level", "detail_line", "room_separation", "beam")

    def anchor(e):
        if e.get("start") and e.get("end"):
            a, b = (path_of(e)[len(path_of(e)) // 2 - 1], path_of(e)[len(path_of(e)) // 2]) \
                if e.get("path") else (e["start"], e["end"])
            return {"x": (a["x"] + b["x"]) / 2, "y": (a["y"] + b["y"]) / 2, "z": 0}
        if e.get("location"):
            return e["location"]
        return None

    @api.route("/create_dimensions/", methods=["POST"])
    def create_dimensions(doc, request):
        data = body(request)
        if not data:
            return fail("No data provided")
        ids = data.get("element_ids", [])
        dimension_type = (data.get("dimension_type") or "linear").lower()
        if dimension_type == "angular":
            return fail("Angular dimensions are not supported; use 'linear' or 'aligned'")
        if dimension_type not in ("linear", "aligned"):
            return fail("Unknown dimension_type '{}'; use 'linear' or 'aligned'".format(dimension_type))
        if not ids:
            return fail("No element_ids provided")
        view = active_view()
        if view["view_type"] not in PLAN_VIEW_TYPES + ("Section", "Elevation", "Detail"):
            return fail("Current view does not support dimensions — switch to a plan, section, or elevation view")
        points = []
        for eid in ids:
            e = MODEL["elements"].get(int(eid))
            if not e:
                return fail("Element {} not found or not visible in the current view".format(eid), 404)
            if (e["kind"] in DIMENSIONABLE or is_instance(e)) and anchor(e):
                points.append(anchor(e))
        if len(points) < 2:
            return fail("Need at least 2 elements with valid geometry references to create a dimension")
        dx, dy = points[-1]["x"] - points[0]["x"], points[-1]["y"] - points[0]["y"]
        value = math.hypot(dx, dy) if dimension_type == "aligned" else max(abs(dx), abs(dy))
        eid = add("dimension", view=view["name"], elements=list(ids), dimension_type=dimension_type,
                  value=round(value), start=points[0], end=points[-1])
        created = [{"id": eid, "elements_dimensioned": ids, "value": "{:.0f}".format(value)}]
        return ok("Created 1 dimension annotation in the current view", created=created, count=1)

    def tag_point(e, offset=None):
        p = anchor(e) or (bbox(e) and {"x": (bbox(e)[0][0] + bbox(e)[1][0]) / 2,
                                       "y": (bbox(e)[0][1] + bbox(e)[1][1]) / 2, "z": 0})
        if not p:
            return None
        offset = offset or {}
        return {"x": p["x"] + float(offset.get("x", 0)), "y": p["y"] + float(offset.get("y", 0)),
                "z": p.get("z", 0)}

    def tagged_ids(view_name, tag_category=None):
        return {t["tagged"] for t in of_kind("tag")
                if t["view"] == view_name and (tag_category is None or t["category"] == tag_category)}

    @api.route("/tag_walls/", methods=["POST"])
    def tag_walls(doc, request):
        data = body(request)
        tag_types = TAG_TYPES["wall"][1]
        wanted = data.get("tag_type_name")
        if wanted and wanted not in tag_types:
            return fail("Wall tag type '{}' not found. Available: {}".format(
                wanted, ", ".join(sorted(tag_types))), 404)
        tag_type = wanted or tag_types[0]
        view = active_view()
        walls = [w for w in visible_elements(view) if w["kind"] == "wall"]
        if not walls:
            return fail("Current view has no walls to tag")
        done = tagged_ids(view["name"], "Wall Tags")
        placed, already, skipped = 0, 0, []
        for wall in walls:
            if wall["id"] in done:
                already += 1
                continue
            if view["view_type"] == "ThreeD":
                skipped.append({"wall_id": wall["id"],
                                "reason": "Tags can only be created in plan, section or elevation views, "
                                          "or a locked 3D view"})
                continue
            add("tag", bic="OST_WallTags", category="Wall Tags", type_name=tag_type, tagged=wall["id"],
                view=view["name"], location=tag_point(wall), elevation=0.0,
                leader=bool(data.get("use_leader", False)), orientation="horizontal")
            placed += 1
        result = {"tags_placed": placed, "walls_already_tagged": already, "walls_total": len(walls)}
        if skipped:
            result["skipped"] = skipped
        return ok("Tagged {} wall{} ({} already tagged, {} failed, {} total in view)".format(
            placed, "s" if placed != 1 else "", already, len(skipped), len(walls)), **result)

    # revit_mcp/tags.py
    @api.route("/tag_elements/", methods=["POST"])
    def tag_elements(doc, request):
        data = body(request)
        ids = data.get("element_ids", [])
        if not ids:
            return fail("element_ids is required and must not be empty")
        if data.get("view_name"):
            view = find_view(data["view_name"])
            if not view:
                return fail("View '{}' not found".format(data["view_name"]), 404)
        else:
            view = active_view()
        wanted = data.get("tag_type_name")
        tag_ids, skipped = [], []
        for eid in ids:
            e = MODEL["elements"].get(int(eid))
            if not e:
                skipped.append({"element_id": eid, "reason": "Element not found"})
                continue
            if e["kind"] not in TAG_TYPES:
                skipped.append({"element_id": eid, "reason": "No tag type found for category '{}'"
                                .format(category_of(e)[1])})
                continue
            tag_category, types = TAG_TYPES[e["kind"]]
            if wanted and wanted not in types:   # named but missing: skipped, never swapped
                skipped.append({"element_id": eid, "reason": "Tag type '{}' not found for category '{}'"
                                .format(wanted, category_of(e)[1])})
                continue
            point = tag_point(e, data.get("offset"))
            if not point:
                skipped.append({"element_id": eid, "reason": "Cannot determine element location"})
                continue
            if view["view_type"] in ("ThreeD", "Schedule", "DrawingSheet"):
                skipped.append({"element_id": eid, "reason": "Tag failed: tags cannot be placed in a {} view"
                                .format(view["view_type"])})
                continue
            bic = "OST_" + tag_category.replace(" ", "")
            tag_ids.append(add("tag", bic=bic, category=tag_category,
                               type_name=wanted or types[0], tagged=e["id"],
                               view=view["name"], location=point, elevation=0.0,
                               leader=bool(data.get("add_leader", False)),
                               orientation="vertical" if data.get("orientation") == "vertical" else "horizontal"))
        if not tag_ids and skipped:
            return respond({"error": "No element was tagged: " + "; ".join(
                "{}: {}".format(s["element_id"], s["reason"]) for s in skipped[:10]), "skipped": skipped}, 400)
        return ok("Tagged {} element{}, {} skipped".format(len(tag_ids), "s" if len(tag_ids) != 1 else "",
                                                           len(skipped)),
                  tagged_count=len(tag_ids), tag_ids=tag_ids, skipped=skipped)

    # revit_mcp/detail.py
    @api.route("/create_detail_line/", methods=["POST"])
    def create_detail_line(doc, request):
        data = body(request)
        if not data.get("start_point") or not data.get("end_point"):
            return fail("start_point and end_point are required")
        if data.get("view_name"):
            view = find_view(data["view_name"])
            if not view:
                return fail("View '{}' not found".format(data["view_name"]), 404)
        else:
            view = active_view()
        if view["view_type"] not in ("FloorPlan", "CeilingPlan", "Section", "Detail", "Elevation",
                                     "DraftingView", "AreaPlan"):
            return respond({"error": "Cannot create detail line — the specified view is not a plan or "
                                     "detail view."}, 400)
        start, end = pt(data["start_point"]), pt(data["end_point"])
        if math.dist((start["x"], start["y"], start["z"]), (end["x"], end["y"], end["z"])) < 0.8:
            return respond({"error": "Curve length is too small for Revit's tolerance (as in "
                                     "Line.CreateBound)."}, 500)
        style = data.get("line_style")
        if style and style not in LINE_STYLES:
            return fail("Line style '{}' not found. Available: {}".format(style, ", ".join(sorted(LINE_STYLES))), 404)
        eid = add("detail_line", view=view["name"], start=start, end=end,
                  type_name=style or "Thin Lines")
        return ok("Created detail line in view '{}'".format(view["name"]), line_id=eid, view_name=view["name"])

    # revit_mcp/rooms.py
    @api.route("/create_room_separation/", methods=["POST"])
    def create_room_separation(doc, request):
        data = body(request)
        lines = data.get("lines", [])
        if not lines:
            return fail("No lines provided")
        level_name, view_name = data.get("level_name"), data.get("view_name")
        level = None
        if level_name:
            level = strict_level(level_name)
            if not level:
                return respond({"error": "Level '{}' not found".format(level_name),
                                "available_levels": level_names()}, 404)
        if view_name:
            view = find_view(view_name, plans_only=True)
            if not view:
                return fail("View '{}' not found".format(view_name), 404)
        elif level:
            view = find_view(level["name"], plans_only=True)
            if not view:
                return fail("No plan view found for level '{}' — create a floor plan for it or pass view_name"
                            .format(level_name), 404)
        else:
            view = active_view()
            if view["view_type"] not in ("FloorPlan", "CeilingPlan", "AreaPlan"):
                return fail("Active view is not a plan view — specify a view_name or switch to a plan view")
        ids = [add("room_separation", level=view["level"], view=view["name"], start=pt(line.get("start_point", {})),
                   end=pt(line.get("end_point", {}))) for line in lines]
        return ok("Created {} room separation line{}".format(len(ids), "s" if len(ids) != 1 else ""),
                  line_count=len(ids), line_ids=ids)

    # revit_mcp/structure.py
    @api.route("/create_framing/", methods=["POST"])
    def create_framing(doc, request):
        data = body(request)
        if not data:
            return fail("No data provided")
        elements = data.get("elements", [])
        if not elements:
            return fail("No elements provided")
        levels = sorted(of_kind("level"), key=lambda l: l["elevation"])
        created, errors = [], []
        for idx, spec in enumerate(elements):
            start, end = pt(spec.get("start_point", {})), pt(spec.get("end_point", {}))
            if math.dist((start["x"], start["y"], start["z"]), (end["x"], end["y"], end["z"])) < 0.3048:
                errors.append("Element {}: start and end points are the same".format(idx))
                continue
            type_name = spec.get("type_name")
            if type_name and type_name not in FRAMING_TYPES:
                errors.append("Element {}: Framing type '{}' not found. Available types: {}".format(
                    idx, type_name, ", ".join(sorted(FRAMING_TYPES)[:10])))
                continue
            level = None
            if spec.get("level_name"):
                level = strict_level(spec["level_name"])
                if not level:
                    errors.append("Element {}: Level '{}' not found. Available levels: {}".format(
                        idx, spec["level_name"], ", ".join(level_names())))
                    continue
            elif levels:
                level = levels[0]
            if not level:
                errors.append("Element {}: the project has no levels to host the beam".format(idx))
                continue
            name = spec.get("name", "")
            type_name = type_name or next(iter(FRAMING_TYPES))
            eid = add("beam", level=level["name"], base=level["elevation"] + start["z"], start=start, end=end,
                      type_name=type_name, name=name, structural=True)
            created.append({"id": eid, "name": name, "type": type_name, "level": level["name"]})
        message = "Created {} structural framing element{}{}".format(
            len(created), "s" if len(created) != 1 else "", " on {}".format(created[0]["level"]) if created else "")
        result = {"created": created, "count": len(created)}
        if errors:
            result["errors"] = errors
        return ok(message, **result)

    # revit_mcp/mep.py
    def mep_level(name, z):
        levels = of_kind("level")
        if name:
            level = strict_level(name)
            if not level:
                return None, {"error": "Level '{}' not found".format(name), "available_levels": level_names()}
            return level, None
        if not levels:
            return None, None
        below = [l for l in levels if l["elevation"] <= z + 1]   # the level the point stands on
        return (max(below, key=lambda l: l["elevation"]) if below
                else min(levels, key=lambda l: l["elevation"])), None

    def mep_curve(kind, data, types, system_types):
        if not data.get("start_point") or not data.get("end_point"):
            return fail("start_point and end_point are required")
        start, end = pt(data["start_point"]), pt(data["end_point"])
        type_key = kind + "_type"
        type_name = data.get(type_key)
        if type_name and type_name not in types:
            return respond({"error": "{} type '{}' not found".format(kind.title(), type_name),
                            "available_{}_types".format(kind): list(types)}, 404)
        type_name = type_name or list(types)[0]
        system = data.get("system_type")
        if system and system not in system_types:
            return respond({"error": "System type '{}' not found".format(system),
                            "available_system_types": system_types}, 404)
        system = system or system_types[0]
        level, not_found = mep_level(data.get("level_name"), start["z"])
        if not_found:
            return respond(not_found, 404)
        if not level:
            return respond({"error": "No levels found in the project"}, 500)
        props = {"start": start, "end": end, "type_name": type_name, "system_type": system,
                 "level": level["name"]}
        if kind == "duct":
            shape = DUCT_TYPES[type_name]
            label = "duct type '{}' ({} shape)".format(type_name, shape)
            for key in ("diameter", "width", "height"):
                if data.get(key) and (key == "diameter") != (shape == "Round"):
                    return fail("{} does not apply to {} — use diameter for round ducts, width/height for "
                                "rectangular or oval ducts".format(key, label))
            if shape == "Round":
                props["diameter"] = float(data.get("diameter") or 250)
            else:
                props.update(width=float(data.get("width") or 300), height=float(data.get("height") or 200))
        else:
            props["diameter"] = float(data.get("diameter") or 50)
        eid = add(kind, **props)
        return ok("Created {} on level '{}'".format(kind, level["name"]),
                  **{kind + "_id": eid, "system_type": system, type_key: type_name, "level": level["name"]})

    @api.route("/create_duct/", methods=["POST"])
    def create_duct(doc, request):
        return mep_curve("duct", body(request), DUCT_TYPES, MECHANICAL_SYSTEM_TYPES)

    @api.route("/create_pipe/", methods=["POST"])
    def create_pipe(doc, request):
        return mep_curve("pipe", body(request), PIPE_TYPES, PIPING_SYSTEM_TYPES)

    @api.route("/create_mep_system/", methods=["POST"])
    def create_mep_system(doc, request):
        data = body(request)
        system_type, system_name = data.get("system_type"), data.get("system_name")
        if not system_type:
            return fail("system_type is required (mechanical or piping)")
        if not system_name:
            return fail("system_name is required")
        if system_type not in ("mechanical", "piping"):
            return fail("system_type must be 'mechanical' or 'piping'")
        ids = [int(i) for i in data.get("element_ids", [])]
        for eid in ids:
            if eid not in MODEL["elements"]:
                return fail("Element {} not found".format(eid), 404)
        if not ids:
            return respond({"error": "element_ids is required. Provide IDs of ducts/pipes to group into a system.",
                            "hint": "Create ducts or pipes first, then group them."}, 400)
        members = [MODEL["elements"][i] for i in ids]
        existing = sorted({e["system_id"] for e in members if e.get("system_id")})
        if existing:
            system = MODEL["elements"][existing[0]]
            system["name"] = system_name
            bump()
            message = ("Renamed existing {} system {} to '{}' (the elements were already in a system; no new "
                       "system was created)".format(system_type, system["id"], system_name))
            return ok(message, system_id=system["id"], system_name=system_name, system_type=system_type,
                      element_count=len(ids), renamed_existing=True)
        connected = [e for e in members if e["kind"] in ("duct", "pipe")]
        if not connected:
            return respond({"error": "None of the elements has a free MEP connector. Ducts, pipes, air "
                                     "terminals, mechanical equipment and fixtures have connectors (walls and "
                                     "floors do not); connectors already in a system cannot be reused."}, 400)
        domain = "duct" if system_type == "mechanical" else "pipe"
        if any(e["kind"] != domain for e in connected):
            return respond({"error": "The connectors are not of the {} domain required by a {} system".format(
                "HVAC" if domain == "duct" else "piping", system_type)}, 500)
        bic, category = (("OST_DuctSystem", "Duct Systems") if domain == "duct"
                         else ("OST_PipingSystem", "Piping Systems"))
        sid = add("mep_system", name=system_name, system_type=system_type, bic=bic, category=category,
                  element_ids=[e["id"] for e in connected])
        for e in connected:
            e["system_id"] = sid
        return ok("Created {} system '{}'".format(system_type, system_name), system_id=sid,
                  system_name=system_name, system_type=system_type, element_count=len(ids),
                  renamed_existing=False)

    # revit_mcp/transforms.py
    @api.route("/transform_elements/", methods=["POST"])
    def transform_elements(doc, request):
        data = body(request)
        ids, operation = data.get("element_ids", []), data.get("operation")
        if not ids:
            return fail("element_ids is required and must not be empty")
        if not operation:
            return fail("operation is required (move, copy, rotate, mirror)")
        if operation not in ("move", "copy", "rotate", "mirror"):
            return fail("Invalid operation '{}'. Use: move, copy, rotate, mirror".format(operation))
        targets = []
        for eid in ids:
            e = MODEL["elements"].get(int(eid))
            if not e:
                return fail("Element {} not found".format(eid), 404)
            if e.get("pinned"):
                return respond({"error": "Element {} is pinned. Unpin it first: modify_element with {{\"Pinned\": false}}.".format(eid)}, 409)
            targets.append(e)

        def vec(key):
            v = data.get(key) or {}
            return {k: float(v.get(k, 0)) for k in "xyz"}

        if operation in ("move", "copy"):
            if not data.get("vector"):
                return fail("vector is required for {} operation".format(operation))
            op = ("move", vec("vector"))
        elif operation == "rotate":
            if not data.get("axis_point"):
                return fail("axis_point is required for rotate operation")
            if data.get("angle") is None:
                return fail("angle is required for rotate operation")
            op = ("rotate", vec("axis_point"), float(data["angle"]))
        else:
            plane = data.get("mirror_plane")
            if not plane:
                return fail("mirror_plane is required for mirror operation")
            normal = plane.get("normal") or {"y": 1}
            n = {k: float(normal.get(k, 0)) for k in "xyz"}
            size = math.sqrt(sum(c * c for c in n.values()))
            if size < 1e-9:
                return fail("mirror_plane.normal must not be a zero vector")
            origin = plane.get("origin") or {}
            op = ("mirror", {k: float(origin.get(k, 0)) for k in "xyz"}, {k: c / size for k, c in n.items()})
        new_ids = []
        if operation == "copy":
            import copy
            for e in targets:
                clone = copy.deepcopy(e)
                clone.pop("id", None)
                clone.pop("system_id", None)
                transform_element(clone, op)
                new_ids.append(add(clone.pop("kind"), **clone))
        else:
            moving = {e["id"] for e in targets}
            hosted = [h for h in MODEL["elements"].values() if h.get("host") in moving and h["id"] not in moving]
            for e in targets + hosted:  # hosted doors and windows move with their wall
                transform_element(e, op)
            bump()
        verb = {"move": "Moved", "copy": "Copied", "rotate": "Rotated", "mirror": "Mirrored"}[operation]
        result = {"operation": operation, "count": len(targets)}
        if new_ids:
            result["new_element_ids"] = new_ids
        return ok("{} {} element{}".format(verb, len(targets), "s" if len(targets) != 1 else ""), **result)

    # revit_mcp/clash.py
    @api.route("/clash_check/", methods=["POST"])
    def clash_check(doc, request):
        data = body(request)
        max_clashes = int(data.get("max_clashes", 200))
        a_names = data.get("set_a_categories") or []
        b_names = data.get("set_b_categories") or []
        if not a_names and not b_names:
            a_names = list(CLASH_DEFAULT)

        def resolve(names):
            found, unknown = [], []
            for name in names:
                n = str(name).strip()
                n = n if n.startswith("OST_") else CLASH_ALIASES.get(n.lower(), n)
                (found if n in BIC_NAMES else unknown).append(n if n in BIC_NAMES else name)
            return found, unknown

        a_bics, a_unknown = resolve(a_names)
        b_bics, b_unknown = resolve(b_names) if b_names else (list(a_bics), [])
        if not a_bics or not b_bics:
            return respond({"error": "No valid categories to check", "unknown_categories": a_unknown + b_unknown,
                            "hint": "Use BuiltInCategory ids like OST_Walls or aliases like 'ducts', 'beams'."},
                           400)
        elements = sorted(MODEL["elements"].values(), key=lambda e: e["id"])
        set_a = [e for e in elements if category_of(e)[0] in a_bics]
        set_b = [e for e in elements if category_of(e)[0] in b_bics]

        def joined(a, b):
            # Revit auto-joins walls that meet, and cuts hosts for their inserts:
            # neither is reported as an interference.
            if a.get("host") == b["id"] or b.get("host") == a["id"]:
                return True
            if a["kind"] == b["kind"] == "wall":
                ends = [p for w in (a, b) for p in (path_of(w)[0], path_of(w)[-1])]
                return any(math.hypot(p["x"] - q["x"], p["y"] - q["y"]) < 1.0
                           for p in ends[:2] for q in ends[2:])
            return False

        def describe(e):
            return {"id": e["id"], "name": element_name(e), "category": category_of(e)[1]}

        clashes, seen, truncated, note = [], set(), False, None
        for a in set_a:
            box_a = bbox(a)
            if box_a is None:
                continue
            for b in set_b:
                box_b = bbox(b)
                if b["id"] == a["id"] or box_b is None:
                    continue
                pair = tuple(sorted((a["id"], b["id"])))
                if pair in seen or joined(a, b):
                    continue
                if not all(box_a[0][i] < box_b[1][i] - 0.5 and box_b[0][i] < box_a[1][i] - 0.5
                           for i in range(3)):
                    continue
                seen.add(pair)
                clashes.append({"element_a": describe(a), "element_b": describe(b), "location_mm": {
                    k: round((box_b[0][i] + box_b[1][i]) / 2.0, 1) for i, k in enumerate("xyz")}})
                if len(clashes) >= max_clashes:
                    truncated = True
                    note = "Stopped at max_clashes ({}); raise it to see more.".format(max_clashes)
                    break
            if truncated:
                break
        result = {"clash_count": len(clashes), "truncated": truncated,
                  "checked": {"set_a_categories": a_names, "set_b_categories": b_names or a_names,
                              "set_a_element_count": len(set_a), "set_a_elements_checked": len(set_a)},
                  "clashes": clashes,
                  "note": "Auto-joined concrete and geometry-less elements (e.g. rebar) are not reported by "
                          "Revit's interference logic."}
        if note:
            result["truncation_note"] = note
        return ok("Found {} clash(es)".format(len(clashes)), **result)

    # revit_mcp/colors.py
    def view_category_elements(category_name):
        """(error response, elements of the category in the active view)."""
        if category_name not in CATEGORY_NAMES:
            return fail("Category '{}' not found".format(category_name), 404), None
        return None, [e for e in visible_elements(active_view()) if category_of(e)[1] == category_name]

    @api.route("/color_splash/", methods=["POST"])
    def color_splash(doc, request):
        data = body(request)
        category_name, parameter_name = data.get("category_name"), data.get("parameter_name")
        if not category_name or not parameter_name:
            return fail("category_name and parameter_name are required")
        error, elements = view_category_elements(category_name)
        if error:
            return error
        if not elements:
            return fail("No elements of category '{}' in the active view".format(category_name), 404)
        groups, raw = {}, {}
        for e in elements:  # a parameter the element lacks groups it under "None", as in the real route
            param = element_params(e).get(parameter_name) or type_params(e).get(parameter_name)
            shown = display_value(param) if param and param["value"] not in (None, "") else "None"
            groups.setdefault(shown, []).append(e)
            raw[shown] = param["value"] if param and isinstance(param["value"], (int, float)) else shown

        if list(groups) == ["None"] and not any(
                parameter_name in element_params(e) or parameter_name in type_params(e) for e in elements[:50]):
            names = sorted(set(element_params(elements[0])) | set(type_params(elements[0])))
            return fail("No '{}' element has a parameter '{}'. Its parameters: {}".format(
                category_name, parameter_name, ", ".join(names[:60])), 404)

        def order(value):
            if value == "None":
                return (2, 0)
            try:
                return (0, float(raw[value]))
            except (TypeError, ValueError):
                return (1.5, str(value).lower())

        values = sorted(groups, key=order)
        use_gradient, custom = bool(data.get("use_gradient", False)), data.get("custom_colors")
        if custom:
            colors = [hex_color(c) for c in custom[:len(values)]]
            colors += distinct_colors(len(values) - len(colors))
        elif use_gradient:
            colors = [gradient_color(i / max(1, len(values) - 1)) for i in range(len(values))]
        else:
            colors = distinct_colors(len(values))
        overrides = SIM["overrides"].setdefault(active_view()["name"], {})
        assignments = {}
        for i, value in enumerate(values):
            assignments[value] = {"color": colors[i], "element_count": len(groups[value]), "sort_index": i}
            for e in groups[value]:
                overrides[e["id"]] = colors[i]
        bump()
        return ok("Successfully colored {} elements in {} color groups".format(len(elements), len(values)),
                  category=category_name, parameter=parameter_name, color_assignments=assignments,
                  statistics={"total_elements": len(elements), "elements_colored": len(elements),
                              "unique_parameter_values": len(values), "use_gradient": use_gradient,
                              "sorted_values": values})

    @api.route("/clear_colors/", methods=["POST"])
    def clear_colors(doc, request):
        category_name = body(request).get("category_name")
        if not category_name:
            return fail("category_name is required")
        error, elements = view_category_elements(category_name)
        if error:
            return error
        if not elements:
            return ok("No elements of category '{}' in the active view; nothing to clear".format(category_name),
                      category=category_name, elements_processed=0)
        overrides = SIM["overrides"].get(active_view()["name"], {})
        for e in elements:
            overrides.pop(e["id"], None)
        bump()
        return ok("Successfully cleared color overrides for {} elements".format(len(elements)),
                  category=category_name, elements_processed=len(elements))

    @api.route("/list_category_parameters/", methods=["POST"])
    def list_category_parameters(doc, request):
        category_name = body(request).get("category_name")
        if not category_name:
            return fail("category_name is required")
        if category_name not in CATEGORY_NAMES:
            return fail("Category '{}' not found".format(category_name), 404)
        elements = sorted((e for e in MODEL["elements"].values() if category_of(e)[1] == category_name),
                          key=lambda e: e["id"])
        if not elements:
            return fail("No elements found in category '{}'".format(category_name), 404)
        params = sorted(({"name": name, "storage_type": p["storage"],
                          "has_value": p["value"] not in (None, ""),
                          "sample_value": display_value(p) if p["value"] not in (None, "") else "N/A"}
                         for name, p in element_params(elements[0]).items()), key=lambda p: p["name"])
        return ok_data(category=category_name, parameter_count=len(params), parameters=params)

    # revit_mcp/placement.py
    def family_table():
        families = list(list_families(None).data["families"])
        return families + SIM["loaded_families"]

    @api.route("/list_family_categories/", methods=["GET"])
    def list_family_categories(doc):
        counts = {}
        for family in family_table():  # one entry per family type, as the real route counts symbols
            counts[family["category"]] = counts.get(family["category"], 0) + len(family.get("types") or [1])
        return respond({"categories": dict(sorted(counts.items())), "total_categories": len(counts),
                        "status": "success"})

    @api.route("/load_family/", methods=["POST"])
    def load_family(doc, request):
        from revit_mcp.paths import check_path
        file_path = body(request).get("file_path")
        if not file_path:
            return fail("file_path is required (full path to a .rfa file)")
        file_path, error = check_path(file_path, extensions=(".rfa",))
        if error:
            return fail(error)
        if not os.path.exists(local_path(file_path)):
            return fail("Family file not found: {}".format(file_path), 404)
        name = os.path.splitext(file_path.replace("\\", "/").split("/")[-1])[0]
        if any(f["family_name"] == name for f in family_table()):
            return ok_data(status="already_loaded", family_name=name, file_path=file_path,
                           message="Family '{}' was already loaded (or no new types added)".format(name))
        SIM["loaded_families"].append({"family_name": name, "category": "Generic Models", "types": [name]})
        bump()
        return ok("Loaded family '{}'. Its types are now available to place_family.".format(name),
                  family_name=name, file_path=file_path)

    # revit_mcp/interop.py
    @api.route("/link_file/", methods=["POST"])
    def link_file(doc, request):
        from revit_mcp.paths import check_path
        data = body(request)
        if not data.get("file_path"):
            return fail("file_path is required")
        file_path, error = check_path(data["file_path"])
        if error:
            return fail(error)
        if not os.path.exists(local_path(file_path)):
            return respond({"error": "File not found at the specified path."}, 404)
        mode = data.get("mode", "link")
        position = data.get("position")
        try:
            offset = {k: float((position or {}).get(k, 0) or 0) for k in "xyz"}
        except (TypeError, ValueError, AttributeError):
            return fail("position must be an object with numeric x, y, z in mm")
        name = file_path.replace("\\", "/").split("/")[-1]
        ext = os.path.splitext(name)[1].lower()
        if ext in (".sat", ".skp", ".3dm"):
            mode = "import"
        elif ext in (".dwg", ".dxf", ".dgn"):
            mode = "link" if mode == "link" else "import"
        elif ext != ".rvt":
            return fail("Unsupported file type '{}'. Supported: DWG, DXF, DGN, SAT, SKP, 3DM, RVT".format(ext))
        moved = any(abs(v) > 1e-9 for v in offset.values())
        props = {"bic": "OST_RvtLinks", "category": "RVT Links"} if ext == ".rvt" else \
            {"bic": "OST_ImportObjectStyles", "category": name}
        eid = add("link", file_name=name, file_type=ext.lstrip(".").upper(), mode=mode, location=offset,
                  elevation=offset["z"], **props)
        return ok("{}ed file '{}'".format(mode.capitalize(), name), moved_to_position=moved, element_id=eid,
                  file_name=name, file_type=ext.lstrip(".").upper(), mode=mode)

    # revit_mcp/documentation.py
    @api.route("/create_sheet/", methods=["POST"])
    def create_sheet(doc, request):
        data = body(request)
        number, name = data.get("sheet_number"), data.get("sheet_name", "Unnamed Sheet")
        title_block = data.get("title_block_name")
        if title_block and title_block not in TITLE_BLOCKS:
            return fail("Title block '{}' not found. Available: {}".format(
                title_block, ", ".join(sorted(TITLE_BLOCKS))), 404)
        title_block = title_block or TITLE_BLOCKS[0]
        sheets = of_kind("sheet")
        if number and any(s["sheet_number"] == number for s in sheets):
            return fail("Sheet number '{}' already exists in the project".format(number))
        if not number:  # Revit numbers new sheets A101, A102, ...
            used = {s["sheet_number"] for s in sheets}
            number = next("A{}".format(n) for n in range(101, 10000) if "A{}".format(n) not in used)
        name = name or "Unnamed"
        eid = add("sheet", sheet_number=number, name=name, title_block=title_block, view_type="DrawingSheet",
                  family_type="Sheet", scale=1)
        return ok("Created sheet {} - {}".format(number, name), created={
            "id": eid, "sheet_number": number, "sheet_name": name, "title_block": title_block})

    SCHEDULE_FIELDS = ["Family", "Family and Type", "Type", "Count", "Comments", "Mark", "Level", "Phase Created"]
    SCHEDULE_EXTRA = {"OST_Walls": ["Length", "Area", "Volume", "Unconnected Height", "Base Constraint", "Width"],
                      "OST_Rooms": ["Name", "Number", "Area", "Perimeter", "Department", "Occupancy"],
                      "OST_Doors": ["Width", "Height", "Fire Rating"], "OST_Windows": ["Width", "Height"],
                      "OST_Floors": ["Area", "Perimeter", "Default Thickness"],
                      "OST_DuctCurves": ["Length", "Size", "System Type"],
                      "OST_PipeCurves": ["Length", "Size", "System Type"]}

    @api.route("/create_schedule/", methods=["POST"])
    def create_schedule(doc, request):
        data = body(request)
        if not data:
            return fail("No data provided")
        category = data.get("category")
        if not category:
            return fail("No category provided")
        if category not in BIC_NAMES:
            return fail("Invalid category '{}' — use a valid BuiltInCategory name like OST_Walls, OST_Rooms, "
                        "OST_Doors".format(category))
        available = SCHEDULE_FIELDS + SCHEDULE_EXTRA.get(category, [])
        fields = data.get("fields")
        added = [f for f in fields if f in available] if fields else available[:5]
        missing = [f for f in fields if f not in available] if fields else []
        name = data.get("schedule_name") or "{} Schedule".format(category.replace("OST_", ""))
        if any(s["name"] == name for s in of_kind("schedule")):
            return respond({"error": "Name \"{}\" is already in use. Enter a unique name.".format(name)}, 500)
        rows = len([e for e in MODEL["elements"].values() if category_of(e)[0] == category])
        eid = add("schedule", name=name, bic_scheduled=category, fields=added, view_type="Schedule",
                  family_type="Schedule", scale=1)
        label = category.replace("OST_", "").lower()
        result = {"created": {"id": eid, "name": name, "category": label, "fields": added, "row_count": rows}}
        if missing:
            result.update(fields_not_found=missing, available_fields=sorted(available)[:30])
        return ok("Created {} schedule with {} field{} and {} row{}".format(
            label, len(added), "s" if len(added) != 1 else "", rows, "s" if rows != 1 else ""), **result)

    EXPORT_STUBS = {"pdf": b"%PDF-1.4\n% simulated Revit export\n%%EOF\n", "dwg": b"AC1032 simulated DWG\n",
                    "jpg": b"\xff\xd8\xff\xe0 simulated JPEG \xff\xd9"}

    @api.route("/export_document/", methods=["POST"])
    def export_document(doc, request):
        from revit_mcp.paths import check_path
        data = body(request)
        fmt = str(data.get("format", "pdf")).lower()
        resolution = data.get("resolution", 300)
        if fmt not in ("pdf", "png", "jpg", "dwg"):
            return fail("Format '{}' not supported — use pdf, png, jpg, or dwg".format(data.get("format")))
        if data.get("view_name"):
            view = find_view(data["view_name"])
            if not view:
                return fail("View '{}' not found in the project".format(data["view_name"]), 404)
        else:
            view = active_view()
        safe = view["name"]
        for ch in '\\/:*?"<>| ':
            safe = safe.replace(ch, "_")
        note = None
        if fmt in ("png", "jpg"):
            try:
                dpi = min((72, 150, 300, 600), key=lambda d: abs(d - float(resolution)))
            except (TypeError, ValueError):
                dpi = 300
            if str(dpi) != str(resolution):
                note = "Resolution {} DPI rounded to the nearest supported value, {} DPI".format(resolution, dpi)
            label = {"FloorPlan": "Floor Plan", "CeilingPlan": "Reflected Ceiling Plan", "ThreeD": "3D View",
                     "Section": "Section", "Elevation": "Elevation"}.get(view["view_type"], view["view_type"])
            file_name = "{} - {} - {}.{}".format(safe, label, view["name"], fmt)
        else:
            file_name = "{}.{}".format(safe, fmt)
        # Revit writes to %USERPROFILE%\Documents\RevitMCPExport; the simulator to sim/.state/output.
        folder = os.path.join(FS["root"] or OUTPUT_DIR, "RevitMCPExport") if os.name == "nt" \
            else "C:\\Users\\sim\\Documents\\RevitMCPExport"
        file_path, error = check_path(folder + "\\" + file_name if os.name != "nt"
                                      else os.path.join(folder, file_name))
        if error:
            return fail(error)
        content = tiny_png(seed=view["id"]) if fmt == "png" else EXPORT_STUBS[fmt]
        os.makedirs(os.path.dirname(local_path(file_path)), exist_ok=True)
        with open(local_path(file_path), "wb") as handle:
            handle.write(content)
        size_kb = int(len(content) / 1024)
        result = {"exported": {"view_name": view["name"], "format": fmt, "file_path": file_path,
                               "file_size_kb": size_kb}}
        if note:
            result["note"] = note
        return ok("Exported '{}' to {} ({} KB)".format(view["name"], fmt.upper(), size_kb), **result)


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
        reset_model()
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


def setup(secured=True):
    """Load the real startup.py through the pyRevit shim and register the routes.

    Returns how many real route modules were replaced by simulated ones. Runs
    once per process; later calls only return. Sets REVIT_MCP_TOKEN_FILE to the
    simulator's token file (and drops REVIT_MCP_TOKEN), so an MCP client in the
    same process finds the same token, as main.read_revit_token() does.
    """
    if SETTINGS.get("skipped") is not None:
        return SETTINGS["skipped"]
    os.makedirs(STATE, exist_ok=True)
    os.environ["REVIT_MCP_TOKEN_FILE"] = TOKEN_FILE
    os.environ.pop("REVIT_MCP_TOKEN", None)
    pyrevit_shim.install(DOC)
    # Another pyrevit stand-in may have loaded startup.py or a route module in
    # this process (the test suite does): load them again against the shim.
    for name in [n for n in sys.modules if n == "startup" or n.startswith("revit_mcp.")]:
        if name not in ("revit_mcp.auth", "revit_mcp.paths"):
            del sys.modules[name]

    import logging

    import revit_mcp
    logging.getLogger("startup").setLevel(logging.CRITICAL)
    import startup  # the REAL startup.py: loads the token, wraps the API in GuardedAPI

    # Without pyrevit.DB the real route modules (except status) fail to import,
    # as expected outside Revit; the simulator provides its own versions.
    skipped = len(revit_mcp.REGISTRATION_FAILURES)
    revit_mcp.REGISTRATION_FAILURES[:] = []
    SETTINGS["secured"] = secured
    SETTINGS["token"] = startup.TOKEN
    register_sim_routes(startup.api if secured else startup.api._api)
    SETTINGS["skipped"] = skipped
    return skipped


def start(port, extras=False, secured=True):
    """Serve the simulated routes on 127.0.0.1:port (0 picks a free port).

    extras=True also serves the viewer and the /sim/ control pages. Returns
    the ThreadingHTTPServer; its server_address[1] is the port.
    """
    setup(secured)
    handler = pyrevit_shim.make_handler_class(DOC, on_request, serve_extra if extras else None)
    return pyrevit_shim.serve(port, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--insecure", action="store_true",
                        help="register routes without the token check (how master behaves)")
    parser.add_argument("--port", type=int, default=48884)
    parser.add_argument("--attacker-port", type=int, default=48886)
    args = parser.parse_args()

    skipped = setup(secured=not args.insecure)
    start(args.port, extras=True)
    from http.server import ThreadingHTTPServer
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
