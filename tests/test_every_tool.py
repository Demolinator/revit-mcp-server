# -*- coding: utf-8 -*-
"""Every MCP tool, end to end, against the Revit simulator. No Revit required.

The simulator (sim/revit_sim.py) is served in-process on a free localhost port:
the real startup.py and its token check, plus simulated routes with the same
paths and payloads as revit_mcp/*.py. A real main.RevitClient talks to it, the
tools are registered on a fresh FastMCP, and every call goes through the MCP
protocol (an in-memory client session), exactly as an AI client would.

Each tool gets realistic successful calls and, per tool family, at least one
realistic failure (unknown level / view / element ...) that must come back as a
ToolError with a useful message. Known gaps between what a tool promises and
what its route does were documented as strict xfails; all have since been fixed.

Files are written only under a pytest tmp dir. On Windows the tools get real
paths there; elsewhere they get C:\\ paths that the simulator maps into it.
"""

import asyncio
import base64
import json
import os
import sys

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ImageContent

import main
import tools

SIM_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sim")
sys.path.insert(0, SIM_DIR)
import revit_sim  # noqa: E402  (importing it installs nothing; setup() does)

CALLED = set()  # tool names called at least once (checked by the last test)


class Harness(object):
    """Calls tools through an MCP client session against the simulator."""

    def __init__(self, mcp, loop, tmp):
        self.mcp = mcp
        self.loop = loop
        self.tmp = tmp

    def session(self, action):
        async def go():
            async with create_connected_server_and_client_session(self.mcp._mcp_server) as client:
                return await action(client)
        return self.loop.run_until_complete(go())

    def call(self, tool, /, **args):
        """Call a tool; return its text (or ImageContent), raise ToolError if isError."""
        CALLED.add(tool)
        result = self.session(lambda client: client.call_tool(tool, args))
        texts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
        if result.isError:
            raise ToolError("\n".join(texts))
        if texts:
            return "\n".join(texts)
        return result.content[0]

    def data(self, tool, /, **args):
        """Call a tool and parse the JSON that follows its message line."""
        return payload(self.call(tool, **args))

    def fails(self, tool, /, *expected, **args):
        """Call a tool that must fail; check its message names every expected text."""
        with pytest.raises(ToolError) as caught:
            self.call(tool, **args)
        message = str(caught.value)
        for text in expected:
            assert text in message, message
        return message

    def path(self, name):
        """(path the tool is given, where the file really is)."""
        if os.name == "nt":
            path = os.path.join(str(self.tmp), name)
            return path, path
        path = "C:\\revit-mcp-tests\\" + name
        return path, revit_sim.local_path(path)


def payload(text):
    """The JSON part of a tool result ("message\\n{...}" or just "{...}")."""
    try:
        return json.loads(text)
    except ValueError:
        return json.loads(text.split("\n", 1)[1])


