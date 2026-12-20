# -*- coding: utf-8 -*-
"""MEP tools — ducts, pipes, and mechanical/plumbing systems"""

from .schemas import Point, dump_one
from .utils import ADDITIVE, Context, format_response


def register_mep_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register MEP tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=ADDITIVE)
    async def create_duct(
        start_point: Point,
        end_point: Point,
        system_type: str | None = None,
        duct_type: str | None = None,
        level_name: str | None = None,
        diameter: float | None = None,
        width: float | None = None,
        height: float | None = None,
        ctx: Context = None,
    ) -> str:
        """Create a duct between two points (mm; z is the absolute elevation, not
        an offset from the level). Give diameter for round ducts, or width and
        height for rectangular. Needs mechanical families (MEP template).

        Args:
            system_type: e.g. "Supply Air" (default: first available).
            duct_type: e.g. "Round Duct" (default: first available).
            level_name: Default: nearest level.
            diameter: Round size, mm.
            width: Rectangular width, mm.
            height: Rectangular height, mm.
        """
        data = {"start_point": dump_one(start_point), "end_point": dump_one(end_point)}
        if system_type is not None:
            data["system_type"] = system_type
        if duct_type is not None:
            data["duct_type"] = duct_type
        if level_name is not None:
            data["level_name"] = level_name
        if diameter is not None:
            data["diameter"] = diameter
        if width is not None:
            data["width"] = width
        if height is not None:
            data["height"] = height
        response = await revit_post("/create_duct/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=ADDITIVE)
    async def create_pipe(
        start_point: Point,
        end_point: Point,
        system_type: str | None = None,
        pipe_type: str | None = None,
        level_name: str | None = None,
        diameter: float | None = None,
        ctx: Context = None,
    ) -> str:
        """Create a pipe between two points (mm; z is the absolute elevation).
        Needs plumbing families.

        Args:
            system_type: e.g. "Domestic Hot Water" (default: first available).
            pipe_type: e.g. "Copper" (default: first available).
            level_name: Default: nearest level.
            diameter: mm.
        """
        data = {"start_point": dump_one(start_point), "end_point": dump_one(end_point)}
        if system_type is not None:
            data["system_type"] = system_type
        if pipe_type is not None:
            data["pipe_type"] = pipe_type
        if level_name is not None:
            data["level_name"] = level_name
        if diameter is not None:
            data["diameter"] = diameter
        response = await revit_post("/create_pipe/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=ADDITIVE)
    async def create_mep_system(
        system_type: str,
        system_name: str,
        element_ids: list[int] | None = None,
        ctx: Context = None,
    ) -> str:
        """Create a mechanical or piping system, optionally with ducts or pipes in it.

        Args:
            system_type: "mechanical" or "piping".
            system_name: e.g. "Level 1 Supply Air".
            element_ids: Ducts or pipes to add.
        """
        data = {"system_type": system_type, "system_name": system_name}
        if element_ids is not None:
            data["element_ids"] = element_ids
        response = await revit_post("/create_mep_system/", data, ctx)
        return format_response(response)
