# -*- coding: utf-8 -*-
"""Family discovery, loading, and placement tools."""

from typing import Annotated, Any, Dict

from pydantic import Field

from .schemas import Placement
from .utils import ADDITIVE, Context, DESTRUCTIVE, LONG_TIMEOUT, READ_ONLY, ToolError, format_response
from .utils import _is_failure

MAX_BATCH = 500


async def _progress(ctx, done, total):
    """Report progress when the client asked for it; never fail the tool over it."""
    if ctx is None:
        return
    try:
        await ctx.report_progress(done, total)
    except ValueError:  # called outside an MCP request (scripts, tests)
        pass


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
        """Place one instance of a loaded family (furniture, equipment, doors, windows...).

        Coordinates are in millimeters. Doors and windows are hosted on the
        wall nearest the point, so create walls first. Use list_families to
        find valid names, or load_family to bring in a new .rfa.

        Args:
            family_name: Family name, e.g. "Desk".
            type_name: Type within the family, e.g. "1525 x 762mm". Uses the
                first type when omitted.
            x: X coordinate in mm.
            y: Y coordinate in mm.
            z: Z offset in mm.
            rotation: Rotation about the vertical axis, in degrees.
            level_name: Level to place on, e.g. "Level 1".
            properties: Instance parameters to set afterwards, e.g.
                {"Comments": "AI placed"}.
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
        """Place many family instances in one call: colonnades, rows of windows, furniture.

        Prefer this to repeated place_family calls. Each instance is placed on
        its own, so one bad instance (unknown type, no wall within 1 m for a
        door or window) is reported without stopping the rest. Coordinates are
        in millimetres; doors and windows are hosted on the nearest wall.

        Args:
            instances: Up to 500 placements, each with family_name, x, y and
                optionally type_name, z, rotation, level_name, properties.
        """
        placed, errors = [], []
        total = len(instances)
        for index, item in enumerate(instances):
            payload = {
                "family_name": item.family_name,
                "type_name": item.type_name,
                "location": {"x": item.x, "y": item.y, "z": item.z},
                "rotation": item.rotation,
                "level_name": item.level_name,
                "properties": item.properties or {},
            }
            result = await revit_post("/place_family/", payload, ctx)
            if not isinstance(result, dict):
                # Revit unreachable or refusing us: later calls would fail the same way.
                raise ToolError("{}\nStopped after placing {} of {} instance(s).".format(
                    result, len(placed), total))
            if _is_failure(result):
                errors.append("#{} {}: {}".format(index, item.family_name, result.get("error")))
            else:
                placed.append({"index": index, "element_id": result.get("element_id"),
                               "host_wall": result.get("host_wall")})
            await _progress(ctx, index + 1, total)
        if not placed:
            raise ToolError("Error: none of the {} instance(s) could be placed.\n{}".format(
                total, "\n".join(errors[:20])))
        summary = {"status": "success",
                   "message": "Placed {} of {} instance(s)".format(len(placed), total),
                   "placed": placed}
        if errors:
            summary["errors"] = errors
        return format_response(summary)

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
        """Load a Revit family (.rfa file) from disk into the active document.

        Use this when a needed family (furniture, doors, windows, equipment) is
        not already loaded in the project — load it first, then place_family can
        place its types. The file_path must be a full path to a .rfa file
        accessible to the machine running Revit.

        Args:
            file_path: Full path to the .rfa family file, e.g.
                "C:\\ProgramData\\Autodesk\\RVT 2027\\Libraries\\English\\Furniture\\Chair.rfa"
            ctx: MCP context for logging
        """
        response = await revit_post("/load_family/", {"file_path": file_path}, ctx, timeout=LONG_TIMEOUT)
        return format_response(response)
