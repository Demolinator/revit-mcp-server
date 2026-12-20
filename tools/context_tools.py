# -*- coding: utf-8 -*-
"""Server instructions, read-only resources, and workflow prompts.

Resources let a client load model context (levels, families, views) without
spending a tool call; prompts give a ready-made, step-by-step workflow.
"""

from .utils import format_response

INSTRUCTIONS = """\
Controls the Autodesk Revit model open on this machine, through pyRevit Routes.

Units: every length, coordinate and offset is in millimetres; areas in m2;
angles in degrees. Plan axes: +X east, +Y north, Z up.

Typical order: get_revit_status -> list_levels / create_level -> create_grid ->
floors (create_surface_based_element) -> walls (create_line_based_element) ->
doors, windows, columns, furniture (place_families) -> roofs -> create_room.

Geometry: walls and beams can be curved (mid_point makes a circular arc);
floor, roof and ceiling boundaries accept arc segments ("mid"); a circle is
two half-circle arcs. Roofs take a slope in degrees (hip roof), with gable
ends marked defines_slope=false; a steep slope on a small footprint makes a
spire or cone.

Names must match exactly: use list_levels, list_families and
list_revit_views first; nothing falls back silently to another name.

Errors come back as tool errors with the reason and, where useful, the
valid names. If a call times out, check the model before retrying, or the
change may be applied twice. Tools marked destructive (delete, save,
export, link, load) change or overwrite files or remove elements: confirm
with the user first.
"""


def register_context_tools(mcp, revit_get):
    """Register resources and prompts (the instructions go to FastMCP directly)."""

    @mcp.resource("revit://model/info", name="model-info", mime_type="text/plain",
                  description="Project information, levels, element counts, rooms and warnings")
    async def model_info() -> str:
        return format_response(await revit_get("/model_info/"))

    @mcp.resource("revit://levels", name="levels", mime_type="text/plain",
                  description="Levels with their elevations in mm")
    async def levels() -> str:
        return format_response(await revit_get("/list_levels/"))

    @mcp.resource("revit://families", name="families", mime_type="text/plain",
                  description="Loaded family types (first 200) by category")
    async def families() -> str:
        return format_response(await revit_get("/list_families/", params={"limit": "200"}))

    @mcp.resource("revit://views", name="views", mime_type="text/plain",
                  description="Views that can be rendered or exported, by type")
    async def views() -> str:
        return format_response(await revit_get("/list_views/"))

    @mcp.prompt(name="design-building",
                description="Step-by-step plan for modelling a building from a short brief")
    def design_building(brief: str, storeys: str = "2") -> str:
        return (
            "Model this building in Revit: {brief}\n"
            "Storeys: {storeys}.\n\n"
            "Work in millimetres. Steps:\n"
            "1. get_revit_status, then list_levels; create any missing levels.\n"
            "2. Lay out a structural grid with create_grid.\n"
            "3. Floors per level with create_surface_based_element (use arc segments for "
            "curved edges).\n"
            "4. Exterior and interior walls with create_line_based_element (mid_point for "
            "curved walls), one batch per level.\n"
            "5. list_families, then doors, windows, columns and furniture in one "
            "place_families call per kind.\n"
            "6. Roofs with a slope (hip) or gable ends; steep slopes for spires.\n"
            "7. create_room inside each enclosed space; then get_revit_model_info to check "
            "the counts, and get_revit_view to look at the result.\n"
            "After each step read the reply: fix any reported error before moving on."
        ).format(brief=brief, storeys=storeys)

    @mcp.prompt(name="audit-model",
                description="Review the open model for warnings, missing rooms and data quality")
    def audit_model() -> str:
        return (
            "Audit the open Revit model:\n"
            "1. get_revit_model_info: list the warnings and element counts.\n"
            "2. analyze_model_statistics: find categories with unusual counts.\n"
            "3. export_room_data: rooms with zero area or no number.\n"
            "4. check_clashes between Walls and Structural Framing, then Ducts and "
            "Structural Framing.\n"
            "Report findings grouped by severity, with element IDs. Do not change the model."
        )
