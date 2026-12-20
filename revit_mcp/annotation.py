# -*- coding: UTF-8 -*-
"""
Annotation Module for Revit MCP
Handles dimensions and wall tagging
"""

from utils import (
    get_element_name,
    get_element_id_value,
    make_element_id,
    suppress_warnings,
    commit_transaction,
)
from pyrevit import routes, DB
import json
import traceback
import logging

logger = logging.getLogger(__name__)

MM_TO_FEET = 1.0 / 304.8


def _dimension_reference(elem):
    """A reference a dimension can attach to, or None.

    Walls: exterior side face. Family instances: center left/right reference
    plane, else center front/back. Grids, levels, reference planes and
    model/detail lines: the element itself.
    """
    if isinstance(elem, DB.Wall):
        refs = DB.HostObjectUtils.GetSideFaces(elem, DB.ShellLayerType.Exterior)
        if refs and refs.Count > 0:
            return refs[0]
        return None
    if isinstance(elem, DB.FamilyInstance):
        for ref_type in (
            DB.FamilyInstanceReferenceType.CenterLeftRight,
            DB.FamilyInstanceReferenceType.CenterFrontBack,
        ):
            refs = elem.GetReferences(ref_type)
            if refs and refs.Count > 0:
                return refs[0]
        return None
    if isinstance(elem, (DB.Grid, DB.Level, DB.ReferencePlane, DB.CurveElement)):
        return DB.Reference(elem)
    return None


def _anchor_point(elem, view):
    """A point on/near the element, used to place the dimension line."""
    try:
        loc = elem.Location
        if loc is not None and hasattr(loc, "Curve"):
            return loc.Curve.Evaluate(0.5, True)
        if loc is not None and hasattr(loc, "Point"):
            return loc.Point
    except Exception:
        pass
    try:
        if isinstance(elem, DB.Grid):
            return elem.Curve.Evaluate(0.5, True)
    except Exception:
        pass
    bb = elem.get_BoundingBox(view) or elem.get_BoundingBox(None)
    if bb:
        return bb.Min.Add(bb.Max).Multiply(0.5)
    return None


