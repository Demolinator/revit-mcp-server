# -*- coding: UTF-8 -*-
"""
MEP Module for Revit MCP
Handles duct, pipe, and MEP system creation
"""

from utils import get_element_name, get_element_id_value, make_element_id, suppress_warnings, commit_transaction
from pyrevit import routes, DB
import json
import traceback
import logging

logger = logging.getLogger(__name__)

MM_TO_FEET = 1.0 / 304.8


def _find_level(doc, level_name, z_elev):
    """Return (level, error_response_data). Unknown level_name -> error; none -> the
    level the point stands on (the highest at or below z), else the lowest."""
    levels = (
        DB.FilteredElementCollector(doc)
        .OfCategory(DB.BuiltInCategory.OST_Levels)
        .WhereElementIsNotElementType()
        .ToElements()
    )
    if level_name:
        for lv in levels:
            if get_element_name(lv) == level_name:
                return lv, None
        return None, {
            "error": "Level '{}' not found".format(level_name),
            "available_levels": [get_element_name(lv) for lv in levels],
        }
    if levels:
        below = [lv for lv in levels if lv.Elevation <= z_elev + 0.01]
        if below:
            return max(below, key=lambda lv: lv.Elevation), None
        return min(levels, key=lambda lv: lv.Elevation), None
    return None, None


def _find_system_type(system_types, system_type_name):
    """Return (system_type, error_response_data). Unknown name -> error; none -> first."""
    if system_type_name:
        for st in system_types:
            if get_element_name(st) == system_type_name:
                return st, None
        return None, {
            "error": "System type '{}' not found".format(system_type_name),
            "available_system_types": [get_element_name(st) for st in system_types],
        }
    return (system_types[0] if system_types else None), None


def _set_size(elem, bip, value_mm, label, type_label):
    """Set a size parameter (mm) via BuiltInParameter; return None or an error message."""
    param = elem.get_Parameter(bip)
    if param is None or param.IsReadOnly:
        return "{} does not apply to {}".format(label, type_label)
    param.Set(float(value_mm) * MM_TO_FEET)
    return None


