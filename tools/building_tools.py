# -*- coding: utf-8 -*-
"""Building creation tools — walls, floors, roofs, ceilings, and levels"""

from .schemas import LevelSpec, LineElement, SurfaceElement, dump
from .utils import ADDITIVE, Context, format_response


def register_building_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register building creation tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=ADDITIVE)
    async def create_line_based_element(
        elements: list[LineElement],
        ctx: Context = None,
    ) -> str:
        """Create walls or beams in one batch (mm). Add mid_point for a curved
        (arc) element; a round tower is two half-circle arcs. Defaults: first level,
        height 3000, offset 0.
        """
        data = {"elements": dump(elements)}
        response = await revit_post("/create_line/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=ADDITIVE)
    async def create_surface_based_element(
        elements: list[SurfaceElement],
        ctx: Context = None,
    ) -> str:
        """Create floors, roofs or ceilings in one batch (mm). Each boundary is a
        closed loop; a segment with "mid" is an arc (a circle is two arcs). Roofs:
        slope in degrees gives a hip roof, defines_slope=false marks a gable end,
        steep slopes on small footprints make spires and cones.
        """
        data = {"elements": dump(elements)}
        response = await revit_post("/create_surface/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=ADDITIVE)
    async def create_level(
        levels: list[LevelSpec],
        ctx: Context = None,
    ) -> str:
        """Create levels in one batch; elevation in mm from the project origin.
        Create levels before anything that is placed on them.
        """
        data = {"levels": dump(levels)}
        response = await revit_post("/create_level/", data, ctx)
        return format_response(response)