def register_annotation_routes(api):
    """Register all annotation routes with the API"""

    @api.route("/create_dimensions/", methods=["POST"])
    def create_dimensions_handler(doc, request):
        """Create dimension annotations in the current view."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            if not request or not request.data:
                return routes.make_response(
                    data={"error": "No data provided"}, status=400
                )

            data = json.loads(request.data) if isinstance(request.data, str) else request.data

            element_ids = data.get("element_ids", [])
            dimension_type = (data.get("dimension_type") or "linear").lower()

            if dimension_type == "angular":
                return routes.make_response(
                    data={"error": "Angular dimensions are not supported; use 'linear' or 'aligned'"},
                    status=400,
                )
            if dimension_type not in ("linear", "aligned"):
                return routes.make_response(
                    data={"error": "Unknown dimension_type '{}'; use 'linear' or 'aligned'".format(dimension_type)},
                    status=400,
                )

            if not element_ids:
                return routes.make_response(
                    data={"error": "No element_ids provided"}, status=400
                )

            # Get active view
            active_view = doc.ActiveView
            if not active_view:
                return routes.make_response(
                    data={"error": "No active view"}, status=400
                )

            # Check view type supports dimensions
            view_type = active_view.ViewType
            supported_types = [
                DB.ViewType.FloorPlan,
                DB.ViewType.CeilingPlan,
                DB.ViewType.Section,
                DB.ViewType.Elevation,
                DB.ViewType.Detail,
                DB.ViewType.EngineeringPlan,
                DB.ViewType.AreaPlan,
            ]
            if view_type not in supported_types:
                return routes.make_response(
                    data={"error": "Current view does not support dimensions — switch to a plan, section, or elevation view"},
                    status=400,
                )

            # Collect elements and their references
            ref_array = DB.ReferenceArray()
            element_points = []

            for eid in element_ids:
                elem_id = make_element_id(eid)
                elem = doc.GetElement(elem_id)
                if not elem:
                    return routes.make_response(
                        data={"error": "Element {} not found or not visible in the current view".format(eid)},
                        status=404,
                    )

                # Try to get a reference from the element
                try:
                    ref = _dimension_reference(elem)
                    point = _anchor_point(elem, active_view) if ref else None
                    if ref and point:
                        ref_array.Append(ref)
                        # Track a point for dimension line placement
                        element_points.append(point)
                except Exception as ref_err:
                    logger.warning("Could not get reference for element {}: {}".format(
                        eid, str(ref_err)
                    ))

            if ref_array.Size < 2:
                return routes.make_response(
                    data={"error": "Need at least 2 elements with valid geometry references to create a dimension"},
                    status=400,
                )

            t = DB.Transaction(doc, "Create Dimensions via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                created = []

                # Dimension line: "aligned" runs along first->last element;
                # "linear" runs along the view's horizontal or vertical axis,
                # whichever is closer to first->last. Offset 3 ft sideways.
                p1 = element_points[0]
                p2 = element_points[-1]
                view_dir = active_view.ViewDirection
                delta = p2.Subtract(p1)
                # Keep the dimension line in the view plane.
                delta = delta.Subtract(view_dir.Multiply(delta.DotProduct(view_dir)))
                right = active_view.RightDirection
                up = active_view.UpDirection
                if dimension_type == "aligned" and delta.GetLength() > 0.001:
                    axis = delta.Normalize()
                elif abs(delta.DotProduct(right)) >= abs(delta.DotProduct(up)):
                    axis = right
                else:
                    axis = up
                side = view_dir.CrossProduct(axis).Normalize()
                offset_dist = 3.0  # 3 feet offset
                half_span = max(abs(delta.DotProduct(axis)) / 2.0, 1.0)
                center = p1.Add(p2).Multiply(0.5).Add(side.Multiply(offset_dist))
                dim_line = DB.Line.CreateBound(
                    center.Subtract(axis.Multiply(half_span)),
                    center.Add(axis.Multiply(half_span)),
                )

                dim = doc.Create.NewDimension(active_view, dim_line, ref_array)

                if dim:
                    # Get dimension value
                    dim_value = ""
                    try:
                        dim_value = dim.ValueString
                    except Exception:
                        pass

                    created.append({
                        "id": get_element_id_value(dim),
                        "elements_dimensioned": element_ids,
                        "value": dim_value or "N/A",
                    })

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)

                message = "Created {} dimension annotation{} in the current view".format(
                    len(created),
                    "s" if len(created) != 1 else ""
                )

                return routes.make_response(
                    data={
                        "status": "success",
                        "created": created,
                        "count": len(created),
                        "message": message,
                    }
                )

            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

        except Exception as e:
            logger.error("Failed to create dimensions: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    @api.route("/tag_walls/", methods=["POST"])
    def tag_walls_handler(doc, request):
        """Tag all untagged walls in the current view."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = {}
            if request and request.data:
                data = json.loads(request.data) if isinstance(request.data, str) else request.data

            use_leader = data.get("use_leader", False)
            tag_type_name = data.get("tag_type_name")

            active_view = doc.ActiveView
            if not active_view:
                return routes.make_response(
                    data={"error": "No active view"}, status=400
                )

            # Find wall tag types
            tag_symbols = (
                DB.FilteredElementCollector(doc)
                .OfCategory(DB.BuiltInCategory.OST_WallTags)
                .OfClass(DB.FamilySymbol)
                .ToElements()
            )

            if not tag_symbols or len(tag_symbols) == 0:
                return routes.make_response(
                    data={"error": "No wall tag types found — load wall tag families into the project"},
                    status=400,
                )

            # Find specific tag type or use first
            target_tag = None
            if tag_type_name:
                for sym in tag_symbols:
                    try:
                        if get_element_name(sym) == tag_type_name:
                            target_tag = sym
                            break
                    except Exception:
                        continue

            if tag_type_name and not target_tag:
                return routes.make_response(data={
                    "error": "Wall tag type '{}' not found. Available: {}".format(
                        tag_type_name, ", ".join(sorted(get_element_name(s) for s in tag_symbols)))},
                    status=404)
            if not target_tag:
                target_tag = tag_symbols[0]

            # Get walls visible in the current view
            walls = (
                DB.FilteredElementCollector(doc, active_view.Id)
                .OfCategory(DB.BuiltInCategory.OST_Walls)
                .WhereElementIsNotElementType()
                .ToElements()
            )

            if not walls or len(walls) == 0:
                return routes.make_response(
                    data={"error": "Current view has no walls to tag"},
                    status=400,
                )

            # Find already-tagged walls
            existing_tags = (
                DB.FilteredElementCollector(doc, active_view.Id)
                .OfCategory(DB.BuiltInCategory.OST_WallTags)
                .WhereElementIsNotElementType()
                .ToElements()
            )

            tagged_wall_ids = set()
            for tag in existing_tags:
                try:
                    if hasattr(tag, "GetTaggedLocalElementIds"):  # Revit 2022+
                        for tagged_id in tag.GetTaggedLocalElementIds():
                            tagged_wall_ids.add(get_element_id_value(tagged_id))
                    elif hasattr(tag, "TaggedLocalElementId"):  # removed in 2023
                        tagged_wall_ids.add(get_element_id_value(tag.TaggedLocalElementId))
                except Exception:
                    continue

            t = DB.Transaction(doc, "Tag Walls via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                tags_placed = 0
                walls_already_tagged = 0
                skipped = []

                # Activate tag symbol
                if not target_tag.IsActive:
                    target_tag.Activate()
                    doc.Regenerate()

                for wall in walls:
                    wall_id_val = get_element_id_value(wall)
                    if wall_id_val in tagged_wall_ids:
                        walls_already_tagged += 1
                        continue

                    # Get wall midpoint for tag placement
                    try:
                        loc = wall.Location
                        if not loc or not hasattr(loc, "Curve"):
                            skipped.append({
                                "wall_id": wall_id_val,
                                "reason": "Wall has no location curve to anchor a tag",
                            })
                            continue

                        curve = loc.Curve
                        mid = curve.Evaluate(0.5, True)

                        # 7-arg IndependentTag.Create with the resolved tag type:
                        # doc, tagTypeId, viewId, ref, addLeader, orientation, point
                        ref = DB.Reference(wall)
                        tag = DB.IndependentTag.Create(
                            doc,
                            target_tag.Id,
                            active_view.Id,
                            ref,
                            use_leader,
                            DB.TagOrientation.Horizontal,
                            mid,
                        )

                        if tag:
                            tags_placed += 1
                        else:
                            skipped.append({
                                "wall_id": wall_id_val,
                                "reason": "IndependentTag.Create returned no tag",
                            })
                    except Exception as tag_err:
                        # Surface the reason instead of silently swallowing it —
                        # an opaque "tagged 0 walls" is undebuggable for users.
                        reason = str(tag_err)
                        logger.warning("Could not tag wall {}: {}".format(
                            wall_id_val, reason
                        ))
                        skipped.append({"wall_id": wall_id_val, "reason": reason})
                        continue

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)

                walls_total = len(walls)
                message = "Tagged {} wall{} ({} already tagged, {} failed, {} total in view)".format(
                    tags_placed,
                    "s" if tags_placed != 1 else "",
                    walls_already_tagged,
                    len(skipped),
                    walls_total,
                )

                response_data = {
                    "status": "success",
                    "tags_placed": tags_placed,
                    "walls_already_tagged": walls_already_tagged,
                    "walls_total": walls_total,
                    "message": message,
                }
                if skipped:
                    response_data["skipped"] = skipped

                return routes.make_response(data=response_data)

            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

        except Exception as e:
            logger.error("Failed to tag walls: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    logger.info("Annotation routes registered successfully")
