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
        """Run IronPython 2.7 code inside Revit and return what it prints.

        Only use this when no dedicated tool can do the job. It is disabled
        unless the user started the server with REVIT_MCP_ALLOW_CODE=1. The code runs
        inside a single transaction that is committed on success and rolled
        back on error, so do not start your own Transaction.

        Available names: ``doc`` (active Document), ``DB`` (Autodesk.Revit.DB),
        ``revit`` (pyRevit helpers), ``System``, ``clr``, and ``print`` (its
        output is returned to you).

        IronPython 2.7 rules:
        * no f-strings; use "{}".format(...)
        * Revit stores lengths in feet; divide millimeters by 304.8
        * build element IDs as DB.ElementId(System.Int64(n)); a bare int is
          ambiguous in Revit 2027
        * some elements lack ``.Name``; read it defensively, e.g.
          getattr(el, "Name", None) or the ALL_MODEL_TYPE_NAME parameter
        * check doc.GetElement(...) for None before using the result

        Example:
            walls = DB.FilteredElementCollector(doc) \\
                .OfCategory(DB.BuiltInCategory.OST_Walls) \\
                .WhereElementIsNotElementType().ToElements()
            print("walls: {}".format(len(walls)))

        Args:
            code: IronPython source to execute.
            description: Short label; it becomes the transaction name shown
                in Revit's Undo menu.
        """
        if not code_execution_enabled():
            raise ToolError(DISABLED_MESSAGE)
        if ctx:
            await ctx.info("Running Revit code: {}".format(description))
        payload = {"code": code, "description": description}
        return format_response(await revit_post("/execute_code/", payload, ctx))
