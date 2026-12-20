# -*- coding: utf-8 -*-
"""Escape hatch: run IronPython inside Revit.

Off by default: arbitrary code can do anything the Revit user can, so the user
has to opt in by starting the server with REVIT_MCP_ALLOW_CODE=1.
"""

import os

from mcp.types import ToolAnnotations

from .utils import Context, ToolError, format_response

ALLOW_CODE_ENV = "REVIT_MCP_ALLOW_CODE"
DISABLED_MESSAGE = (
    "Error: execute_revit_code is disabled. Running arbitrary code in Revit is "
    "off by default; prefer a dedicated tool. To enable it, the user must restart "
    "the MCP server with the environment variable {}=1.".format(ALLOW_CODE_ENV)
)


def code_execution_enabled() -> bool:
    return os.environ.get(ALLOW_CODE_ENV, "").strip().lower() in ("1", "true", "yes")


def register_code_execution_tools(mcp, revit_get, revit_post, revit_image):
    """Register execute_revit_code."""
    del revit_get, revit_image  # not needed by this tool

    @mcp.tool(annotations=ToolAnnotations(
        title="Run IronPython in Revit",
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    ))
    async def execute_revit_code(
        code: str, description: str = "Code execution", ctx: Context = None
    ) -> str:
        """Run IronPython 2.7 code in Revit and return what it prints. Last resort:
        use a dedicated tool when one exists. Disabled unless the server was started
        with REVIT_MCP_ALLOW_CODE=1.

        The code runs in one transaction (committed on success, rolled back on
        error), so don't open your own. Names: doc, DB, revit, System, clr, print.
        No f-strings. Revit lengths are feet (mm / 304.8). Build ids as
        DB.ElementId(System.Int64(n)). Check doc.GetElement(...) for None.

        Args:
            code: IronPython source.
            description: Short label, shown in Revit's Undo menu.
        """
        if not code_execution_enabled():
            raise ToolError(DISABLED_MESSAGE)
        if ctx:
            await ctx.info("Running Revit code: {}".format(description))
        payload = {"code": code, "description": description}
        return format_response(await revit_post("/execute_code/", payload, ctx))
