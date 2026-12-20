# -*- coding: utf-8 -*-
"""Parameter tools — read element properties and set parameter values"""

from .utils import Context, MODIFYING, READ_ONLY, format_response


def register_parameter_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register parameter tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=READ_ONLY)
    async def get_element_properties(
        element_id: int,
        include_type_params: bool = True,
        ctx: Context = None,
    ) -> str:
        """All parameters of an element (instance, and type unless disabled), with
        values, storage types and read-only flags.

        Args:
            element_id: Element id.
            include_type_params: Include type parameters.
        """
        response = await revit_get(
            "/element_properties/{}".format(element_id), ctx,
            params={"include_type_params": str(include_type_params).lower()},
        )
        return format_response(response)

    @mcp.tool(annotations=MODIFYING)
    async def set_parameter(
        element_id: int,
        parameter_name: str,
        value: str,
        ctx: Context = None,
    ) -> str:
        """Set one parameter on an element. Numbers are read in tool units (mm, m2,
        m3, degrees); returns old and new values.

        Args:
            element_id: Element id.
            parameter_name: e.g. "Comments".
            value: New value.
        """
        data = {
            "element_id": element_id,
            "parameter_name": parameter_name,
            "value": value,
        }
        response = await revit_post("/set_parameter/", data, ctx)
        return format_response(response)
