# -*- coding: utf-8 -*-
"""Documentation tools — sheets, schedules, and document export"""

from .utils import ADDITIVE, Context, DESTRUCTIVE, LONG_TIMEOUT, format_response


def register_documentation_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register documentation tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=ADDITIVE)
    async def create_sheet(
        sheet_number: str | None = None,
        sheet_name: str = "Unnamed Sheet",
        title_block_name: str | None = None,
        ctx: Context = None,
    ) -> str:
        """Create a drawing sheet.

        Args:
            sheet_number: e.g. "A101" (default: auto).
            sheet_name: Sheet title.
            title_block_name: Default: first title block.
        """
        data = {
            "sheet_number": sheet_number,
            "sheet_name": sheet_name,
            "title_block_name": title_block_name,
        }
        response = await revit_post("/create_sheet/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=ADDITIVE)
    async def create_schedule(
        category: str,
        fields: list[str] | None = None,
        schedule_name: str | None = None,
        ctx: Context = None,
    ) -> str:
        """Create a schedule view for a category.

        Args:
            category: e.g. "OST_Walls".
            fields: Column parameters, e.g. ["Family and Type", "Length"] (default set otherwise).
            schedule_name: Default: auto-named.
        """
        data = {
            "category": category,
            "fields": fields,
            "schedule_name": schedule_name,
        }
        response = await revit_post("/create_schedule/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def export_document(
        view_name: str | None = None,
        format: str = "pdf",
        resolution: int = 300,
        ctx: Context = None,
    ) -> str:
        """Export a view or sheet to PDF, PNG, JPG or DWG; returns the file path.

        Args:
            view_name: Default: active view.
            format: "pdf", "png", "jpg" or "dwg".
            resolution: Image DPI (72, 150, 300 or 600).
        """
        data = {
            "view_name": view_name,
            "format": format,
            "resolution": resolution,
        }
        response = await revit_post("/export_document/", data, ctx, timeout=LONG_TIMEOUT)
        return format_response(response)
