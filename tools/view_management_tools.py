# -*- coding: utf-8 -*-
"""View management tools — create views and set active view"""

from .schemas import SectionBox, dump_one
from .utils import ADDITIVE, Context, MODIFYING, format_response


def register_view_management_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register view management tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=ADDITIVE)
    async def create_view(
        view_type: str,
        name: str,
        level_name: str | None = None,
        section_box: SectionBox | None = None,
        ctx: Context = None,
    ) -> str:
        """Create a floor plan, ceiling plan, section, elevation or 3D view.

        Args:
            view_type: "floor_plan", "ceiling_plan", "section", "elevation" or "3d".
            name: View name.
            level_name: Required for plans and elevations.
            section_box: Required for sections (mm).
        """
        data = {"view_type": view_type, "name": name}
        if level_name is not None:
            data["level_name"] = level_name
        if section_box is not None:
            data["section_box"] = dump_one(section_box)
        response = await revit_post("/create_view/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=MODIFYING)
    async def set_active_view(
        view_name: str,
        ctx: Context = None,
    ) -> str:
        """Switch the active view in Revit to the specified view.

        Changes which view is displayed in the Revit UI. Use list_revit_views
        first to find available view names.

        Args:
            view_name: Name of the view to activate
        """
        data = {"view_name": view_name}
        response = await revit_post("/set_active_view/", data, ctx)
        return format_response(response)
