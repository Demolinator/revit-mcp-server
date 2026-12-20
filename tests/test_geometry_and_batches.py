# -*- coding: utf-8 -*-
"""Curved geometry, pitched roofs, batch placement, resources and prompts."""

import asyncio
import os
import sys

import pytest
from pydantic import ValidationError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("REVIT_MCP_TOKEN", "test-token")

import main  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402
from tools.schemas import LineElement, SurfaceElement  # noqa: E402
from tools.utils import ToolError  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def p(x, y):
    return {"x": x, "y": y}


# --- arcs and closed loops ------------------------------------------------------

def test_curved_wall_keeps_its_mid_point():
    wall = LineElement(element_type="wall", start_point=p(0, 0), end_point=p(10000, 0),
                       mid_point=p(5000, 3000))
    assert wall.model_dump(exclude_none=True)["mid_point"] == {"x": 5000, "y": 3000, "z": 0}


def test_circle_from_two_arcs_is_a_valid_boundary():
    SurfaceElement(element_type="floor", boundary=[
        {"p0": p(-5000, 0), "p1": p(5000, 0), "mid": p(0, 5000)},
        {"p0": p(5000, 0), "p1": p(-5000, 0), "mid": p(0, -5000)}])


def test_semicircle_is_an_arc_plus_a_line():
    SurfaceElement(element_type="roof", slope=55, boundary=[
        {"p0": p(0, -6500), "p1": p(0, 6500), "mid": p(6500, 0)},
        {"p0": p(0, 6500), "p1": p(0, -6500)}])


def test_two_straight_segments_are_not_a_loop():
    with pytest.raises(ValidationError, match="at least 3 segments"):
        SurfaceElement(element_type="floor", boundary=[
            {"p0": p(0, 0), "p1": p(1000, 0)}, {"p0": p(1000, 0), "p1": p(0, 0)}])


def test_open_boundary_is_rejected_before_reaching_revit():
    with pytest.raises(ValidationError, match="not closed: segment 2 ends at"):
        SurfaceElement(element_type="floor", boundary=[
            {"p0": p(0, 0), "p1": p(1000, 0)}, {"p0": p(1000, 0), "p1": p(1000, 1000)},
            {"p0": p(1000, 1000), "p1": p(0, 900)}])


def test_slope_is_for_roofs_only():
    square = [{"p0": p(0, 0), "p1": p(1000, 0)}, {"p0": p(1000, 0), "p1": p(1000, 1000)},
              {"p0": p(1000, 1000), "p1": p(0, 1000)}, {"p0": p(0, 1000), "p1": p(0, 0)}]
    with pytest.raises(ValidationError, match="roofs only"):
        SurfaceElement(element_type="floor", slope=30, boundary=square)
    roof = SurfaceElement(element_type="roof", slope=30, boundary=square)
    assert roof.model_dump(exclude_none=True)["slope"] == 30


def test_arc_and_slope_reach_the_route_payload():
    sent = {}

    async def fake_post(path, data, ctx=None, timeout=None):
        sent[path] = data
        return {"status": "success", "message": "Created 1 element(s)", "count": 1}

    server = FastMCP("t")
    from tools.building_tools import register_building_tools
    register_building_tools(server, None, fake_post)
    run(server.call_tool("create_surface_based_element", {"elements": [{
        "element_type": "roof", "slope": 45, "boundary": [
            {"p0": p(0, 0), "p1": p(4000, 0), "defines_slope": False},
            {"p0": p(4000, 0), "p1": p(4000, 4000)},
            {"p0": p(4000, 4000), "p1": p(0, 4000), "mid": p(2000, 5000)},
            {"p0": p(0, 4000), "p1": p(0, 0)}]}]}))
    element = sent["/create_surface/"]["elements"][0]
    assert element["slope"] == 45
    assert element["boundary"][0]["defines_slope"] is False
    assert element["boundary"][2]["mid"] == {"x": 2000, "y": 5000, "z": 0}


# --- place_families ---------------------------------------------------------------

def family_server(answer):
    calls = []

    async def fake_post(path, data, ctx=None, timeout=None):
        calls.append(data)
        return answer(len(calls) - 1, data)

    server = FastMCP("t")
    from tools.family_tools import register_family_tools
    register_family_tools(server, None, fake_post)
    return server, calls


def text(result):
    blocks = result[0] if isinstance(result, tuple) else result
    return "".join(getattr(b, "text", "") for b in blocks)


