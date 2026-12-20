# -*- coding: utf-8 -*-
"""Interop tools — IFC export and external file linking"""

from .schemas import Point, dump_one
from .utils import Context, DESTRUCTIVE, LONG_TIMEOUT, format_response


def register_interop_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register interop tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=DESTRUCTIVE)
    async def export_ifc(
        file_path: str,
        ifc_version: str = "IFC2x3",
        export_base_quantities: bool = True,
        view_name: str | None = None,
        ctx: Context = None,
    ) -> str:
        """Export the model to IFC.

        Args:
            file_path: Full local path ending in .ifc.
            ifc_version: "IFC2x3" or "IFC4".
            export_base_quantities: Include base quantities.
            view_name: Export only what this view shows.
        """
        data = {
            "file_path": file_path,
            "ifc_version": ifc_version,
            "export_base_quantities": export_base_quantities,
        }
        if view_name is not None:
            data["view_name"] = view_name
        response = await revit_post("/export_ifc/", data, ctx, timeout=LONG_TIMEOUT)
        return format_response(response)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def link_file(
        file_path: str,
        mode: str = "link",
        position: Point | None = None,
        ctx: Context = None,
    ) -> str:
        """Link (live) or import (embedded) a DWG, DXF, DGN, SAT, SKP, 3DM or RVT file.

        Args:
            file_path: Full local path.
            mode: "link" or "import".
            position: Where to move it, mm.
        """
        data = {"file_path": file_path, "mode": mode}
        if position is not None:
            data["position"] = dump_one(position)
        response = await revit_post("/link_file/", data, ctx, timeout=LONG_TIMEOUT)
        return format_response(response)
