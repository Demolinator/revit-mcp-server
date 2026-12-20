# -*- coding: UTF-8 -*-
"""
Transforms Module for Revit MCP
Handles move, copy, rotate, and mirror operations on elements
"""

from utils import get_element_id_value, make_element_id, suppress_warnings, commit_transaction
from pyrevit import routes, DB
from System.Collections.Generic import List
import json
import math
import traceback
import logging

logger = logging.getLogger(__name__)

MM_TO_FEET = 1.0 / 304.8


def register_transform_routes(api):
    """Register all transform routes with the API"""

    @api.route("/transform_elements/", methods=["POST"])
    def transform_elements_handler(doc, request):
        """Move, copy, rotate, or mirror elements."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = json.loads(request.data) if isinstance(request.data, str) else request.data

            element_ids = data.get("element_ids", [])
            operation = data.get("operation")

            if not element_ids:
                return routes.make_response(
                    data={"error": "element_ids is required and must not be empty"},
                    status=400,
                )
            if not operation:
                return routes.make_response(
                    data={"error": "operation is required (move, copy, rotate, mirror)"},
                    status=400,
                )
            if operation not in ("move", "copy", "rotate", "mirror"):
                return routes.make_response(
                    data={"error": "Invalid operation '{}'. Use: move, copy, rotate, mirror".format(operation)},
                    status=400,
                )

            # Validate and collect elements
            elem_id_list = []
            for eid in element_ids:
                elem_id = make_element_id(eid)
                elem = doc.GetElement(elem_id)
                if not elem:
                    return routes.make_response(
                        data={"error": "Element {} not found".format(eid)},
                        status=404,
                    )
                # Check if pinned
                if hasattr(elem, "Pinned") and elem.Pinned:
                    return routes.make_response(
                        data={"error": "Element {} is pinned. Unpin it first: modify_element with {{\"Pinned\": false}}.".format(eid)},
                        status=409,
                    )
                elem_id_list.append(elem_id)

            t = DB.Transaction(doc, "Transform Elements via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                new_element_ids = []
                # Collection overloads process hosted elements (door in wall) once
                id_collection = List[DB.ElementId](elem_id_list)

                if operation == "move":
                    vector = data.get("vector")
                    if not vector:
                        t.RollBack()
                        return routes.make_response(
                            data={"error": "vector is required for move operation"},
                            status=400,
                        )
                    translation = DB.XYZ(
                        float(vector.get("x", 0)) * MM_TO_FEET,
                        float(vector.get("y", 0)) * MM_TO_FEET,
                        float(vector.get("z", 0)) * MM_TO_FEET,
                    )
                    DB.ElementTransformUtils.MoveElements(doc, id_collection, translation)

                elif operation == "copy":
                    vector = data.get("vector")
                    if not vector:
                        t.RollBack()
                        return routes.make_response(
                            data={"error": "vector is required for copy operation"},
                            status=400,
                        )
                    translation = DB.XYZ(
                        float(vector.get("x", 0)) * MM_TO_FEET,
                        float(vector.get("y", 0)) * MM_TO_FEET,
                        float(vector.get("z", 0)) * MM_TO_FEET,
                    )
                    copied = DB.ElementTransformUtils.CopyElements(
                        doc, id_collection, translation
                    )
                    for cid in (copied or []):
                        new_element_ids.append(get_element_id_value(cid))

                elif operation == "rotate":
                    axis_point = data.get("axis_point")
                    angle = data.get("angle")
                    if not axis_point:
                        t.RollBack()
                        return routes.make_response(
                            data={"error": "axis_point is required for rotate operation"},
                            status=400,
                        )
                    if angle is None:
                        t.RollBack()
                        return routes.make_response(
                            data={"error": "angle is required for rotate operation"},
                            status=400,
                        )

                    center = DB.XYZ(
                        float(axis_point.get("x", 0)) * MM_TO_FEET,
                        float(axis_point.get("y", 0)) * MM_TO_FEET,
                        float(axis_point.get("z", 0)) * MM_TO_FEET,
                    )
                    # Create vertical axis line through the point
                    axis_line = DB.Line.CreateBound(
                        center, DB.XYZ(center.X, center.Y, center.Z + 1.0)
                    )
                    angle_rad = float(angle) * math.pi / 180.0

                    DB.ElementTransformUtils.RotateElements(
                        doc, id_collection, axis_line, angle_rad
                    )

                elif operation == "mirror":
                    mirror_plane = data.get("mirror_plane")
                    if not mirror_plane:
                        t.RollBack()
                        return routes.make_response(
                            data={"error": "mirror_plane is required for mirror operation"},
                            status=400,
                        )

                    origin = mirror_plane.get("origin") or {}
                    # No normal at all -> mirror across the XZ plane (normal +Y).
                    # A supplied normal: missing components are 0.
                    normal = mirror_plane.get("normal") or {"y": 1}

                    plane_origin = DB.XYZ(
                        float(origin.get("x", 0)) * MM_TO_FEET,
                        float(origin.get("y", 0)) * MM_TO_FEET,
                        float(origin.get("z", 0)) * MM_TO_FEET,
                    )
                    raw_normal = DB.XYZ(
                        float(normal.get("x", 0)),
                        float(normal.get("y", 0)),
                        float(normal.get("z", 0)),
                    )
                    if raw_normal.GetLength() < 1e-9:
                        t.RollBack()
                        return routes.make_response(
                            data={"error": "mirror_plane.normal must not be a zero vector"},
                            status=400,
                        )
                    plane_normal = raw_normal.Normalize()

                    plane = DB.Plane.CreateByNormalAndOrigin(plane_normal, plane_origin)

                    # mirrorCopies=False mirrors the elements in place
                    DB.ElementTransformUtils.MirrorElements(doc, id_collection, plane, False)

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)

                result = {
                    "status": "success",
                    "operation": operation,
                    "count": len(elem_id_list),
                    "message": "{} {} element{}".format(
                        {"move": "Moved", "copy": "Copied", "rotate": "Rotated", "mirror": "Mirrored"}.get(operation, operation),
                        len(elem_id_list),
                        "s" if len(elem_id_list) != 1 else "",
                    ),
                }
                if operation == "copy" and new_element_ids:
                    result["new_element_ids"] = new_element_ids

                return routes.make_response(data=result)

            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

        except Exception as e:
            logger.error("Failed to transform elements: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    logger.info("Transform routes registered successfully")