@pytest.fixture(scope="module")
def h(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("revit_sim")
    mp = pytest.MonkeyPatch()
    # The simulator loads the real startup.py against its own pyrevit shim;
    # put back whatever other tests had in sys.modules afterwards.
    for name in ("startup", "pyrevit", "pyrevit.routes", "pyrevit.revit"):
        mp.delitem(sys.modules, name, raising=False)
    for name in [n for n in sys.modules if n.startswith("revit_mcp.")]:
        mp.setitem(sys.modules, name, sys.modules[name])
    mp.setenv("REVIT_MCP_TOKEN_FILE", revit_sim.TOKEN_FILE)
    for name in ("REVIT_MCP_TOKEN", "REVIT_MCP_ALLOWED_DIRS", "REVIT_MCP_ALLOW_CODE"):
        mp.delenv(name, raising=False)
    mp.setitem(revit_sim.FS, "root", str(tmp))

    server = revit_sim.start(0)
    port = server.server_address[1]
    # The token comes the way the MCP server reads it: REVIT_MCP_TOKEN_FILE,
    # which setup() pointed at the simulator's token file.
    client = main.RevitClient(root="http://127.0.0.1:{}/revit_mcp".format(port),
                              token_loader=main.read_revit_token)
    mcp = FastMCP("revit-mcp-under-test")
    tools.register_tools(mcp, client.get, client.post, client.image)
    loop = asyncio.new_event_loop()
    harness = Harness(mcp, loop, tmp)
    harness.client = client
    harness.port = port
    try:
        yield harness
    finally:
        if client._http is not None:
            loop.run_until_complete(client._http.aclose())
        loop.close()
        server.shutdown()
        server.server_close()
        revit_sim.reset_model()
        mp.undo()


def p(x, y, z=0):
    return {"x": x, "y": y, "z": z}


def build(h):
    """Reset the model and build a one-room office through the tools.

    Level 1 (0) and Level 2 (3500); a 10 x 6 m room of four 3.5 m walls on a
    floor; grids A and B; a door and a window in the south wall; a desk; a room.
    Returns the element ids.
    """
    revit_sim.reset_model()
    ids = {}
    h.call("create_level", levels=[{"name": "Level 1", "elevation": 0},
                                   {"name": "Level 2", "elevation": 3500}])
    h.call("create_grid", grids=[{"name": "A", "start_point": p(0, -2000), "end_point": p(0, 8000)},
                                 {"name": "B", "start_point": p(10000, -2000), "end_point": p(10000, 8000)}])
    corners = [p(0, 0), p(10000, 0), p(10000, 6000), p(0, 6000)]
    floor = h.data("create_surface_based_element", elements=[{
        "element_type": "floor", "level_name": "Level 1",
        "boundary": [{"p0": corners[i], "p1": corners[(i + 1) % 4]} for i in range(4)]}])
    ids["floor"] = floor["elements"][0]["id"]
    walls = h.data("create_line_based_element", elements=[
        {"element_type": "wall", "level_name": "Level 1", "start_point": corners[i],
         "end_point": corners[(i + 1) % 4], "height": 3500, "type_name": "Generic - 200mm"}
        for i in range(4)])
    ids["south"], ids["east"], ids["north"], ids["west"] = [w["id"] for w in walls["elements"]]
    placed = h.data("place_families", instances=[
        {"family_name": "Single-Flush", "type_name": "0915 x 2134mm", "x": 2000, "y": 0,
         "level_name": "Level 1"},
        {"family_name": "Fixed", "type_name": "1200 x 1200mm", "x": 6000, "y": 0, "z": 900,
         "level_name": "Level 1"},
        {"family_name": "Desk", "type_name": "1525 x 762mm", "x": 5000, "y": 3000, "rotation": 0,
         "level_name": "Level 1"}])
    ids["door"], ids["window"], ids["desk"] = [d["element_id"] for d in placed["done"]]
    room = h.data("create_room", level_name="Level 1", location={"x": 5000, "y": 3000},
                  name="Office", number="101")
    ids["room"] = room["room_id"]
    return ids


def element(eid):
    return revit_sim.MODEL["elements"][eid]


# --- status and model ------------------------------------------------------------

def test_status_and_model_info(h):
    build(h)
    status = h.call("get_revit_status")
    assert "active" in status and "authentication: ok" in status
    info = h.data("get_revit_model_info")
    assert info["element_counts"]["wall"] == 4
    assert [lv["name"] for lv in info["levels"]] == ["Level 1", "Level 2"]
    levels = h.data("list_levels")
    assert [lv["elevation_mm"] for lv in levels["levels"]] == [0, 3500]
    stats = h.data("analyze_model_statistics")
    assert stats["wall_count"] == 4 and stats["total_wall_length_m"] == 32.0


def test_status_reports_a_rejected_token(h):
    """A server with the wrong token must say authentication failed, not succeed."""
    client = main.RevitClient(root=h.client.root, token_loader=lambda: "not-the-token")
    mcp = FastMCP("wrong-token")
    tools.register_tools(mcp, client.get, client.post, client.image)
    other = Harness(mcp, h.loop, h.tmp)
    try:
        other.fails("get_revit_status", "Authentication: FAILED", "token")
        other.fails("list_levels", "refused", "X-Revit-MCP-Token")
    finally:
        h.loop.run_until_complete(client._http.aclose())


def test_context_resources_read_the_model(h):
    build(h)
    for uri, expected in (("revit://levels", "Level 2"), ("revit://model/info", "element_counts"),
                          ("revit://families", "Single-Flush"), ("revit://views", "{3D}")):
        result = h.session(lambda client, uri=uri: client.read_resource(uri))
        assert expected in result.contents[0].text, uri


# --- building ----------------------------------------------------------------------

def test_create_level(h):
    build(h)
    created = h.data("create_level", levels=[{"name": "Roof", "elevation": 7000}])
    assert created["levels"][0]["name"] == "Roof"
    h.fails("create_level", "already exists", "Level 1", levels=[{"name": "Level 1", "elevation": 100}])


def test_create_grid(h):
    build(h)
    grids = h.data("create_grid", grids=[{"name": "1", "start_point": p(-2000, 0), "end_point": p(12000, 0)}])
    assert grids["grids"][0]["name"] == "1"
    assert element(grids["grids"][0]["id"])["end"]["x"] == 12000


def test_create_line_based_element(h):
    build(h)
    made = h.data("create_line_based_element", elements=[
        {"element_type": "wall", "level_name": "Level 2", "start_point": p(0, 0), "end_point": p(10000, 0),
         "mid_point": p(5000, -2000), "height": 3000},
        {"element_type": "beam", "level_name": "Level 2", "start_point": p(0, 3000),
         "end_point": p(10000, 3000)}])
    arc, beam = (element(e["id"]) for e in made["elements"])
    assert arc["path"] and min(q["y"] for q in arc["path"]) == pytest.approx(-2000, abs=50)
    assert beam["kind"] == "beam" and beam["base"] == 3500
    h.fails("create_line_based_element", "Level not found", "Level 9", elements=[
        {"element_type": "wall", "level_name": "Level 9", "start_point": p(0, 0), "end_point": p(1000, 0)}])


def test_create_surface_based_element(h):
    build(h)
    square = [p(0, 0), p(10000, 0), p(10000, 6000), p(0, 6000)]
    made = h.data("create_surface_based_element", elements=[{
        "element_type": "roof", "level_name": "Level 2", "slope": 30,
        "boundary": [{"p0": square[i], "p1": square[(i + 1) % 4]} for i in range(4)]}])
    roof = element(made["elements"][0]["id"])
    assert roof["kind"] == "roof" and roof["slope"] == 30 and roof["elevation"] == 3500
    h.fails("create_surface_based_element", "Level not found", elements=[{
        "element_type": "floor", "level_name": "Basement",
        "boundary": [{"p0": square[i], "p1": square[(i + 1) % 4]} for i in range(4)]}])


def test_create_room_and_rooms(h):
    build(h)
    one = h.data("create_room", level_name="Level 1", location={"x": 2000, "y": 2000}, name="Store")
    assert element(one["room_id"])["name"] == "Store"
    batch = h.data("create_rooms", rooms=[
        {"level_name": "Level 1", "location": {"x": 8000, "y": 4000}, "name": "Meeting", "number": "102"},
        {"level_name": "Level 7", "location": {"x": 1000, "y": 1000}, "name": "Nowhere"}])
    assert len(batch["done"]) == 1 and "Level 7" in batch["errors"][0]
    h.fails("create_room", "Level not found", level_name="Mezzanine", location={"x": 1, "y": 1})


def test_create_room_separation(h):
    build(h)
    made = h.data("create_room_separation", level_name="Level 1",
                  lines=[{"start_point": p(5000, 0), "end_point": p(5000, 6000)}])
    assert made["line_count"] == 1 and element(made["line_ids"][0])["view"] == "Level 1"
    h.data("set_active_view", view_name="Level 1")
    h.call("create_room_separation", lines=[{"start_point": p(0, 3000), "end_point": p(5000, 3000)}])
    h.fails("create_room_separation", "Level 'Level 3' not found", "available_levels", "Level 2",
            level_name="Level 3", lines=[{"start_point": p(0, 0), "end_point": p(1000, 0)}])
    h.data("set_active_view", view_name="{3D}")
    h.fails("create_room_separation", "not a plan view",
            lines=[{"start_point": p(0, 0), "end_point": p(1000, 0)}])


# --- families -------------------------------------------------------------------------

def test_place_family_and_place_families(h):
    ids = build(h)
    assert element(ids["door"])["host"] == ids["south"]
    desk = h.data("place_family", family_name="Desk", type_name="1525 x 762mm", x=7000, y=2000,
                  rotation=90, level_name="Level 1")
    assert element(desk["element_id"])["rotation"] == 90
    h.fails("place_family", "Level not found", family_name="Desk", level_name="Level 12")
    h.fails("place_families", "none of the 1 placements succeeded", "No wall within 1 m",
            instances=[{"family_name": "Single-Flush", "x": 5000, "y": 3000, "level_name": "Level 1"}])


def test_list_families_and_categories(h):
    build(h)
    families = h.data("list_families", contains="Flush", limit=20)
    assert any(f["family_name"] == "Single-Flush" for f in families["families"])
    categories = h.data("list_family_categories")
    assert categories["categories"]["Doors"] >= 3 and categories["total_categories"] >= 4


def test_load_family(h):
    build(h)
    path, real = h.path("Bench.rfa")
    os.makedirs(os.path.dirname(real), exist_ok=True)
    with open(real, "wb") as handle:
        handle.write(b"simulated rfa")
    assert "Loaded family 'Bench'" in h.call("load_family", file_path=path)
    assert "already loaded" in h.call("load_family", file_path=path)
    assert h.data("list_family_categories")["categories"]["Generic Models"] >= 1
    missing, _ = h.path("Missing.rfa")
    h.fails("load_family", "Family file not found", file_path=missing)
    h.fails("load_family", "must end in .rfa", file_path=path[:-4] + ".rvt")
    h.fails("load_family", "Network (UNC) paths are not allowed", file_path="\\\\server\\share\\x.rfa")


# --- views ------------------------------------------------------------------------------

def test_views_list_get_and_switch(h):
    build(h)
    views = h.data("list_revit_views")
    assert views["views_by_type"]["floor_plans"] == ["Level 1", "Level 2"]
    assert views["views_by_type"]["3d_views"] == ["{3D}"]
    image = h.call("get_revit_view", view_name="Level 1")
    assert isinstance(image, ImageContent) and image.mimeType == "image/png"
    assert base64.b64decode(image.data).startswith(b"\x89PNG\r\n\x1a\n")
    h.fails("get_revit_view", "View 'Level 9' not found", view_name="Level 9")

    switched = h.data("set_active_view", view_name="Level 1")
    assert switched["view_type"] == "FloorPlan"
    info = h.data("get_current_view_info")
    assert info["view_info"]["view_name"] == "Level 1"
    h.fails("set_active_view", "View 'Roof Plan' not found", "available_views", view_name="Roof Plan")


def test_get_revit_view_lists_the_available_views_on_a_typo(h):
    build(h)
    h.fails("get_revit_view", "Level 1", view_name="Level 9")


def test_current_view_elements(h):
    build(h)
    h.call("set_active_view", view_name="Level 1")
    walls = h.data("get_current_view_elements", category="Walls")
    assert walls["total"] == 4 and walls["elements"][0]["location"]["type"] == "curve"
    page = h.data("get_current_view_elements", limit=2, offset=0)
    assert page["returned"] == 2 and page["truncated"] is True and "offset=2" in page["note"]
    h.fails("get_current_view_elements", "offset must not be negative", offset=-1)


def test_create_view(h):
    build(h)
    plan = h.data("create_view", view_type="floor_plan", name="Level 2 - Furniture", level_name="Level 2")
    assert plan["view_type"] == "FloorPlan"
    section = h.data("create_view", view_type="section", name="Section A", section_box={
        "origin": p(5000, 3000, 1500), "direction": {"y": 1}, "width": 12000, "height": 5000, "depth": 8000})
    assert section["view_type"] == "Section"
    assert h.data("create_view", view_type="3d", name="Axo")["view_type"] == "ThreeD"
    assert h.data("create_view", view_type="elevation", name="South")["view_type"] == "Elevation"
    assert "Section A" in h.data("list_revit_views")["views_by_type"]["sections"]
    h.fails("create_view", "Level 'Level 5' not found", "available_levels", view_type="ceiling_plan",
            name="RCP 5", level_name="Level 5")
    h.fails("create_view", "section_box is required", view_type="section", name="Section B")
    h.fails("create_view", "Unsupported view_type 'perspective'", view_type="perspective", name="P")


# --- annotation and detailing ----------------------------------------------------------

def test_create_detail_line(h):
    build(h)
    made = h.data("create_detail_line", start_point=p(0, -1000), end_point=p(10000, -1000),
                  view_name="Level 1", line_style="Medium Lines")
    line = element(made["line_id"])
    assert line["view"] == "Level 1" and line["type_name"] == "Medium Lines"
    h.fails("create_detail_line", "View 'Detail 9' not found", start_point=p(0, 0), end_point=p(1, 1),
            view_name="Detail 9")


def test_create_dimensions(h):
    ids = build(h)
    h.call("set_active_view", view_name="Level 1")
    made = h.data("create_dimensions", element_ids=[ids["west"], ids["east"]], dimension_type="linear")
    assert made["created"][0]["value"] == "10000"
    h.fails("create_dimensions", "Element 999999 not found", element_ids=[ids["west"], 999999])
    h.call("set_active_view", view_name="{3D}")
    h.fails("create_dimensions", "does not support dimensions", element_ids=[ids["west"], ids["east"]])


def test_tag_walls(h):
    build(h)
    h.call("set_active_view", view_name="Level 1")
    first = h.data("tag_walls", use_leader=False)
    assert first["tags_placed"] == 4
    again = h.data("tag_walls")
    assert again["tags_placed"] == 0 and again["walls_already_tagged"] == 4
    h.call("set_active_view", view_name="Level 2")
    h.fails("tag_walls", "no walls to tag")


def test_tag_elements(h):
    ids = build(h)
    made = h.data("tag_elements", element_ids=[ids["door"], ids["room"], ids["desk"]], view_name="Level 1",
                  offset={"x": 300, "y": 300}, orientation="horizontal")
    assert made["tagged_count"] == 2
    assert "No tag type found for category 'Furniture'" in made["skipped"][0]["reason"]
    h.fails("tag_elements", "View 'Level 4' not found", element_ids=[ids["door"]], view_name="Level 4")


def test_tag_elements_with_only_unknown_ids_is_an_error(h):
    build(h)
    h.fails("tag_elements", "not found", element_ids=[987654], view_name="Level 1")


# --- analysis ---------------------------------------------------------------------------

def test_ai_element_filter(h):
    build(h)
    walls = h.data("ai_element_filter", category="OST_Walls", type_name="200mm")
    assert walls["total_matched"] == 4 and walls["elements"][0]["height_mm"] == 3500
    near_door = h.data("ai_element_filter", bounding_box_min=p(1500, -500, 0),
                       bounding_box_max=p(2500, 500, 2500), category="OST_Doors")
    assert near_door["count"] == 1
    h.call("set_active_view", view_name="Level 2")
    assert h.data("ai_element_filter", visible_in_view=True, category="OST_Walls")["total_matched"] == 0
    h.fails("ai_element_filter", "Invalid category: Walls", "OST_Walls", category="Walls")


def test_export_room_data(h):
    build(h)
    rooms = h.data("export_room_data")
    office = rooms["rooms"][0]
    assert (office["name"], office["number"], office["area_sqm"]) == ("Office", "101", 60.0)


def test_get_material_quantities(h):
    build(h)
    materials = h.data("get_material_quantities", categories=["OST_Walls", "OST_Floors"])
    names = {m["name"]: m for m in materials["materials"]}
    assert names["Concrete Masonry Units"]["element_count"] == 4
    assert names["Concrete, Cast-in-Place gray"]["area_sqm"] == 60.0
    assert h.data("get_material_quantities")["total_materials"] == 2


def test_material_quantities_rejects_unknown_categories(h):
    build(h)
    h.fails("get_material_quantities", "Unknown category", categories=["Walls"])


def test_check_clashes(h):
    build(h)
    h.call("create_duct", start_point=p(5000, -1000, 2500), end_point=p(5000, 7000, 2500),
           level_name="Level 1", width=300, height=200)
    found = h.data("check_clashes", set_a_categories=["ducts"], set_b_categories=["walls"])
    assert found["clash_count"] == 2
    assert {c["element_b"]["category"] for c in found["clashes"]} == {"Walls"}
    # Default scope: joined wall corners and hosted doors are not clashes; the duct is.
    assert h.data("check_clashes")["clash_count"] == 2
    assert h.data("check_clashes", max_clashes=1)["truncated"] is True
    h.fails("check_clashes", "No valid categories", "unknown_categories", "OST_Ductz",
            set_a_categories=["OST_Ductz"])


# --- colours and parameters --------------------------------------------------------------

def test_color_splash_clear_and_list_parameters(h):
    ids = build(h)
    h.call("set_active_view", view_name="Level 1")
    h.call("modify_element", element_id=ids["south"], parameters={"Mark": "EW-01"})
    h.call("modify_element", element_id=ids["north"], parameters={"Mark": "EW-02"})
    params = h.data("list_category_parameters", category_name="Walls")
    assert {"Mark", "Unconnected Height", "Length"} <= {q["name"] for q in params["parameters"]}
    splash = h.data("color_splash", category_name="Walls", parameter_name="Mark",
                    custom_colors=["#FF0000", "#00FF00"])
    assert splash["statistics"]["unique_parameter_values"] == 3  # EW-01, EW-02, None
    assert splash["color_assignments"]["EW-01"]["color"] == "#ff0000"
    assert len(revit_sim.SIM["overrides"]["Level 1"]) == 4
    gradient = h.data("color_splash", category_name="Walls", parameter_name="Length", use_gradient=True)
    assert gradient["statistics"]["sorted_values"] == ["6000", "10000"]
    cleared = h.data("clear_colors", category_name="Walls")
    assert cleared["elements_processed"] == 4 and not revit_sim.SIM["overrides"]["Level 1"]
    h.fails("color_splash", "Category 'Wallz' not found", category_name="Wallz", parameter_name="Mark")
    h.fails("clear_colors", "Category 'Pipez' not found", category_name="Pipez")
    h.fails("list_category_parameters", "No elements found in category 'Pipes'", category_name="Pipes")


def test_color_splash_rejects_an_unknown_parameter(h):
    build(h)
    h.call("set_active_view", view_name="Level 1")
    h.fails("color_splash", "Mrak", category_name="Walls", parameter_name="Mrak")


def test_modify_element(h):
    ids = build(h)
    changed = h.data("modify_element", element_id=ids["south"],
                     parameters={"Comments": "Fire wall", "Unconnected Height": 3200})
    assert [c["parameter"] for c in changed["changes"]] == ["Comments", "Unconnected Height"]
    assert element(ids["south"])["height"] == 3200
    partial = h.data("modify_element", element_id=ids["south"], parameters={"Mark": "W1", "Length": 5})
    assert partial["failed"][0] == {"parameter": "Length", "reason": "read-only"}
    h.fails("modify_element", "Element 4242 not found", element_id=4242, parameters={"Mark": "x"})


def test_modify_element_where_nothing_changes_is_an_error(h):
    ids = build(h)
    h.fails("modify_element", "Colour", element_id=ids["south"], parameters={"Colour": "red"})


def test_modify_element_reports_old_values_in_tool_units(h):
    ids = build(h)
    changed = h.data("modify_element", element_id=ids["south"], parameters={"Unconnected Height": 3200})
    assert changed["changes"][0]["old_value"] in ("3500", "3500.0")


def test_get_selected_elements(h):
    ids = build(h)
    revit_sim.SIM["selection"] = []
    assert "No elements currently selected" in h.call("get_selected_elements")
    h.call("set_parameter", element_id=ids["door"], parameter_name="Mark", value="D1")
    revit_sim.SIM["selection"] = [ids["door"], ids["south"]]
    selected = h.data("get_selected_elements")
    assert selected["count"] == 2
    assert selected["elements"][0]["parameters"]["Mark"] == "D1"
    assert selected["elements"][1]["category"] == "Walls"


def test_get_element_properties(h):
    ids = build(h)
    props = h.data("get_element_properties", element_id=ids["south"])
    by_name = {q["name"]: q for q in props["parameters"]}
    assert props["category"] == "Walls" and props["type"] == "Generic - 200mm"
    assert by_name["Length"]["value"] == "10000" and by_name["Length"]["read_only"] is True
    assert by_name["Type Comments"]["is_instance"] is False
    h.fails("get_element_properties", "Element not found", element_id=123)


def test_get_element_properties_can_leave_out_type_parameters(h):
    ids = build(h)
    props = h.data("get_element_properties", element_id=ids["south"], include_type_params=False)
    assert all(q["is_instance"] for q in props["parameters"])


def test_set_parameter(h):
    ids = build(h)
    done = h.data("set_parameter", element_id=ids["room"], parameter_name="Department", value="Admin")
    assert done["new_value"] == "Admin"
    assert h.data("export_room_data")["rooms"][0]["department"] == "Admin"
    h.call("set_parameter", element_id=ids["south"], parameter_name="Unconnected Height", value="3000 mm")
    assert element(ids["south"])["height"] == 3000
    h.call("set_parameter", element_id=ids["south"], parameter_name="Type Comments", value="External")
    h.fails("set_parameter", "Element 31337 not found", element_id=31337, parameter_name="Mark", value="x")
    h.fails("set_parameter", "Parameter 'Colour' not found", "available_parameters", "Comments",
            element_id=ids["south"], parameter_name="Colour", value="red")
    h.fails("set_parameter", "read-only", element_id=ids["south"], parameter_name="Length", value="5")
    h.fails("set_parameter", "Could not parse 'tall'", element_id=ids["south"],
            parameter_name="Unconnected Height", value="tall")


# --- editing and transforms -----------------------------------------------------------------

def test_delete_elements(h):
    ids = build(h)
    deleted = h.data("delete_elements", element_ids=[ids["south"]])
    assert set(deleted["cascaded_ids"]) == {ids["door"], ids["window"]}  # hosted inserts go too
    h.fails("delete_elements", "Element 5 not found", element_ids=[5])


def test_transform_elements(h):
    ids = build(h)
    h.call("transform_elements", element_ids=[ids["desk"]], operation="move", vector={"x": 1000})
    assert element(ids["desk"])["location"]["x"] == 6000
    copied = h.data("transform_elements", element_ids=[ids["desk"]], operation="copy", vector={"y": 1500})
    assert element(copied["new_element_ids"][0])["location"]["y"] == 4500
    h.call("transform_elements", element_ids=[ids["desk"]], operation="rotate",
           axis_point=p(6000, 3000), angle=90)
    assert element(ids["desk"])["rotation"] == 90
    h.call("transform_elements", element_ids=[ids["east"]], operation="mirror",
           mirror_plane={"origin": p(5000, 0), "normal": {"x": 1}})
    assert element(ids["east"])["start"]["x"] == pytest.approx(0)
    h.call("transform_elements", element_ids=[ids["south"]], operation="move", vector={"y": -500})
    assert element(ids["door"])["location"]["y"] == -500  # the hosted door moves with its wall
    h.fails("transform_elements", "Element 77 not found", element_ids=[77], operation="move",
            vector={"x": 1})
    h.fails("transform_elements", "vector is required", element_ids=[ids["desk"]], operation="move")
    h.fails("transform_elements", "Invalid operation 'scale'", element_ids=[ids["desk"]], operation="scale")


# --- structure and MEP ------------------------------------------------------------------------

def test_create_structural_framing(h):
    build(h)
    made = h.data("create_structural_framing", elements=[
        {"start_point": p(0, 3000), "end_point": p(10000, 3000), "type_name": "W12X26", "level_name": "Level 2",
         "name": "B1"}])
    beam = element(made["created"][0]["id"])
    assert beam["base"] == 3500 and made["created"][0]["level"] == "Level 2"
    h.fails("create_structural_framing", "Level 'Level 8' not found", "Available levels",
            elements=[{"start_point": p(0, 0), "end_point": p(1000, 0), "level_name": "Level 8"}])
    h.fails("create_structural_framing", "Framing type 'HEB 300' not found", "W12X26",
            elements=[{"start_point": p(0, 0), "end_point": p(1000, 0), "type_name": "HEB 300"}])


def test_zero_length_beam_is_an_error(h):
    build(h)
    h.fails("create_structural_framing", "start and end points are the same", elements=[{"start_point": p(0, 0), "end_point": p(0, 0)}])


def test_create_duct_pipe_and_system(h):
    build(h)
    duct = h.data("create_duct", start_point=p(1000, 1000, 3000), end_point=p(9000, 1000, 3000),
                  system_type="Supply Air", level_name="Level 1", width=400, height=250)
    assert (duct["system_type"], duct["level"]) == ("Supply Air", "Level 1")
    stored = element(duct["duct_id"])
    assert (stored["width"], stored["height"], stored["start"]["x"]) == (400, 250, 1000)
    round_duct = h.data("create_duct", start_point=p(9000, 1000, 3000), end_point=p(9000, 5000, 3000),
                        duct_type="Round - Taps", diameter=300)
    assert element(round_duct["duct_id"])["diameter"] == 300
    pipe = h.data("create_pipe", start_point=p(500, 500, 2800), end_point=p(500, 5500, 2800),
                  system_type="Domestic Hot Water", diameter=25, pipe_type="Copper")
    # No level_name: the route takes the level the point stands on (2800 -> Level 1,
    # not Level 2 above it at 3500), as revit_mcp/mep.py _find_level does.
    assert element(pipe["pipe_id"])["diameter"] == 25 and pipe["level"] == "Level 1"
    system = h.data("create_mep_system", system_type="mechanical", system_name="SA-01",
                    element_ids=[duct["duct_id"], round_duct["duct_id"]])
    assert system["renamed_existing"] is False
    renamed = h.data("create_mep_system", system_type="mechanical", system_name="SA-01b",
                     element_ids=[duct["duct_id"]])
    assert renamed["renamed_existing"] is True and renamed["system_id"] == system["system_id"]

    h.fails("create_duct", "Level 'Level 0' not found", "available_levels",
            start_point=p(0, 0), end_point=p(1000, 0), level_name="Level 0")
    h.fails("create_duct", "System type 'Supply' not found", "Supply Air",
            start_point=p(0, 0), end_point=p(1000, 0), system_type="Supply")
    h.fails("create_duct", "diameter does not apply", start_point=p(0, 0), end_point=p(1000, 0), diameter=200)
    h.fails("create_pipe", "Pipe type 'Steel' not found", "available_pipe_types",
            start_point=p(0, 0), end_point=p(1000, 0), pipe_type="Steel")
    h.fails("create_mep_system", "Element 1 not found", system_type="piping", system_name="DHW",
            element_ids=[1])
    h.fails("create_mep_system", "element_ids is required", system_type="piping", system_name="DHW")


def test_mep_system_of_walls_says_they_have_no_connectors(h):
    ids = build(h)
    h.fails("create_mep_system", "has a free MEP connector", system_type="mechanical", system_name="X",
            element_ids=[ids["south"]])


# --- documentation ------------------------------------------------------------------------------

def test_create_sheet(h):
    build(h)
    sheet = h.data("create_sheet", sheet_number="A-101", sheet_name="Ground Floor Plan",
                   title_block_name="A3 metric")
    assert sheet["created"]["title_block"] == "A3 metric"
    auto = h.data("create_sheet", sheet_name="Sections")
    assert auto["created"]["sheet_number"] == "A101"
    h.fails("create_sheet", "Sheet number 'A-101' already exists", sheet_number="A-101")


def test_create_sheet_rejects_an_unknown_title_block(h):
    build(h)
    h.fails("create_sheet", "A0 custom", sheet_number="A-900", title_block_name="A0 custom")


def test_create_schedule(h):
    build(h)
    made = h.data("create_schedule", category="OST_Walls", fields=["Mark", "Length", "Fire Rating"],
                  schedule_name="Wall Schedule")
    assert made["created"]["fields"] == ["Mark", "Length"] and made["created"]["row_count"] == 4
    assert made["fields_not_found"] == ["Fire Rating"] and "Area" in made["available_fields"]
    assert "Wall Schedule" in h.data("list_revit_views")["views_by_type"]["schedules"]
    h.fails("create_schedule", "Invalid category 'Walls'", "OST_Walls", category="Walls")


def test_export_document(h):
    build(h)
    pdf = h.data("export_document", view_name="Level 1", format="pdf")
    png = h.data("export_document", view_name="Level 1", format="png", resolution=200)
    for result, magic in ((pdf, b"%PDF"), (png, b"\x89PNG")):
        path = revit_sim.local_path(result["exported"]["file_path"])
        assert path.startswith(str(h.tmp))
        with open(path, "rb") as handle:
            assert handle.read().startswith(magic)
    assert "rounded to the nearest supported value, 150 DPI" in png["note"]
    h.fails("export_document", "Format 'tiff' not supported", format="tiff")
    h.fails("export_document", "View 'Level 3' not found", view_name="Level 3")


# --- files: save, IFC, links -------------------------------------------------------------------

def test_save_document(h):
    build(h)
    path, real = h.path("Office.rvt")
    assert "Document saved" in h.call("save_document", file_path=path)
    assert os.path.exists(real)
    h.fails("save_document", "already exists", "overwrite=true", file_path=path)
    assert "Document saved" in h.call("save_document", file_path=path, overwrite=True)
    assert "Document saved" in h.call("save_document")  # in place, now that it has a path
    h.fails("save_document", "Network (UNC) paths are not allowed", file_path="\\\\nas\\models\\x.rvt")
    h.fails("save_document", "must be an absolute local path", file_path="relative\\x.rvt")


def test_export_ifc(h):
    build(h)
    path, real = h.path("Office.ifc")
    assert "Exported IFC" in h.call("export_ifc", file_path=path, ifc_version="IFC4")
    with open(real, encoding="utf-8") as handle:
        assert handle.read().startswith("ISO-10303-21")
    h.fails("export_ifc", "must end in .ifc", file_path=path[:-4] + ".txt")


def test_link_file(h):
    build(h)
    dwg, real_dwg = h.path("Site.dwg")
    rvt, real_rvt = h.path("Structure.rvt")
    for real in (real_dwg, real_rvt):
        os.makedirs(os.path.dirname(real), exist_ok=True)
        with open(real, "wb") as handle:
            handle.write(b"simulated")
    linked = h.data("link_file", file_path=dwg, mode="link", position=p(1000, 0))
    assert linked["mode"] == "link" and linked["moved_to_position"] is True
    imported = h.data("link_file", file_path=rvt, mode="link")
    assert imported["file_type"] == "RVT" and element(imported["element_id"])["kind"] == "link"
    missing, _ = h.path("Nope.dwg")
    h.fails("link_file", "File not found", file_path=missing)
    h.fails("link_file", "Network (UNC) paths are not allowed", file_path="\\\\host\\share\\a.dwg")


# --- code execution ---------------------------------------------------------------------------------

def test_execute_revit_code_is_disabled_by_default(h, monkeypatch):
    monkeypatch.delenv("REVIT_MCP_ALLOW_CODE", raising=False)
    h.fails("execute_revit_code", "disabled", "REVIT_MCP_ALLOW_CODE", code="print(doc.Title)")


def test_execute_revit_code_reaches_the_route_when_enabled(h, monkeypatch):
    monkeypatch.setenv("REVIT_MCP_ALLOW_CODE", "1")
    text = h.call("execute_revit_code", code="print(doc.Title)", description="read the title")
    assert text == "(simulator: code not run)"  # the simulator never runs code


# --- coverage -----------------------------------------------------------------------------------------

def test_every_tool_was_called(h):
    """Runs last: a tool added without a test here fails the suite."""
    names = {tool.name for tool in h.loop.run_until_complete(h.mcp.list_tools())}
    assert len(names) >= 49
    assert sorted(names - CALLED) == []
