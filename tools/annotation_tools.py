# -*- coding: utf-8 -*-
"""Annotation tools — dimensions and wall tags"""

from typing import Literal

from .utils import ADDITIVE, Context, format_response


def register_annotation_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register annotation tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=ADDITIVE)
    async def create_dimensions(
        element_ids: list[int],
        dimension_type: Literal["linear", "aligned"] = "linear",
        ctx: Context = None,
    ) -> str:
        """Dimension elements in the active view.

        Args:
            element_ids: Elements to dimension (walls, grids, family instances).
            dimension_type: "linear" (view axis) or "aligned" (first to last element).
        """
        data = {"element_ids": element_ids, "dimension_type": dimension_type}
        response = await revit_post("/create_dimensions/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=ADDITIVE)
    async def tag_walls(
        use_leader: bool = False,
        tag_type_name: str | None = None,
        ctx: Context = None,
    ) -> str:
        """Tag every untagged wall in the active view.

        Args:
            use_leader: Draw leader lines.
            tag_type_name: Wall tag type (default: first available).
        """
        data = {"use_leader": use_leader, "tag_type_name": tag_type_name}
        response = await revit_post("/tag_walls/", data, ctx)
        return format_response(response)