def register_mep_routes(api):
    """Register all MEP routes with the API"""

    @api.route("/create_duct/", methods=["POST"])
    def create_duct_handler(doc, request):
        """Create a duct between two points."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = json.loads(request.data) if isinstance(request.data, str) else request.data

            start_point = data.get("start_point")
            end_point = data.get("end_point")
            if not start_point or not end_point:
                return routes.make_response(
                    data={"error": "start_point and end_point are required"},
                    status=400,
                )

            # Convert points
            start = DB.XYZ(
                float(start_point.get("x", 0)) * MM_TO_FEET,
                float(start_point.get("y", 0)) * MM_TO_FEET,
                float(start_point.get("z", 0)) * MM_TO_FEET,
            )
            end = DB.XYZ(
                float(end_point.get("x", 0)) * MM_TO_FEET,
                float(end_point.get("y", 0)) * MM_TO_FEET,
                float(end_point.get("z", 0)) * MM_TO_FEET,
            )

            # Find duct type
            duct_type_name = data.get("duct_type")
            duct_types = (
                DB.FilteredElementCollector(doc)
                .OfClass(DB.Mechanical.DuctType)
                .ToElements()
            )

            if not duct_types:
                return routes.make_response(
                    data={"error": "No duct types available — load a mechanical template or family first."},
                    status=500,
                )

            target_duct_type = None
            if duct_type_name:
                for dt in duct_types:
                    if get_element_name(dt) == duct_type_name:
                        target_duct_type = dt
                        break
                if not target_duct_type:
                    available = [get_element_name(dt) for dt in duct_types]
                    return routes.make_response(
                        data={
                            "error": "Duct type '{}' not found".format(duct_type_name),
                            "available_duct_types": available,
                        },
                        status=404,
                    )
            else:
                target_duct_type = duct_types[0]

            # Find mechanical system type
            system_type_name = data.get("system_type")
            mech_system_types = (
                DB.FilteredElementCollector(doc)
                .OfClass(DB.Mechanical.MechanicalSystemType)
                .ToElements()
            )

            target_system_type, not_found = _find_system_type(mech_system_types, system_type_name)
            if not_found:
                return routes.make_response(data=not_found, status=404)

            # Find level
            target_level, not_found = _find_level(doc, data.get("level_name"), start.Z)
            if not_found:
                return routes.make_response(data=not_found, status=404)

            if not target_level:
                return routes.make_response(
                    data={"error": "No levels found in the project"},
                    status=500,
                )

            t = DB.Transaction(doc, "Create Duct via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                sys_type_id = target_system_type.Id if target_system_type else DB.ElementId.InvalidElementId
                duct = DB.Mechanical.Duct.Create(
                    doc,
                    sys_type_id,
                    target_duct_type.Id,
                    target_level.Id,
                    start,
                    end,
                )

                # Set diameter or dimensions if specified
                diameter = data.get("diameter")
                width = data.get("width")
                height = data.get("height")

                type_label = "duct type '{}'".format(get_element_name(target_duct_type))
                try:
                    type_label += " ({} shape)".format(target_duct_type.Shape)
                except Exception:
                    pass
                size_error = None
                for value, bip, label in (
                    (diameter, DB.BuiltInParameter.RBS_CURVE_DIAMETER_PARAM, "diameter"),
                    (width, DB.BuiltInParameter.RBS_CURVE_WIDTH_PARAM, "width"),
                    (height, DB.BuiltInParameter.RBS_CURVE_HEIGHT_PARAM, "height"),
                ):
                    if value and not size_error:
                        size_error = _set_size(duct, bip, value, label, type_label)
                if size_error:
                    t.RollBack()
                    return routes.make_response(
                        data={"error": size_error + " — use diameter for round ducts, width/height for rectangular or oval ducts"},
                        status=400,
                    )

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)

                return routes.make_response(
                    data={
                        "status": "success",
                        "duct_id": get_element_id_value(duct),
                        "system_type": get_element_name(target_system_type) if target_system_type else "None",
                        "duct_type": get_element_name(target_duct_type),
                        "level": get_element_name(target_level),
                        "message": "Created duct on level '{}'".format(get_element_name(target_level)),
                    }
                )

            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

        except Exception as e:
            logger.error("Failed to create duct: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    @api.route("/create_pipe/", methods=["POST"])
    def create_pipe_handler(doc, request):
        """Create a pipe between two points."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = json.loads(request.data) if isinstance(request.data, str) else request.data

            start_point = data.get("start_point")
            end_point = data.get("end_point")
            if not start_point or not end_point:
                return routes.make_response(
                    data={"error": "start_point and end_point are required"},
                    status=400,
                )

            start = DB.XYZ(
                float(start_point.get("x", 0)) * MM_TO_FEET,
                float(start_point.get("y", 0)) * MM_TO_FEET,
                float(start_point.get("z", 0)) * MM_TO_FEET,
            )
            end = DB.XYZ(
                float(end_point.get("x", 0)) * MM_TO_FEET,
                float(end_point.get("y", 0)) * MM_TO_FEET,
                float(end_point.get("z", 0)) * MM_TO_FEET,
            )

            # Find pipe type
            pipe_type_name = data.get("pipe_type")
            pipe_types = (
                DB.FilteredElementCollector(doc)
                .OfClass(DB.Plumbing.PipeType)
                .ToElements()
            )

            if not pipe_types:
                return routes.make_response(
                    data={"error": "No pipe types available — load a plumbing template or family first."},
                    status=500,
                )

            target_pipe_type = None
            if pipe_type_name:
                for pt in pipe_types:
                    if get_element_name(pt) == pipe_type_name:
                        target_pipe_type = pt
                        break
                if not target_pipe_type:
                    available = [get_element_name(pt) for pt in pipe_types]
                    return routes.make_response(
                        data={
                            "error": "Pipe type '{}' not found".format(pipe_type_name),
                            "available_pipe_types": available,
                        },
                        status=404,
                    )
            else:
                target_pipe_type = pipe_types[0]

            # Find piping system type
            system_type_name = data.get("system_type")
            piping_system_types = (
                DB.FilteredElementCollector(doc)
                .OfClass(DB.Plumbing.PipingSystemType)
                .ToElements()
            )

            target_system_type, not_found = _find_system_type(piping_system_types, system_type_name)
            if not_found:
                return routes.make_response(data=not_found, status=404)

            # Find level
            target_level, not_found = _find_level(doc, data.get("level_name"), start.Z)
            if not_found:
                return routes.make_response(data=not_found, status=404)

            if not target_level:
                return routes.make_response(
                    data={"error": "No levels found in the project"},
                    status=500,
                )

            t = DB.Transaction(doc, "Create Pipe via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                sys_type_id = target_system_type.Id if target_system_type else DB.ElementId.InvalidElementId
                pipe = DB.Plumbing.Pipe.Create(
                    doc,
                    sys_type_id,
                    target_pipe_type.Id,
                    target_level.Id,
                    start,
                    end,
                )

                # Set diameter if specified
                diameter = data.get("diameter")
                if diameter:
                    size_error = _set_size(
                        pipe, DB.BuiltInParameter.RBS_PIPE_DIAMETER_PARAM, diameter, "diameter",
                        "pipe type '{}'".format(get_element_name(target_pipe_type)),
                    )
                    if size_error:
                        t.RollBack()
                        return routes.make_response(data={"error": size_error}, status=400)

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)

                return routes.make_response(
                    data={
                        "status": "success",
                        "pipe_id": get_element_id_value(pipe),
                        "system_type": get_element_name(target_system_type) if target_system_type else "None",
                        "pipe_type": get_element_name(target_pipe_type),
                        "level": get_element_name(target_level),
                        "message": "Created pipe on level '{}'".format(get_element_name(target_level)),
                    }
                )

            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

        except Exception as e:
            logger.error("Failed to create pipe: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    @api.route("/create_mep_system/", methods=["POST"])
    def create_mep_system_handler(doc, request):
        """Create a mechanical or piping system."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = json.loads(request.data) if isinstance(request.data, str) else request.data

            system_type = data.get("system_type")
            system_name = data.get("system_name")

            if not system_type:
                return routes.make_response(
                    data={"error": "system_type is required (mechanical or piping)"},
                    status=400,
                )
            if not system_name:
                return routes.make_response(
                    data={"error": "system_name is required"},
                    status=400,
                )
            if system_type not in ("mechanical", "piping"):
                return routes.make_response(
                    data={"error": "system_type must be 'mechanical' or 'piping'"},
                    status=400,
                )

            # Collect element IDs if provided
            element_ids = data.get("element_ids", [])

            if element_ids:
                # Get connectors from the specified elements
                for eid in element_ids:
                    elem_id = make_element_id(eid)
                    elem = doc.GetElement(elem_id)
                    if not elem:
                        return routes.make_response(
                            data={"error": "Element {} not found".format(eid)},
                            status=404,
                        )

            t = DB.Transaction(doc, "Create MEP System via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                new_system = None

                if not element_ids:
                    t.RollBack()
                    return routes.make_response(
                        data={
                            "error": "element_ids is required. Provide IDs of ducts/pipes to group into a system.",
                            "hint": "Create ducts or pipes first, then group them.",
                        },
                        status=400,
                    )

                # Find existing MEP systems from the provided elements
                existing_systems = set()
                for eid in element_ids:
                    elem = doc.GetElement(make_element_id(eid))
                    if not elem:
                        continue
                    # Check connectors for existing system assignments
                    conn_mgr = None
                    if hasattr(elem, "ConnectorManager"):
                        conn_mgr = elem.ConnectorManager
                    elif hasattr(elem, "MEPModel") and elem.MEPModel:
                        conn_mgr = elem.MEPModel.ConnectorManager
                    if conn_mgr:
                        for c in conn_mgr.Connectors:
                            if hasattr(c, "MEPSystem") and c.MEPSystem:
                                existing_systems.add(get_element_id_value(c.MEPSystem))

                renamed_existing = False
                if existing_systems:
                    # The elements already belong to a system: rename it
                    # rather than creating a new one.
                    sys_id = list(existing_systems)[0]
                    new_system = doc.GetElement(make_element_id(sys_id))
                    renamed_existing = new_system is not None
                else:
                    # Try to create a new system with unused connectors
                    first_connector = None
                    unused_connectors = DB.ConnectorSet()
                    for eid in element_ids:
                        elem = doc.GetElement(make_element_id(eid))
                        if not elem:
                            continue
                        conn_mgr = None
                        if hasattr(elem, "ConnectorManager"):
                            conn_mgr = elem.ConnectorManager
                        elif hasattr(elem, "MEPModel") and elem.MEPModel:
                            conn_mgr = elem.MEPModel.ConnectorManager
                        if conn_mgr:
                            for c in conn_mgr.Connectors:
                                if not hasattr(c, "MEPSystem") or not c.MEPSystem:
                                    unused_connectors.Insert(c)
                                    if not first_connector:
                                        first_connector = c

                    if first_connector:
                        if system_type == "mechanical":
                            duct_enum = DB.Mechanical.DuctSystemType.SupplyAir
                            new_system = doc.Create.NewMechanicalSystem(
                                first_connector, unused_connectors, duct_enum
                            )
                        elif system_type == "piping":
                            pipe_enum = DB.Plumbing.PipeSystemType.DomesticHotWater
                            new_system = doc.Create.NewPipingSystem(
                                first_connector, unused_connectors, pipe_enum
                            )
                    else:
                        t.RollBack()
                        return routes.make_response(
                            data={
                                "error": "None of the elements has a free MEP connector. Ducts, pipes, "
                                         "air terminals, mechanical equipment and fixtures have "
                                         "connectors (walls and floors do not); connectors already in "
                                         "a system cannot be reused.",
                            },
                            status=400,
                        )

                # Set system name
                if new_system:
                    name_param = new_system.get_Parameter(
                        DB.BuiltInParameter.RBS_SYSTEM_NAME_PARAM
                    ) or new_system.LookupParameter("System Name")
                    if not name_param or name_param.IsReadOnly:
                        t.RollBack()
                        return routes.make_response(
                            data={"error": "Could not set the name of system {} (System Name parameter missing or read-only)".format(
                                get_element_id_value(new_system))},
                            status=500,
                        )
                    name_param.Set(system_name)

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)

                if new_system:
                    if renamed_existing:
                        message = "Renamed existing {} system {} to '{}' (the elements were already in a system; no new system was created)".format(
                            system_type, get_element_id_value(new_system), system_name)
                    else:
                        message = "Created {} system '{}'".format(system_type, system_name)
                    return routes.make_response(
                        data={
                            "status": "success",
                            "system_id": get_element_id_value(new_system),
                            "system_name": system_name,
                            "system_type": system_type,
                            "element_count": len(element_ids),
                            "renamed_existing": renamed_existing,
                            "message": message,
                        }
                    )
                else:
                    return routes.make_response(
                        data={"error": "Failed to create {} system".format(system_type)},
                        status=500,
                    )

            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

        except Exception as e:
            logger.error("Failed to create MEP system: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    logger.info("MEP routes registered successfully")
