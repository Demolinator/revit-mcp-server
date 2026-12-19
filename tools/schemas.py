# -*- coding: utf-8 -*-
"""Typed arguments for the core building tools.

The JSON field names match what the Revit routes already read, so the HTTP
payloads are unchanged. Typing them gives the model a precise schema (units,
allowed values, required fields) and rejects malformed calls, such as a typo
in a key or an unknown element type, before they reach Revit.
"""

from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Point(_Strict):
    """A point in millimetres, project coordinates."""

    x: float = Field(description="X in millimetres")
    y: float = Field(description="Y in millimetres")
    z: float = Field(0.0, description="Z in millimetres (default 0)")


class Point2D(_Strict):
    """A plan location in millimetres."""

    x: float = Field(description="X in millimetres")
    y: float = Field(description="Y in millimetres")


class LineElement(_Strict):
    """A wall or beam drawn from start_point to end_point."""

    element_type: Literal["wall", "beam"]
    start_point: Point
    end_point: Point
    type_name: Optional[str] = Field(None, description='Family type, e.g. "Generic - 200mm"')
    level_name: Optional[str] = Field(None, description="Base level; defaults to the first level")
    height: Optional[float] = Field(None, gt=0, description="Wall height in mm (default 3000)")
    offset: Optional[float] = Field(None, description="Base offset from the level in mm (default 0)")
    structural: Optional[bool] = Field(None, description="Mark as structural (default false)")
    name: Optional[str] = Field(None, description="Label for your own reference")


class Segment(_Strict):
    """One edge of a boundary loop."""

    p0: Point
    p1: Point


class SurfaceElement(_Strict):
    """A floor, roof or ceiling bounded by a closed loop of segments."""

    element_type: Literal["floor", "roof", "ceiling"]
    boundary: List[Segment] = Field(
        min_length=3, description="Closed loop: each segment's p1 is the next one's p0, "
                                  "and the last p1 equals the first p0")
    type_name: Optional[str] = Field(None, description="Floor/roof/ceiling type name")
    level_name: Optional[str] = Field(None, description="Host level; defaults to the first level")
    offset: Optional[float] = Field(None, description="Offset from the level in mm (default 0)")
    name: Optional[str] = Field(None, description="Label for your own reference")


class LevelSpec(_Strict):
    elevation: float = Field(description="Elevation in mm from the project origin")
    name: Optional[str] = Field(None, description='Level name, e.g. "Level 2" (auto-named if omitted)')


class GridSpec(_Strict):
    start_point: Point
    end_point: Point
    name: Optional[str] = Field(None, description='Grid name, e.g. "A" or "1" (auto-named if omitted)')


def dump(items):
    """Models -> the plain dicts the routes expect (omitting unset fields)."""
    return [item.model_dump(exclude_none=True) for item in items]
