# -*- coding: utf-8 -*-
"""View inspection and image export tools."""

from typing import Union
from urllib.parse import quote

from mcp.server.fastmcp import Image

from .utils import Context, READ_ONLY, ToolError, format_response


def register_view_tools(mcp, revit_get, revit_post, revit_image):
    """Register view listing, inspection, and image export tools."""
    del revit_post  # not needed by these tools

    @mcp.tool(annotations=READ_ONLY)
    async def get_revit_view(view_name: str, ctx: Context = None) -> Union[Image, str]:
        """Render a Revit view to a PNG image so you can see it.

        Args:
            view_name: Exact view name as returned by list_revit_views,
                e.g. "Level 1" or "{3D}".
        """
        result = await revit_image("/get_view/" + quote(view_name, safe=""), ctx)
        if isinstance(result, str):  # the client returns errors as text
            raise ToolError(result)
        return result

    @mcp.tool(annotations=READ_ONLY)
    async def list_revit_views(ctx: Context = None) -> str:
        """List the views that can be exported as images, grouped by view type."""
        return format_response(await revit_get("/list_views/", ctx))

    @mcp.tool(annotations=READ_ONLY)
    async def get_current_view_info(ctx: Context = None) -> str:
        """Describe the view currently open in Revit.

        Returns its name, type, ID, and whether it is a template. Check this
        before view-specific tools such as tagging or detail lines.
        """
        return format_response(await revit_get("/current_view_info/", ctx))

    @mcp.tool(annotations=READ_ONLY)
    async def get_current_view_elements(
        category: str | None = None,
        limit: int = 200,
        offset: int = 0,
        ctx: Context = None,
    ) -> str:
        """List elements visible in the active view, paged, with ids, categories and
        locations in mm. The reply gives total, truncated and the next offset.

        Args:
            category: Only this category, e.g. "Walls".
            limit: Page size (default 200).
            offset: First element to return.
        """
        params = {"limit": limit, "offset": offset}
        if category:
            params["category"] = category
        return format_response(await revit_get("/current_view_elements/", ctx, params=params))
