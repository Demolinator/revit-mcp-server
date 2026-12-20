# -*- coding: utf-8 -*-
"""Room creation tools — rooms and room separation lines"""

from typing import Annotated

from pydantic import Field

from .schemas import Point2D, RoomSpec, SeparationLine, dump
from .utils import ADDITIVE, Context, format_response, post_batch


def register_room_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register room tools with the MCP server."""
    _ = revit_image  # Acknowledge unused parameter

    @mcp.tool(annotations=ADDITIVE)
    async def create_room(
        level_name: str,
        location: Point2D,
        name: str | None = None,
        number: str | None = None,
        ctx: Context = None,
    ) -> str:
        """Create a room on a level. The location (mm) must lie inside an area
        enclosed by walls or separation lines, otherwise the call fails.
        """
        data = {"level_name": level_name, "location": location.model_dump()}
        if name is not None:
            data["name"] = name
        if number is not None:
            data["number"] = number
        response = await revit_post("/create_room/", data, ctx)
        return format_response(response)

    @mcp.tool(annotations=ADDITIVE)
    async def create_rooms(
        rooms: Annotated[list[RoomSpec], Field(min_length=1, max_length=500)],
        ctx: Context = None,
    ) -> str:
        """Create up to 500 rooms in one call. Each location (mm) must lie inside
        an enclosed area; failures are listed without stopping the rest."""
        items = [(room.name or "room", room.model_dump(exclude_none=True)) for room in rooms]
        return await post_batch(revit_post, "/create_room/", items, ctx, "rooms", ("room_id",))

    @mcp.tool(annotations=ADDITIVE)
    async def create_room_separation(
        lines: list[SeparationLine],
        level_name: str | None = None,
        view_name: str | None = None,
        ctx: Context = None,
    ) -> str:
        """Create room separation lines (mm): invisible boundaries for rooms in
        open-plan areas.

        Args:
            level_name: Level for the lines (default: active view's level).
            view_name: Plan view to draw in (default: a floor plan of that level).
        """
        data = {"lines": dump(lines)}
        if level_name is not None:
            data["level_name"] = level_name
        if view_name is not None:
            data["view_name"] = view_name
        response = await revit_post("/create_room_separation/", data, ctx)
        return format_response(response)
