# -*- coding: utf-8 -*-
"""Detail tools — detail lines for view-specific annotation"""

from .schemas import Point, dump_one
from .utils import ADDITIVE, Context, format_response


def register_detail_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register detail tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=ADDITIVE)
    async def create_detail_line(
        start_point: Point,
        end_point: Point,
        view_name: str | None = None,
        line_style: str | None = None,
        ctx: Context = None,
    ) -> str:
        """Draw a 2D detail line (mm) in a plan, section or detail view.

        Args:
            view_name: Default: active view.
            line_style: e.g. "Medium Lines".
        """
        data = {"start_point": dump_one(start_point), "end_point": dump_one(end_point)}
        if view_name is not None:
            data["view_name"] = view_name
        if line_style is not None:
            data["line_style"] = line_style
        response = await revit_post("/create_detail_line/", data, ctx)
        return format_response(response)
