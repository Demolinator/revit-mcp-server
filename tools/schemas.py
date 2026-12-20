# -*- coding: utf-8 -*-
"""Typed arguments for the core building tools.

The JSON field names match what the Revit routes already read, so the HTTP
payloads are unchanged. Typing them gives the model a precise schema (units,
allowed values, required fields) and rejects malformed calls, such as a typo
in a key or an unknown element type, before they reach Revit.
"""

from typing import Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Point(_Strict):
    """Point in mm."""

    x: float
    y: float
    z: float = 0.0


class Point2D(_Strict):
    """Plan point in mm."""

    x: float
    y: float


class LineElement(_Strict):
    """A wall or beam from start_point to end_point: straight, or an arc via mid_point."""

    element_type: Literal["wall", "beam"]
    start_point: Point
    end_point: Point
    mid_point: Optional[Point] = Field(None, description="Point on the arc: makes it curved")
    type_name: Optional[str] = Field(None, description='e.g. "Generic - 200mm"')
    level_name: Optional[str] = None
    height: Optional[float] = Field(None, gt=0)
    offset: Optional[float] = None
    structural: Optional[bool] = None
    name: Optional[str] = None


class Segment(_Strict):
    """Boundary edge."""

    p0: Point
    p1: Point
    mid: Optional[Point] = Field(None, description="Point on the arc: makes the edge curved")
    defines_slope: Optional[bool] = Field(None, description="Sloped roofs: false = gable end")


class SurfaceElement(_Strict):
    """Floor, roof or ceiling."""

    element_type: Literal["floor", "roof", "ceiling"]
    boundary: List[Segment] = Field(min_length=2, description="Closed loop, each p1 = next p0")
    type_name: Optional[str] = None
    level_name: Optional[str] = None
    offset: Optional[float] = None
    slope: Optional[float] = Field(None, gt=0, lt=89, description="Roofs: pitch, degrees")
    name: Optional[str] = None

    @model_validator(mode="after")
    def _closed_loop(self):
        segs = self.boundary
        if self.slope is not None and self.element_type != "roof":
            raise ValueError("slope applies to roofs only")
        if len(segs) < 3 and not any(seg.mid for seg in segs):
            raise ValueError("a boundary needs at least 3 segments, or 2 when one is an arc "
                             "(a semicircle) or both are (a circle)")
        for i, seg in enumerate(segs):
            nxt = segs[(i + 1) % len(segs)]
            gap = max(abs(seg.p1.x - nxt.p0.x), abs(seg.p1.y - nxt.p0.y))
            if gap > 1.0:
                raise ValueError(
                    "boundary is not closed: segment {} ends at ({:g}, {:g}) but segment {} "
                    "starts at ({:g}, {:g})".format(i, seg.p1.x, seg.p1.y, (i + 1) % len(segs),
                                                    nxt.p0.x, nxt.p0.y))
        return self


class LevelSpec(_Strict):
    elevation: float
    name: Optional[str] = None


class GridSpec(_Strict):
    start_point: Point
    end_point: Point
    name: Optional[str] = None


class Vector(_Strict):
    """Vector (mm for displacements)."""

    x: float = 0.0
    y: float = 0.0
    z: float = 0.0


class FramingElement(_Strict):
    """Beam; z is an offset from the level."""

    start_point: Point
    end_point: Point
    type_name: Optional[str] = None
    level_name: Optional[str] = None
    name: Optional[str] = None


class SeparationLine(_Strict):
    start_point: Point
    end_point: Point


class MirrorPlane(_Strict):
    origin: Point
    normal: Vector = Field(description='e.g. {"x": 1} mirrors across a north-south plane')


class SectionBox(_Strict):
    origin: Point = Field(description="Centre of the cut")
    direction: Vector = Field(description='Looking direction, e.g. {"y": 1} = north')
    up: Vector = Vector(z=1)
    width: float = Field(gt=0)
    height: float = Field(gt=0)
    depth: float = Field(gt=0, description="View depth past the cut")


ParamValue = Union[str, float, int, bool]


class Placement(_Strict):
    """Family instance; mm, degrees."""

    family_name: str
    type_name: Optional[str] = None
    x: float
    y: float
    z: float = Field(0.0, description="Above the level")
    rotation: float = 0.0
    level_name: Optional[str] = None
    properties: Optional[Dict[str, ParamValue]] = Field(None, description='e.g. {"Height": 9000}')


class RoomSpec(_Strict):
    """Room; location (mm) inside an enclosed area."""

    level_name: str
    location: Point2D
    name: Optional[str] = None
    number: Optional[str] = None


def dump(items):
    """Models -> the plain dicts the routes expect (omitting unset fields)."""
    return [item.model_dump(exclude_none=True) for item in items]


def dump_one(item):
    """One model (or None) -> dict without unset fields."""
    return None if item is None else item.model_dump(exclude_none=True)
