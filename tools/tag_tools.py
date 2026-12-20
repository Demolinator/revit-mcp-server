# -*- coding: utf-8 -*-
"""Tagging tools — tag elements with annotation symbols"""

from .schemas import Point2D, dump_one
from .utils import ADDITIVE, Context, format_response


def register_tag_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register tag tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=ADDITIVE)
    async def tag_elements(
        element_ids: list[int],
        view_name: str | None = None,
        tag_type_name: str | None = None,
        add_leader: bool = False,
        orientation: str = "horizontal",
        offset: Point2D | None = None,
        ctx: Context = None,
    ) -> str:
        """Tag elements in a view.

        Args:
            element_ids: Elements to tag.
            view_name: View (default: active).
            tag_type_name: Tag type (default: matched to each category).
            add_leader: Draw a leader line.
            orientation: "horizontal" or "vertical".
            offset: Tag offset from the element centre, mm.
        """
        data = {
            "element_ids": element_ids,
            "add_leader": add_leader,
            "orientation": orientation,
        }
        if view_name is not None:
            data["view_name"] = view_name
        if tag_type_name is not None:
            data["tag_type_name"] = tag_type_name
        if offset is not None:
            data["offset"] = dump_one(offset)
        response = await revit_post("/tag_elements/", data, ctx)
        return format_response(response)
