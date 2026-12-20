# -*- coding: utf-8 -*-
"""Family discovery, loading, and placement tools."""

from typing import Annotated, Any, Dict

from pydantic import Field

from .schemas import Placement
from .utils import ADDITIVE, Context, DESTRUCTIVE, LONG_TIMEOUT, READ_ONLY, format_response, post_batch

MAX_BATCH = 500



def register_family_tools(mcp, revit_get, revit_post):
    """Register place_family(ies), list_families, list_family_categories, load_family."""

    @mcp.tool(annotations=ADDITIVE)
    async def place_family(
        family_name: str,
        type_name: str | None = None,
        x: float = 0.0,
        y: float = 0.0,
        z: float = 0.0,
        rotation: float = 0.0,
        level_name: str | None = None,
        properties: Dict[str, Any] | None = None,
        ctx: Context = None,
    ) -> str:
        """Place one family instance (mm). For several, use place_families.
        Doors and windows are hosted on the nearest wall (within 1 m), so create
        walls first. list_families gives valid names; load_family adds an .rfa.

        Args:
            family_name: e.g. "Desk".
            type_name: Type in the family (default: first type).
            x: X in mm.
            y: Y in mm.
            z: Height above the level in mm.
            rotation: Degrees about the vertical axis.
            level_name: Level to place on.
            properties: Instance parameters to set, e.g. {"Comments": "AI placed"}.
        """
        payload = {
            "family_name": family_name,
            "type_name": type_name,
            "location": {"x": x, "y": y, "z": z},
            "rotation": rotation,
            "level_name": level_name,
            "properties": properties or {},
        }
        return format_response(await revit_post("/place_family/", payload, ctx))

    @mcp.tool(annotations=ADDITIVE)
    async def place_families(
        instances: Annotated[list[Placement], Field(min_length=1, max_length=MAX_BATCH)],
        ctx: Context = None,
    ) -> str:
        """Place up to 500 family instances in one call (mm): colonnades, window
        rows, furniture, equipment. Each is placed separately; failures are listed
        without stopping the rest. Doors and windows host on the nearest wall.
        """
        items = [(item.family_name, {
            "family_name": item.family_name,
            "type_name": item.type_name,
            "location": {"x": item.x, "y": item.y, "z": item.z},
            "rotation": item.rotation,
            "level_name": item.level_name,
            "properties": item.properties or {},
        }) for item in instances]
        return await post_batch(revit_post, "/place_family/", items, ctx, "placements",
                                ("element_id", "host_wall"))

    @mcp.tool(annotations=READ_ONLY)
    async def list_families(
        contains: str | None = None, limit: int = 50, ctx: Context = None
    ) -> str:
        """List loaded family types as family name, type name, and category.

        Args:
            contains: Only return families or types whose name contains this text.
            limit: Maximum number of results (default 50).
        """
        query = {}
        if contains:
            query["contains"] = contains
        if limit != 50:
            query["limit"] = str(limit)
        return format_response(await revit_get("/list_families/", ctx, params=query))

    @mcp.tool(annotations=READ_ONLY)
    async def list_family_categories(ctx: Context = None) -> str:
        """List the categories that have loadable families in this model, with counts."""
        return format_response(await revit_get("/list_family_categories/", ctx))

    @mcp.tool(annotations=DESTRUCTIVE)
    async def load_family(file_path: str, ctx: Context = None) -> str:
        """Load an .rfa family file into the document, so place_family can use it.

        Args:
            file_path: Full local path to the .rfa file.
        """
        response = await revit_post("/load_family/", {"file_path": file_path}, ctx, timeout=LONG_TIMEOUT)
        return format_response(response)
