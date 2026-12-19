# -*- coding: UTF-8 -*-
"""
Interop Module for Revit MCP
Handles IFC export and external file linking/importing
"""

from utils import (
    get_element_name,
    get_element_id_value,
    suppress_warnings,
    commit_transaction,
)
from revit_mcp.paths import check_path
from pyrevit import routes, DB
import clr
import json
import os
import traceback
import logging

logger = logging.getLogger(__name__)

MM_TO_FEET = 1.0 / 304.8


def _find_view_by_name(doc, view_name):
    """Non-template view called view_name. When several views share the name
    (e.g. a floor plan and a ceiling plan of the same level) the FloorPlan wins."""
    fallback = None
    collector = DB.FilteredElementCollector(doc).OfClass(DB.View).WhereElementIsNotElementType()
    for v in collector:
        try:
            if v.IsTemplate or get_element_name(v) != view_name:
                continue
        except Exception:
            continue
        if v.ViewType == DB.ViewType.FloorPlan:
            return v
        if fallback is None:
            fallback = v
    return fallback


def _position_offset(position):
    """XYZ offset in feet from a {"x","y","z"} mm dict, or None for no move.
    Raises ValueError on non-numeric values."""
    if not position:
        return None
    offset = DB.XYZ(
        float(position.get("x", 0) or 0) * MM_TO_FEET,
        float(position.get("y", 0) or 0) * MM_TO_FEET,
        float(position.get("z", 0) or 0) * MM_TO_FEET,
    )
    if offset.IsZeroLength():
        return None
    return offset


def _move_element(doc, element_id, offset):
    """Move an element by offset, temporarily unpinning it if needed."""
    elem = doc.GetElement(element_id)
    pinned = False
    try:
        pinned = bool(elem.Pinned)
        if pinned:
            elem.Pinned = False
    except Exception:
        pinned = False
    DB.ElementTransformUtils.MoveElement(doc, element_id, offset)
    if pinned:
        elem.Pinned = True


