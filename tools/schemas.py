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
    """A point in millimetres, project coordinates."""

    x: float = Field(description="X in millimetres")
    y: float = Field(description="Y in millimetres")
    z: float = Field(0.0, description="Z in millimetres (default 0)")


class Point2D(_Strict):
    """A plan location in millimetres."""

    x: float = Field(description="X in millimetres")
    y: float = Field(description="Y in millimetres")


class LineElement(_Strict):
    """A wall or beam from start_point to end_point: straight, or an arc via mid_point."""

    element_type: Literal["wall", "beam"]
    start_point: Point
    end_point: Point
    mid_point: Optional[Point] = Field(
        None, description="Makes the element a circular arc through this point (mm). "
                          "Any point on the arc between start and end. For a full circle "
                          "use two half-circle arcs")
    type_name: Optional[str] = Field(None, description='Family type, e.g. "Generic - 200mm"')
    level_name: Optional[str] = Field(None, description="Base level; defaults to the first level")
    height: Optional[float] = Field(None, gt=0, description="Wall height in mm (default 3000)")
    offset: Optional[float] = Field(None, description="Base offset from the level in mm (default 0)")
    structural: Optional[bool] = Field(None, description="Mark as structural (default false)")
    name: Optional[str] = Field(None, description="Label for your own reference")


class Segment(_Strict):
    """One edge of a boundary loop: straight, or an arc through `mid`."""

    p0: Point
    p1: Point
    mid: Optional[Point] = Field(
        None, description="Makes this edge a circular arc through this point (mm). "
                          "A circle is two half-circle segments")
    defines_slope: Optional[bool] = Field(
        None, description="Roofs with a slope only: false makes this edge a gable end "
                          "instead of a sloped eave (default true)")


class SurfaceElement(_Strict):
    """A floor, roof or ceiling bounded by a closed loop of segments."""

    element_type: Literal["floor", "roof", "ceiling"]
    boundary: List[Segment] = Field(
        min_length=2, description="Closed loop: each segment's p1 is the next one's p0, "
                                  "and the last p1 equals the first p0. At least 3 "
                                  "segments, or 2 when at least one is an arc")
    type_name: Optional[str] = Field(None, description="Floor/roof/ceiling type name")
    level_name: Optional[str] = Field(None, description="Host level; defaults to the first level")
    offset: Optional[float] = Field(None, description="Offset from the level in mm (default 0)")
    slope: Optional[float] = Field(
        None, gt=0, lt=89, description="Roofs only: pitch in degrees for every edge (a hip "
                                       "roof; steep slopes on small footprints make spires and "
                                       "cones). Mark gable ends with defines_slope=false")
    name: Optional[str] = Field(None, description="Label for your own reference")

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
    elevation: float = Field(description="Elevation in mm from the project origin")
    name: Optional[str] = Field(None, description='Level name, e.g. "Level 2" (auto-named if omitted)')


class GridSpec(_Strict):
    start_point: Point
    end_point: Point
    name: Optional[str] = Field(None, description='Grid name, e.g. "A" or "1" (auto-named if omitted)')


class Vector(_Strict):
    """A direction or displacement; x/y/z in mm for displacements."""

    x: float = 0.0
    y: float = 0.0
    z: float = 0.0


class FramingElement(_Strict):
    """A structural beam between two points; z is an offset from the level."""

    start_point: Point
    end_point: Point
    type_name: Optional[str] = Field(None, description='Beam type, e.g. "W12X26"')
    level_name: Optional[str] = Field(None, description="Reference level; defaults to the lowest")
    name: Optional[str] = Field(None, description="Label for your own reference")


class SeparationLine(_Strict):
    start_point: Point
    end_point: Point


class MirrorPlane(_Strict):
    origin: Point = Field(description="A point on the mirror plane (mm)")
    normal: Vector = Field(description='Plane normal, e.g. {"x": 1} mirrors across a plane '
                                       'parallel to the Y axis')


class SectionBox(_Strict):
    origin: Point = Field(description="Centre of the cut (mm)")
    direction: Vector = Field(description="Viewing direction, e.g. {\"y\": 1} looks north")
    up: Vector = Field(Vector(z=1), description="Up direction (default +Z)")
    width: float = Field(gt=0, description="Section width in mm")
    height: float = Field(gt=0, description="Section height in mm")
    depth: float = Field(gt=0, description="How far the view looks past the cut, in mm")


ParamValue = Union[str, float, int, bool]


class Placement(_Strict):
    """One family instance to place."""

    family_name: str = Field(description='Family name as list_families gives it, e.g. "Desk"')
    type_name: Optional[str] = Field(None, description="Type within the family; first type if omitted")
    x: float = Field(description="X in mm")
    y: float = Field(description="Y in mm")
    z: float = Field(0.0, description="Height above the level in mm")
    rotation: float = Field(0.0, description="Rotation about the vertical axis, degrees")
    level_name: Optional[str] = Field(None, description="Level to place on")
    properties: Optional[Dict[str, ParamValue]] = Field(
        None, description='Instance parameters to set, e.g. {"Height": 9000} (lengths in mm)')


def dump(items):
    """Models -> the plain dicts the routes expect (omitting unset fields)."""
    return [item.model_dump(exclude_none=True) for item in items]


def dump_one(item):
    """One model (or None) -> dict without unset fields."""
    return None if item is None else item.model_dump(exclude_none=True)
