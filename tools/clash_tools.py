# -*- coding: utf-8 -*-
"""Clash detection tools — hard interference checking for BIM coordination"""

from .utils import Context, LONG_TIMEOUT, READ_ONLY, format_response


def register_clash_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register clash detection tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=READ_ONLY)
    async def check_clashes(
        set_a_categories: list[str] | None = None,
        set_b_categories: list[str] | None = None,
        max_clashes: int = 200,
        ctx: Context = None,
    ) -> str:
        """Find hard clashes (overlapping solids) between elements.

        No categories: a default architectural + structural + MEP scope is checked
        against itself. Only set_a: set_a against itself. Both: set_a against set_b.
        Categories take ids ("OST_DuctCurves") or aliases ("ducts", "pipes", "beams",
        "walls", "structural framing"). Returns pairs with ids, categories and the
        clash point in mm; large models are capped and report truncated=true.

        Args:
            set_a_categories: e.g. ["beams"].
            set_b_categories: e.g. ["ducts", "pipes"].
            max_clashes: Cap on pairs returned (default 200).
        """
        data = {
            "set_a_categories": set_a_categories,
            "set_b_categories": set_b_categories,
            "max_clashes": max_clashes,
        }
        response = await revit_post("/clash_check/", data, ctx, timeout=LONG_TIMEOUT)
        return format_response(response)