def register_interop_routes(api):
    """Register all interop routes with the API"""

    @api.route("/export_ifc/", methods=["POST"])
    def export_ifc_handler(doc, request):
        """Export the model to IFC format."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = json.loads(request.data) if isinstance(request.data, str) else request.data

            file_path = data.get("file_path")
            if not file_path:
                return routes.make_response(
                    data={"error": "file_path is required (must end in .ifc)"},
                    status=400,
                )

            file_path, path_error = check_path(file_path, extensions=(".ifc",))
            if path_error:
                return routes.make_response(data={"error": path_error}, status=400)

            ifc_version = data.get("ifc_version", "IFC2x3")
            export_base_quantities = data.get("export_base_quantities", True)
            view_name = data.get("view_name")

            # Ensure output directory exists
            output_dir = os.path.dirname(file_path)
            file_name = os.path.basename(file_path)

            if output_dir and not os.path.exists(output_dir):
                try:
                    os.makedirs(output_dir)
                except Exception as dir_err:
                    return routes.make_response(
                        data={"error": "Cannot create output directory: {}".format(str(dir_err))},
                        status=500,
                    )

            # Set up IFC export options
            ifc_options = DB.IFCExportOptions()

            # Set IFC version
            if ifc_version == "IFC4":
                ifc_options.FileVersion = DB.IFCVersion.IFC4
            else:
                ifc_options.FileVersion = DB.IFCVersion.IFC2x3

            ifc_options.ExportBaseQuantities = export_base_quantities

            # Filter by view if specified
            if view_name:
                target_view = _find_view_by_name(doc, view_name)
                if not target_view:
                    return routes.make_response(
                        data={"error": "View '{}' not found; omit view_name to export the whole model".format(view_name)},
                        status=404,
                    )
                ifc_options.FilterViewId = target_view.Id

            t = DB.Transaction(doc, "Export IFC via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                exported = doc.Export(output_dir or ".", file_name, ifc_options)
                if not exported:
                    t.RollBack()
                    return routes.make_response(
                        data={"error": "Revit reported the IFC export did not complete; check that the IFC exporter add-in is installed"},
                        status=500,
                    )
                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)
            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

            # Get file size
            file_size_kb = 0
            try:
                if os.path.exists(file_path):
                    file_size_kb = int(os.path.getsize(file_path) / 1024)
            except Exception:
                pass

            return routes.make_response(
                data={
                    "status": "success",
                    "file_path": file_path,
                    "file_size_kb": file_size_kb,
                    "ifc_version": ifc_version,
                    "message": "Exported IFC to '{}' ({} KB)".format(file_path, file_size_kb),
                }
            )

        except Exception as e:
            logger.error("Failed to export IFC: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    @api.route("/link_file/", methods=["POST"])
    def link_file_handler(doc, request):
        """Link or import an external file."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = json.loads(request.data) if isinstance(request.data, str) else request.data

            file_path = data.get("file_path")
            if not file_path:
                return routes.make_response(
                    data={"error": "file_path is required"},
                    status=400,
                )

            file_path, path_error = check_path(file_path)
            if path_error:
                return routes.make_response(data={"error": path_error}, status=400)

            if not os.path.exists(file_path):
                return routes.make_response(
                    data={"error": "File not found at the specified path."},
                    status=500,
                )

            mode = data.get("mode", "link")
            try:
                offset = _position_offset(data.get("position"))
            except (TypeError, ValueError, AttributeError):
                return routes.make_response(
                    data={"error": "position must be an object with numeric x, y, z in mm"},
                    status=400,
                )

            file_ext = os.path.splitext(file_path)[1].lower()
            file_name = os.path.basename(file_path)
            file_type = file_ext.lstrip(".").upper()

            if file_ext == ".3dm" and not hasattr(DB, "ImportOptions3DM"):
                return routes.make_response(
                    data={"error": "Rhino (.3dm) import is not supported by this Revit version"},
                    status=400,
                )

            t = DB.Transaction(doc, "Link/Import File via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                result_id = None
                placed_id = None  # ElementId of the instance to move to `position`

                if file_ext == ".rvt":
                    # Revit link
                    model_path = DB.ModelPathUtils.ConvertUserVisiblePathToModelPath(file_path)
                    link_options = DB.RevitLinkOptions(False)  # not relative
                    link_result = DB.RevitLinkType.Create(doc, model_path, link_options)
                    if link_result and link_result.ElementId:
                        result_id = get_element_id_value(link_result.ElementId)
                        # Place instance
                        link_instance = DB.RevitLinkInstance.Create(doc, link_result.ElementId)
                        if link_instance:
                            result_id = get_element_id_value(link_instance)
                            placed_id = link_instance.Id

                elif file_ext in (".sat", ".skp", ".3dm"):
                    # 3D solid geometry: import-only (not linkable). These option
                    # types use the 3-argument Import overload, which returns the
                    # new element's ElementId.
                    active_view = doc.ActiveView
                    if file_ext == ".sat":
                        options = DB.SATImportOptions()
                    elif file_ext == ".skp":
                        options = DB.SKPImportOptions()
                    else:
                        options = DB.ImportOptions3DM()
                    new_id = doc.Import(file_path, options, active_view)
                    mode = "import"
                    if new_id and new_id != DB.ElementId.InvalidElementId:
                        result_id = get_element_id_value(new_id)
                        placed_id = new_id

                elif file_ext in (".dwg", ".dxf", ".dgn"):
                    # CAD: capture the created element via an out-param Reference.
                    active_view = doc.ActiveView
                    if file_ext == ".dgn" and hasattr(DB, "DGNImportOptions"):
                        options = DB.DGNImportOptions()
                    else:
                        options = DB.DWGImportOptions()
                    options.Placement = DB.ImportPlacement.Origin

                    idref = clr.Reference[DB.ElementId]()
                    if mode == "link":
                        doc.Link(file_path, options, active_view, idref)
                    else:
                        doc.Import(file_path, options, active_view, idref)
                        mode = "import"

                    try:
                        if idref.Value and idref.Value != DB.ElementId.InvalidElementId:
                            result_id = get_element_id_value(idref.Value)
                            placed_id = idref.Value
                    except Exception:
                        result_id = None

                else:
                    t.RollBack()
                    return routes.make_response(
                        data={"error": "Unsupported file type '{}'. Supported: DWG, DXF, DGN, SAT, SKP, 3DM, RVT".format(file_ext)},
                        status=400,
                    )

                moved = False
                if offset is not None:
                    if placed_id is None:
                        t.RollBack()
                        return routes.make_response(
                            data={"error": "File was loaded but the placed instance could not be found to move it to position; nothing was changed"},
                            status=500,
                        )
                    _move_element(doc, placed_id, offset)
                    moved = True

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)

                return routes.make_response(
                    data={
                        "status": "success",
                        "moved_to_position": moved,
                        "element_id": result_id,
                        "file_name": file_name,
                        "file_type": file_type,
                        "mode": mode,
                        "message": "{}ed file '{}'".format(
                            mode.capitalize(), file_name
                        ),
                    }
                )

            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

        except Exception as e:
            logger.error("Failed to link file: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    logger.info("Interop routes registered successfully")
