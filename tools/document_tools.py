# -*- coding: utf-8 -*-
"""Document tools — saving and persistence"""

from .utils import Context, DESTRUCTIVE, LONG_TIMEOUT, format_response


def register_document_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register document persistence tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=DESTRUCTIVE)
    async def save_document(
        file_path: str | None = None,
        overwrite: bool = False,
        ctx: Context = None,
    ) -> str:
        """Save the active document. With file_path (required the first time a
        template-based model is saved) it does Save As.

        Args:
            file_path: Full local .rvt path.
            overwrite: Replace an existing file. Only after the user confirms.
        """
        data = {"file_path": file_path, "overwrite": overwrite}
        response = await revit_post("/save_document/", data, ctx, timeout=LONG_TIMEOUT)
        return format_response(response)
