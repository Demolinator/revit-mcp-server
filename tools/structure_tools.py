# -*- coding: utf-8 -*-
"""Structure tools — grids and structural framing"""

from .schemas import FramingElement, GridSpec, dump
from .utils import ADDITIVE, Context, format_response


def register_structure_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register structure tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=ADDITIVE)
    async def create_grid(
        grids: list[GridSpec],
        ctx: Context = None,
    ) -> str:
        """Create grid lines in one batch (mm). Names auto-assign (A, B... / 1, 2...)
        when omitted.
        """
        data = {"grids": dump(grids)}
        response = await revit_post("/create_grid/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=ADDITIVE)
    async def create_structural_framing(
        elements: list[FramingElement],
        ctx: Context = None,
    ) -> str:
        """Create structural beams in one batch (mm). Point z is an offset from the
        beam's level (z=0 sits on the level). Defaults: lowest level, first beam type.
        """
        data = {"elements": dump(elements)}
        response = await revit_post("/create_framing/", data, ctx)
        return format_response(response)
