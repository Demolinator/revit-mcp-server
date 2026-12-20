# -*- coding: utf-8 -*-
"""Analysis tools — element filtering, rooms, materials, and statistics"""

from .schemas import Point, dump_one
from .utils import Context, LONG_TIMEOUT, READ_ONLY, format_response


def register_analysis_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register analysis tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=READ_ONLY)
    async def ai_element_filter(
        category: str | None = None,
        type_name: str | None = None,
        visible_in_view: bool = False,
        bounding_box_min: Point | None = None,
        bounding_box_max: Point | None = None,
        max_elements: int = 50,
        ctx: Context = None,
    ) -> str:
        """Find elements by category, type name, visibility and a bounding box.

        Args:
            category: e.g. "OST_Walls".
            type_name: Type name or part of it.
            visible_in_view: Only elements visible in the active view.
            bounding_box_min: Box corner in mm.
            bounding_box_max: Opposite corner in mm.
            max_elements: Cap on results (default 50).
        """
        data = {
            "category": category,
            "type_name": type_name,
            "visible_in_view": visible_in_view,
            "bounding_box_min": dump_one(bounding_box_min),
            "bounding_box_max": dump_one(bounding_box_max),
            "max_elements": max_elements,
        }
        response = await revit_post("/ai_filter/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=READ_ONLY)
    async def export_room_data(
        ctx: Context = None,
    ) -> str:
        """Export data for all rooms defined in the Revit model.

        Returns room names, numbers, levels, areas, perimeters, and departments
        in a structured format suitable for analysis and reporting.

        Args:
        """
        response = await revit_get("/room_data/", ctx, timeout=LONG_TIMEOUT)
        return format_response(response)

    @mcp.tool(annotations=READ_ONLY)
    async def get_material_quantities(
        categories: list[str] | None = None,
        ctx: Context = None,
    ) -> str:
        """Material areas and volumes, for take-offs.

        Args:
            categories: e.g. ["OST_Walls"] (default: all).
        """
        data = {"categories": categories}
        response = await revit_post("/material_quantities/", data, ctx, timeout=LONG_TIMEOUT)
        return format_response(response)

    @mcp.tool(annotations=READ_ONLY)
    async def analyze_model_statistics(
        ctx: Context = None,
    ) -> str:
        """Analyze the Revit model and return element counts grouped by category.

        Provides a high-level overview of what's in the model — how many walls,
        doors, windows, floors, etc. Useful for progress tracking and model health checks.

        Args:
        """
        response = await revit_get("/model_statistics/", ctx, timeout=LONG_TIMEOUT)
        return format_response(response)
