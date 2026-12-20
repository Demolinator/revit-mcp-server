# -*- coding: UTF-8 -*-
"""
Placement Module for Revit MCP
Handles family placement and element creation functionality
"""

from utils import (
    get_element_name, find_family_symbol_safely, get_element_id_value, suppress_warnings,
    commit_transaction, set_parameter_value,
)
from revit_mcp.paths import check_path
from pyrevit import routes, DB
import json
import os
import traceback
import logging

logger = logging.getLogger(__name__)


def register_placement_routes(api):
    """Register all placement-related routes with the API"""

    @api.route("/place_family/", methods=["POST"])
    def place_family(doc, request):
        """
        Place a family instance at a specified location in the model.

        Expected request data:
        {
            "family_name": "Basic Wall",
            "type_name": "Generic - 200mm",
            "location": {"x": 0.0, "y": 0.0, "z": 0.0},
            "rotation": 0.0,
            "level_name": "Level 1",
            "properties": {
                "Mark": "A1",
                "Comments": "Placed through API"
            }
        }
        """
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            # Parse request data
            if not request or not request.data:
                return routes.make_response(
                    data={"error": "No data provided or invalid request format"},
                    status=400,
                )

            # Parse JSON if needed
            data = None
            if isinstance(request.data, str):
                try:
                    data = json.loads(request.data)
                except Exception as json_err:
                    return routes.make_response(
                        data={"error": "Invalid JSON format: {}".format(str(json_err))},
                        status=400,
                    )
            else:
                data = request.data

            # Validate data structure
            if not data or not isinstance(data, dict):
                return routes.make_response(
                    data={"error": "Invalid data format - expected JSON object"},
                    status=400,
                )

            # Extract required fields
            family_name = data.get("family_name")
            type_name = data.get("type_name")
            location = data.get("location", {})
            rotation = data.get("rotation", 0.0)
            level_name = data.get("level_name")
            properties = data.get("properties", {})

            # Basic validation
            if not family_name:
                return routes.make_response(
                    data={"error": "No family_name provided"}, status=400
                )

            # Validate location
            if not location or not all(k in location for k in ["x", "y", "z"]):
                return routes.make_response(
                    data={
                        "error": "Invalid location - must include x, y, z coordinates"
                    },
                    status=400,
                )

            logger.info(
                "Placing family: {} - {}".format(
                    family_name, type_name or "Default Type"
                )
            )

            # Find the appropriate family symbol (type)
            target_symbol = find_family_symbol_safely(doc, family_name, type_name)

            if not target_symbol:
                # Get list of available families for better error message
                available_families = []
                try:
                    symbols = (
                        DB.FilteredElementCollector(doc)
                        .OfClass(DB.FamilySymbol)
                        .ToElements()
                    )
                    family_names = set()
                    for symbol in symbols[
                        :50
                    ]:  # Limit to prevent overwhelming response
                        try:
                            family_name_safe = get_element_name(symbol)
                            family_names.add(family_name_safe)
                        except:
                            continue
                    available_families = sorted(list(family_names))
                except:
                    available_families = ["Could not retrieve family list"]

                return routes.make_response(
                    data={
                        "error": "Family type not found: {} - {}".format(
                            family_name, type_name or "Any"
                        ),
                        "available_families": available_families[:20],  # Show first 20
                    },
                    status=404,
                )

            # Find level if specified
            target_level = None
            if level_name:
                levels = (
                    DB.FilteredElementCollector(doc)
                    .OfCategory(DB.BuiltInCategory.OST_Levels)
                    .WhereElementIsNotElementType()
                    .ToElements()
                )

                for level in levels:
                    try:
                        level_name_safe = get_element_name(level)
                        if level_name_safe == level_name:
                            target_level = level
                            break
                    except:
                        continue

                if not target_level:
                    return routes.make_response(
                        data={"error": "Level not found: {}".format(level_name)},
                        status=404,
                    )

            # Create the location point. Inputs are in MILLIMETERS (consistent
            # with every other creation tool); Revit's internal unit is feet, so
            # convert. Previously the raw mm value was used as feet, placing
            # families ~304.8x too far from the intended point.
            MM_TO_FEET = 1.0 / 304.8
            try:
                point = DB.XYZ(
                    float(location["x"]) * MM_TO_FEET,
                    float(location["y"]) * MM_TO_FEET,
                    float(location["z"]) * MM_TO_FEET,
                )
            except (ValueError, TypeError) as coord_error:
                return routes.make_response(
                    data={"error": "Invalid coordinates: {}".format(str(coord_error))},
                    status=400,
                )

            # Start a transaction
            transaction_name = "Place Family Instance via MCP"
            t = DB.Transaction(doc, transaction_name)
            t.Start()
            suppress_warnings(t)

            try:
                # Ensure the symbol is activated
                if not target_symbol.IsActive:
                    target_symbol.Activate()
                    doc.Regenerate()  # Ensure activation takes effect

                # Doors and windows must be hosted by a wall. Using the
                # non-hosted NewFamilyInstance overload for these silently
                # produces an unhosted instance snapped to the origin, so we
                # locate the nearest wall and use the host-based overload.
                # Other host-based families (ceiling/face/wall-hosted fixtures)
                # are not auto-hosted: guessing a wall for them is wrong.
                needs_wall_host = False
                try:
                    if target_symbol.Category:
                        cat_id = get_element_id_value(target_symbol.Category.Id)
                        if cat_id in (
                            int(DB.BuiltInCategory.OST_Windows),
                            int(DB.BuiltInCategory.OST_Doors),
                        ):
                            needs_wall_host = True
                except Exception:
                    pass

                if not needs_wall_host:
                    try:
                        fpt = target_symbol.Family.FamilyPlacementType
                        if fpt == DB.FamilyPlacementType.OneLevelBasedHosted:
                            t.RollBack()
                            return routes.make_response(
                                data={
                                    "error": "Family '{}' is host-based; place_family only auto-hosts doors and windows on walls. Place it on its host in Revit.".format(family_name)
                                },
                                status=400,
                            )
                    except Exception:
                        pass

                host_wall = None
                best_dist = None
                if needs_wall_host:
                    # Find the wall whose location curve passes closest to the
                    # point in plan (the curve sits at the wall's base, so compare
                    # at the curve's elevation, not the sill height).
                    walls = (
                        DB.FilteredElementCollector(doc)
                        .OfCategory(DB.BuiltInCategory.OST_Walls)
                        .WhereElementIsNotElementType()
                        .ToElements()
                    )
                    for w in walls:
                        try:
                            wloc = w.Location
                            if not wloc or not hasattr(wloc, "Curve"):
                                continue
                            curve = wloc.Curve
                            test_pt = DB.XYZ(point.X, point.Y, curve.GetEndPoint(0).Z)
                            d = curve.Distance(test_pt)
                            if best_dist is None or d < best_dist:
                                best_dist = d
                                host_wall = w
                        except Exception:
                            continue

                    max_host_dist_mm = 1000.0
                    if host_wall is not None and best_dist * 304.8 > max_host_dist_mm:
                        t.RollBack()
                        return routes.make_response(
                            data={
                                "error": "Family '{}' must be hosted by a wall, but the nearest wall (id {}) is {:.0f} mm from the requested point (limit {:.0f} mm). Place the point on a wall's location line.".format(
                                    family_name, get_element_id_value(host_wall), best_dist * 304.8, max_host_dist_mm
                                )
                            },
                            status=400,
                        )

                # Create the instance
                if host_wall is not None:
                    # Wall-hosted placement (windows/doors)
                    if target_level:
                        new_instance = doc.Create.NewFamilyInstance(
                            point,
                            target_symbol,
                            host_wall,
                            target_level,
                            DB.Structure.StructuralType.NonStructural,
                        )
                    else:
                        new_instance = doc.Create.NewFamilyInstance(
                            point,
                            target_symbol,
                            host_wall,
                            DB.Structure.StructuralType.NonStructural,
                        )
                elif needs_wall_host:
                    # Hosted family but no wall found nearby — fail clearly
                    # instead of creating a broken unhosted instance at the origin.
                    t.RollBack()
                    return routes.make_response(
                        data={
                            "error": "Family '{}' must be hosted by a wall, but no wall was found near the requested location. Create the host wall first.".format(family_name)
                        },
                        status=400,
                    )
                elif target_level:
                    # Place on specific level
                    new_instance = doc.Create.NewFamilyInstance(
                        point,
                        target_symbol,
                        target_level,
                        DB.Structure.StructuralType.NonStructural,
                    )
                else:
                    # Place without level specification
                    new_instance = doc.Create.NewFamilyInstance(
                        point, target_symbol, DB.Structure.StructuralType.NonStructural
                    )

                logger.info(
                    "Family instance created with ID: {}".format(
                        get_element_id_value(new_instance)
                    )
                )

                # Apply rotation if specified
                if rotation != 0:
                    try:
                        rotation_radians = float(rotation) * (3.14159265359 / 180.0)
                        axis = DB.Line.CreateBound(point, point.Add(DB.XYZ(0, 0, 1)))

                        if hasattr(new_instance.Location, "Rotate"):
                            success = new_instance.Location.Rotate(
                                axis, rotation_radians
                            )
                            if success:
                                logger.info(
                                    "Element rotated by {} degrees".format(rotation)
                                )
                            else:
                                logger.warning(
                                    "Rotation failed - element may not support rotation"
                                )
                    except Exception as rotate_err:
                        logger.warning(
                            "Could not rotate element: {}".format(str(rotate_err))
                        )

                # Set custom properties
                properties_set = []
                properties_failed = []

                for param_name, param_value in properties.items():
                    try:
                        param = new_instance.LookupParameter(param_name)
                        if param and not param.IsReadOnly:
                            # Numbers for Double params are in tool units
                            # (mm, m2, m3, degrees)
                            set_error = set_parameter_value(param, param_value)
                            if set_error:
                                properties_failed.append(
                                    "{} ({})".format(param_name, set_error)
                                )
                            else:
                                properties_set.append(param_name)
                        else:
                            if param:
                                properties_failed.append(
                                    "{} (read-only)".format(param_name)
                                )
                            else:
                                properties_failed.append(
                                    "{} (not found)".format(param_name)
                                )
                    except Exception as param_error:
                        properties_failed.append(
                            "{} (error: {})".format(param_name, str(param_error))
                        )

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)
                logger.info("Transaction committed successfully")

                # Get actual placed location (may differ due to level constraints).
                # Report in millimeters to match the input units.
                FEET_TO_MM = 304.8
                try:
                    actual_location = new_instance.Location.Point
                    actual_coords = {
                        "x": actual_location.X * FEET_TO_MM,
                        "y": actual_location.Y * FEET_TO_MM,
                        "z": actual_location.Z * FEET_TO_MM,
                    }
                except:
                    actual_coords = {"x": point.X * FEET_TO_MM, "y": point.Y * FEET_TO_MM, "z": point.Z * FEET_TO_MM}

                # Return information about the placed instance
                response_data = {
                    "status": "success",
                    "element_id": get_element_id_value(new_instance),
                    "family_name": family_name,
                    "type_name": type_name,
                    "requested_location": {"x": point.X * FEET_TO_MM, "y": point.Y * FEET_TO_MM, "z": point.Z * FEET_TO_MM},
                    "actual_location": actual_coords,
                    "rotation_degrees": rotation,
                    "level": level_name if target_level else None,
                    "properties_set": properties_set,
                    "properties_failed": properties_failed,
                }

                return routes.make_response(data=response_data)

            except Exception as tx_error:
                # Roll back the transaction if something went wrong
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                    logger.error("Transaction rolled back due to error")
                raise tx_error

        except Exception as e:
            logger.error("Failed to place family: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    @api.route("/load_family/", methods=["POST"])
    def load_family(doc, request):
        """
        Load a Revit family (.rfa) from disk into the active document, so its
        types become available to place_family. Must run outside a transaction
        (LoadFamily manages its own), so this route does not open one.

        Payload: { "file_path": "C:\\\\path\\\\to\\\\Family.rfa" }
        """
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )
            data = json.loads(request.data) if isinstance(request.data, str) else request.data
            file_path = data.get("file_path")
            if not file_path:
                return routes.make_response(
                    data={"error": "file_path is required (full path to a .rfa file)"},
                    status=400,
                )
            file_path, path_error = check_path(file_path, extensions=(".rfa",))
            if path_error:
                return routes.make_response(data={"error": path_error}, status=400)
            if not os.path.exists(file_path):
                return routes.make_response(
                    data={"error": "Family file not found: {}".format(file_path)},
                    status=404,
                )

            try:
                result = doc.LoadFamily(file_path)
                # IronPython may return (bool, Family) for the out-param overload
                ok = result[0] if isinstance(result, tuple) else result
            except Exception as le:
                return routes.make_response(
                    data={"error": "LoadFamily failed: {}".format(str(le))},
                    status=500,
                )

            fam_name = os.path.splitext(os.path.basename(file_path))[0]
            if not ok:
                return routes.make_response(data={
                    "status": "already_loaded",
                    "family_name": fam_name,
                    "file_path": file_path,
                    "message": "Family '{}' was already loaded (or no new types added)".format(fam_name),
                })
            return routes.make_response(data={
                "status": "success",
                "family_name": fam_name,
                "file_path": file_path,
                "message": "Loaded family '{}'. Its types are now available to place_family.".format(fam_name),
            })
        except Exception as e:
            logger.error("load_family failed: {}".format(str(e)))
            return routes.make_response(data={"error": str(e)}, status=500)

    @api.route("/list_families/", methods=["GET"])
    def list_families(doc, request, contains=None, limit=None):
        """
        Get a flat list of family names and their types in the current Revit model.
        Query params (passed by pyRevit as keyword arguments):
            contains: case-insensitive filter on family or type name
            limit: maximum results (default 50, max 500)
        Returns:
            list: [{ 'family_name': str, 'type_name': str, 'category': str, 'is_active': bool }]
        """
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            try:
                limit = int(limit) if limit not in (None, "") else 50
            except (TypeError, ValueError):
                return routes.make_response(
                    data={"error": "limit must be an integer"}, status=400
                )
            limit = max(1, min(limit, 500))
            needle = (contains or "").strip().lower()

            symbols = (
                DB.FilteredElementCollector(doc).OfClass(DB.FamilySymbol).ToElements()
            )
            families = []
            total = 0
            for symbol in symbols:
                try:
                    family_name = get_element_name(symbol.Family)
                    type_name = get_element_name(symbol)
                    if needle and needle not in (family_name or "").lower() \
                            and needle not in (type_name or "").lower():
                        continue
                    total += 1
                    if len(families) >= limit:
                        continue
                    category = symbol.Category.Name if symbol.Category else "Unknown"
                    is_active = symbol.IsActive
                    families.append(
                        {
                            "family_name": family_name,
                            "type_name": type_name,
                            "category": category,
                            "is_active": is_active,
                        }
                    )
                except Exception:
                    continue
            return routes.make_response(
                data={
                    "families": families,
                    "count": len(families),
                    "total": total,
                    "truncated": total > len(families),
                    "truncated_total": len(families),
                    "status": "success",
                    "message": "Showing {} of {} family type(s){}".format(
                        len(families), total,
                        " matching '{}'".format(contains) if needle else "",
                    ),
                }
            )
        except Exception as e:
            logger.error("Failed to list families: {}".format(str(e)))
            return routes.make_response(
                data={"error": "Failed to list families: {}".format(str(e))}, status=500
            )

    @api.route("/list_family_categories/", methods=["GET"])
    def list_family_categories(doc):
        """
        Get a list of all family categories in the current Revit model

        Returns:
            dict: List of categories with family counts
        """
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            logger.info("Listing all family categories")

            # Get all family symbols
            symbols = (
                DB.FilteredElementCollector(doc).OfClass(DB.FamilySymbol).ToElements()
            )

            categories = {}

            for symbol in symbols:
                try:
                    # Get category name
                    category_name = "Unknown"
                    try:
                        if symbol.Category:
                            category_name = symbol.Category.Name
                    except:
                        pass

                    if category_name not in categories:
                        categories[category_name] = 0

                    categories[category_name] += 1

                except Exception as e:
                    logger.warning("Could not process family symbol: {}".format(str(e)))
                    continue

            # Sort by name
            sorted_categories = dict(sorted(categories.items()))

            return routes.make_response(
                data={
                    "categories": sorted_categories,
                    "total_categories": len(sorted_categories),
                    "status": "success",
                }
            )

        except Exception as e:
            logger.error("Failed to list family categories: {}".format(str(e)))
            return routes.make_response(
                data={"error": "Failed to list family categories: {}".format(str(e))},
                status=500,
            )

    @api.route("/list_levels/", methods=["GET"])
    def list_levels(doc):
        """
        Get a list of all levels in the current Revit model

        Returns:
            dict: List of levels with their elevations
        """
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            logger.info("Listing all available levels")

            # Get all levels
            levels = (
                DB.FilteredElementCollector(doc)
                .OfCategory(DB.BuiltInCategory.OST_Levels)
                .WhereElementIsNotElementType()
                .ToElements()
            )

            levels_info = []

            for level in levels:
                try:
                    level_name = get_element_name(level)
                    elevation = level.Elevation

                    levels_info.append(
                        {
                            "name": level_name,
                            "elevation_mm": round(elevation * 304.8, 0),
                            "elevation_feet": round(elevation, 4),
                            "id": get_element_id_value(level),
                        }
                    )

                except Exception as e:
                    logger.warning("Could not process level: {}".format(str(e)))
                    continue

            # Sort by elevation
            levels_info.sort(key=lambda x: x["elevation_feet"])

            return routes.make_response(
                data={
                    "levels": levels_info,
                    "total_levels": len(levels_info),
                    "status": "success",
                }
            )

        except Exception as e:
            logger.error("Failed to list levels: {}".format(str(e)))
            return routes.make_response(
                data={"error": "Failed to list levels: {}".format(str(e))}, status=500
            )

    logger.info("Placement routes registered successfully")