def test_place_families_places_all_and_reports_partial_failures():
    def answer(i, data):
        if i == 1:
            return {"error": "No wall within 1000 mm"}
        return {"status": "success", "message": "Placed", "element_id": 100 + i}

    server, calls = family_server(answer)
    out = text(run(server.call_tool("place_families", {"instances": [
        {"family_name": "Column - Round", "x": 0, "y": 0, "properties": {"Height": 9000}},
        {"family_name": "Fixed", "x": 50, "y": 50},
        {"family_name": "Desk", "x": 1, "y": 2, "z": 300, "rotation": 90}]})))
    assert len(calls) == 3
    assert calls[0]["properties"] == {"Height": 9000}
    assert calls[2]["location"] == {"x": 1.0, "y": 2.0, "z": 300.0} and calls[2]["rotation"] == 90
    assert out.startswith("2 of 3 placements done") and "#1 Fixed: No wall within 1000 mm" in out


def test_place_families_raises_when_nothing_was_placed():
    server, _ = family_server(lambda i, d: {"error": "Family not found"})
    with pytest.raises(ToolError, match="none of the 2 placements"):
        run(server.call_tool("place_families", {"instances": [
            {"family_name": "Nope", "x": 0, "y": 0}, {"family_name": "Nope", "x": 1, "y": 1}]}))


def test_place_families_stops_when_revit_is_unreachable():
    server, calls = family_server(lambda i, d: "Error: Revit is not responding")
    with pytest.raises(ToolError, match="Stopped after 0 of 3 placements"):
        run(server.call_tool("place_families", {"instances": [
            {"family_name": "Desk", "x": i, "y": 0} for i in range(3)]}))
    assert len(calls) == 1


def test_place_families_rejects_an_empty_batch():
    server, _ = family_server(lambda i, d: {})
    with pytest.raises(ToolError):
        run(server.call_tool("place_families", {"instances": []}))


# --- instructions, resources, prompts ----------------------------------------------

def test_server_tells_clients_units_and_workflow():
    text_ = main.mcp._mcp_server.instructions
    assert "millimetres" in text_ and "place_families" in text_ and "mid_point" in text_


def test_resources_and_prompts_are_listed():
    uris = {str(r.uri) for r in run(main.mcp.list_resources())}
    assert {"revit://model/info", "revit://levels", "revit://families", "revit://views"} <= uris
    prompts = {pr.name for pr in run(main.mcp.list_prompts())}
    assert {"design-building", "audit-model"} <= prompts


def test_design_prompt_includes_the_brief():
    result = run(main.mcp.get_prompt("design-building", {"brief": "a round library", "storeys": "3"}))
    body = result.messages[0].content.text
    assert "a round library" in body and "Storeys: 3" in body


def test_create_rooms_batches_and_lists_failures():
    sent = []

    async def fake_post(path, data, ctx=None, timeout=None):
        sent.append((path, data))
        if data["location"]["x"] < 0:
            return {"error": "Location is not inside an enclosed area"}
        return {"status": "success", "message": "Created", "room_id": 7}

    server = FastMCP("t")
    from tools.room_tools import register_room_tools
    register_room_tools(server, None, fake_post)
    out = text(run(server.call_tool("create_rooms", {"rooms": [
        {"level_name": "L1", "location": {"x": 1, "y": 1}, "name": "Hall", "number": "1"},
        {"level_name": "L1", "location": {"x": -1, "y": 1}, "name": "Void"}]})))
    assert sent[0] == ("/create_room/", {"level_name": "L1", "location": {"x": 1.0, "y": 1.0},
                                          "name": "Hall", "number": "1"})
    assert out.startswith("1 of 2 rooms done") and "#1 Void: Location is not inside" in out


def test_results_drop_empty_values_to_save_tokens():
    from tools.utils import format_response
    out = format_response({"status": "success", "message": "ok",
                           "elements": [{"id": 1, "name": "", "host": None, "count": 0, "flag": False}]})
    assert out == 'ok\n{"elements":[{"id":1,"count":0,"flag":false}]}'


def test_optional_arguments_accept_explicit_null():
    """Issue #24: clients that send null for an optional argument must not be rejected."""
    seen = {}

    async def fake_get(path, ctx=None, timeout=None, params=None):
        seen["params"] = params
        return {"status": "success", "message": "ok"}

    server = FastMCP("t")
    from tools.view_tools import register_view_tools
    register_view_tools(server, fake_get, None, None)
    run(server.call_tool("get_current_view_elements", {"category": None}))
    assert "category" not in seen["params"]


def test_tool_schemas_are_compact():
    """Schema titles and null defaults are stripped; the whole list stays small."""
    import json
    tools = run(main.mcp.list_tools())
    blob = json.dumps([t.model_dump(exclude_none=True, mode="json") for t in tools])
    schemas = json.dumps([t.inputSchema for t in tools])
    assert '"title"' not in schemas.replace('"title_block_name"', "")
    assert len(blob) < 40000, len(blob)
