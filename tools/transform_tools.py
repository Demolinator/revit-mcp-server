# -*- coding: utf-8 -*-
"""Transform tools — move, copy, rotate, and mirror elements"""

from .schemas import MirrorPlane, Point, Vector, dump_one
from .utils import Context, MODIFYING, format_response


def register_transform_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register transform tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=MODIFYING)
    async def transform_elements(
        element_ids: list[int],
        operation: str,
        vector: Vector | None = None,
        axis_point: Point | None = None,
        angle: float | None = None,
        mirror_plane: MirrorPlane | None = None,
        ctx: Context = None,
    ) -> str:
        """Move, copy, rotate or mirror elements together (mm, degrees).
        move/copy need vector; rotate needs axis_point and angle; mirror needs
        mirror_plane. Copy returns the new ids.

        Args:
            element_ids: Elements to transform.
            operation: "move", "copy", "rotate" or "mirror".
            angle: Degrees, counter-clockwise, for rotate.
        """
        data = {
            "element_ids": element_ids,
            "operation": operation,
        }
        if vector is not None:
            data["vector"] = dump_one(vector)
        if axis_point is not None:
            data["axis_point"] = dump_one(axis_point)
        if angle is not None:
            data["angle"] = angle
        if mirror_plane is not None:
            data["mirror_plane"] = dump_one(mirror_plane)
        response = await revit_post("/transform_elements/", data, ctx)
        return format_response(response)
