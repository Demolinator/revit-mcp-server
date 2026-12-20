# -*- coding: UTF-8 -*-
"""
Documentation Module for Revit MCP
Handles sheet creation, schedule creation, and document export
"""

from utils import get_element_name, get_element_id_value, suppress_warnings, commit_transaction
from pyrevit import routes, DB
import json
import traceback
import logging
import os
import time

logger = logging.getLogger(__name__)

# Image export resolutions Revit supports, by DPI.
_IMAGE_RESOLUTIONS = (
    (72, "DPI_72"),
    (150, "DPI_150"),
    (300, "DPI_300"),
    (600, "DPI_600"),
)


def _image_resolution(dpi):
    """The DB.ImageResolution nearest to the requested DPI."""
    try:
        dpi = float(dpi)
    except (TypeError, ValueError):
        dpi = 300.0
    nearest = min(_IMAGE_RESOLUTIONS, key=lambda item: abs(item[0] - dpi))
    return getattr(DB.ImageResolution, nearest[1]), nearest[0]


def _safe_file_name(name):
    for ch in '\\/:*?"<>| ':
        name = name.replace(ch, "_")
    return name


def _newest_export(export_dir, prefix, ext, since):
    """Newest file in export_dir named prefix*ext written at or after `since`.

    Revit decides the final file name itself (images become
    "<prefix> - <ViewType> - <ViewName>.png"), so look for what it wrote.
    """
    prefix = prefix.lower()
    ext = ext.lower()
    candidates = []
    for f in os.listdir(export_dir):
        lower = f.lower()
        if not (lower.startswith(prefix) and lower.endswith(ext)):
            continue
        path = os.path.join(export_dir, f)
        mtime = os.path.getmtime(path)
        if mtime >= since:
            candidates.append((mtime, path))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][1]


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


def register_documentation_routes(api):
    """Register all documentation routes with the API"""

    @api.route("/create_sheet/", methods=["POST"])
    def create_sheet_handler(doc, request):
        """Create a drawing sheet in Revit."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = {}
            if request and request.data:
                data = json.loads(request.data) if isinstance(request.data, str) else request.data

            sheet_number = data.get("sheet_number")
            sheet_name = data.get("sheet_name", "Unnamed Sheet")
            title_block_name = data.get("title_block_name")

            # Find title block
            title_blocks = (
                DB.FilteredElementCollector(doc)
                .OfCategory(DB.BuiltInCategory.OST_TitleBlocks)
                .OfClass(DB.FamilySymbol)
                .ToElements()
            )

            if not title_blocks or len(title_blocks) == 0:
                return routes.make_response(
                    data={"error": "No title block families found — load a title block family into the project"},
                    status=404,
                )

            target_tb = None
            if title_block_name:
                for tb in title_blocks:
                    try:
                        if get_element_name(tb) == title_block_name:
                            target_tb = tb
                            break
                    except Exception:
                        continue

            if title_block_name and not target_tb:
                return routes.make_response(data={
                    "error": "Title block '{}' not found. Available: {}".format(
                        title_block_name, ", ".join(sorted(get_element_name(tb) for tb in title_blocks)))},
                    status=404)
            if not target_tb:
                target_tb = title_blocks[0]

            # Check for duplicate sheet number
            if sheet_number:
                existing_sheets = (
                    DB.FilteredElementCollector(doc)
                    .OfClass(DB.ViewSheet)
                    .ToElements()
                )
                for sheet in existing_sheets:
                    try:
                        if sheet.SheetNumber == sheet_number:
                            return routes.make_response(
                                data={"error": "Sheet number '{}' already exists in the project".format(sheet_number)},
                                status=400,
                            )
                    except Exception:
                        continue

            t = DB.Transaction(doc, "Create Sheet via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                # Activate title block
                if not target_tb.IsActive:
                    target_tb.Activate()
                    doc.Regenerate()

                # Create the sheet
                new_sheet = DB.ViewSheet.Create(doc, target_tb.Id)

                if sheet_number:
                    new_sheet.SheetNumber = sheet_number
                if sheet_name:
                    new_sheet.Name = sheet_name

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)

                tb_name = get_element_name(target_tb)

                return routes.make_response(
                    data={
                        "status": "success",
                        "created": {
                            "id": get_element_id_value(new_sheet),
                            "sheet_number": new_sheet.SheetNumber,
                            "sheet_name": new_sheet.Name,
                            "title_block": tb_name,
                        },
                        "message": "Created sheet {} - {}".format(
                            new_sheet.SheetNumber, new_sheet.Name
                        ),
                    }
                )

            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

        except Exception as e:
            logger.error("Failed to create sheet: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    @api.route("/create_schedule/", methods=["POST"])
    def create_schedule_handler(doc, request):
        """Create a schedule view in Revit."""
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

            category_str = data.get("category")
            fields = data.get("fields")
            schedule_name = data.get("schedule_name")

            if not category_str:
                return routes.make_response(
                    data={"error": "No category provided"}, status=400
                )

            # Resolve category
            try:
                bic = getattr(DB.BuiltInCategory, category_str)
            except AttributeError:
                return routes.make_response(
                    data={"error": "Invalid category '{}' — use a valid BuiltInCategory name like OST_Walls, OST_Rooms, OST_Doors".format(category_str)},
                    status=400,
                )

            # Get ElementId for category
            cat_id = DB.ElementId(bic)

            t = DB.Transaction(doc, "Create Schedule via MCP")
            t.Start()
            suppress_warnings(t)

            try:
                # Create the schedule
                schedule = DB.ViewSchedule.CreateSchedule(doc, cat_id)

                if schedule_name:
                    schedule.Name = schedule_name
                else:
                    # Auto-generate name from category
                    cat_name = category_str.replace("OST_", "")
                    schedule.Name = "{} Schedule".format(cat_name)

                # Add fields
                sched_def = schedule.Definition
                schedulable_fields = sched_def.GetSchedulableFields()

                fields_added = []
                fields_failed = []

                if fields:
                    for field_name in fields:
                        found = False
                        for sf in schedulable_fields:
                            try:
                                if sf.GetName(doc) == field_name:
                                    sched_def.AddField(sf)
                                    fields_added.append(field_name)
                                    found = True
                                    break
                            except Exception:
                                continue

                        if not found:
                            fields_failed.append(field_name)
                else:
                    # Add first few available fields as defaults
                    count = 0
                    for sf in schedulable_fields:
                        if count >= 5:
                            break
                        try:
                            fname = sf.GetName(doc)
                            sched_def.AddField(sf)
                            fields_added.append(fname)
                            count += 1
                        except Exception:
                            continue

                # Get row count
                row_count = 0
                try:
                    table_data = schedule.GetTableData()
                    section = table_data.GetSectionData(DB.SectionType.Body)
                    row_count = section.NumberOfRows
                except Exception:
                    pass

                error = commit_transaction(t)
                if error:
                    return routes.make_response(data={"error": error}, status=500)

                # Get category display name
                cat_display = category_str.replace("OST_", "").lower()

                result = {
                    "status": "success",
                    "created": {
                        "id": get_element_id_value(schedule),
                        "name": schedule.Name,
                        "category": cat_display,
                        "fields": fields_added,
                        "row_count": row_count,
                    },
                    "message": "Created {} schedule with {} field{} and {} row{}".format(
                        cat_display,
                        len(fields_added),
                        "s" if len(fields_added) != 1 else "",
                        row_count,
                        "s" if row_count != 1 else "",
                    ),
                }

                if fields_failed:
                    # Get available field names for error context
                    available = []
                    for sf in schedulable_fields:
                        try:
                            available.append(sf.GetName(doc))
                        except Exception:
                            continue
                    result["fields_not_found"] = fields_failed
                    result["available_fields"] = sorted(available)[:30]

                return routes.make_response(data=result)

            except Exception as tx_error:
                if t.HasStarted() and not t.HasEnded():
                    t.RollBack()
                raise tx_error

        except Exception as e:
            logger.error("Failed to create schedule: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    @api.route("/export_document/", methods=["POST"])
    def export_document_handler(doc, request):
        """Export a view or sheet to file."""
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = {}
            if request and request.data:
                data = json.loads(request.data) if isinstance(request.data, str) else request.data

            view_name = data.get("view_name")
            export_format = data.get("format", "pdf")
            resolution = data.get("resolution", 300)

            supported_formats = ["pdf", "png", "jpg", "dwg"]
            if export_format.lower() not in supported_formats:
                return routes.make_response(
                    data={"error": "Format '{}' not supported — use pdf, png, jpg, or dwg".format(export_format)},
                    status=400,
                )

            # Find the view
            target_view = None
            if view_name:
                target_view = _find_view_by_name(doc, view_name)
                if not target_view:
                    return routes.make_response(
                        data={"error": "View '{}' not found in the project".format(view_name)},
                        status=404,
                    )
            else:
                target_view = doc.ActiveView

            if not target_view:
                return routes.make_response(
                    data={"error": "No view available for export"}, status=400
                )

            actual_view_name = get_element_name(target_view)

            # Determine export path
            export_dir = os.path.join(
                os.environ.get("USERPROFILE", os.environ.get("HOME", "C:\\")),
                "Documents",
                "RevitMCPExport",
            )
            if not os.path.exists(export_dir):
                os.makedirs(export_dir)

            fmt = export_format.lower()
            safe_name = _safe_file_name(actual_view_name)
            dpi_note = None

            from System.Collections.Generic import List
            view_ids = List[DB.ElementId]()
            view_ids.Add(target_view.Id)

            # No transaction: exports don't modify the model, and PDF export
            # refuses to run inside an open transaction.
            # Ignore files older than this export (allow for coarse mtimes).
            started = time.time() - 2

            if fmt == "png" or fmt == "jpg":
                # Image export
                options = DB.ImageExportOptions()
                options.ZoomType = DB.ZoomFitType.FitToPage
                image_resolution, dpi_used = _image_resolution(resolution)
                options.ImageResolution = image_resolution
                options.PixelSize = 2048
                options.ExportRange = DB.ExportRange.SetOfViews
                options.SetViewsAndSheets(view_ids)
                if str(dpi_used) != str(resolution):
                    dpi_note = "Resolution {} DPI rounded to the nearest supported value, {} DPI".format(
                        resolution, dpi_used
                    )

                if fmt == "png":
                    options.HLRandWFViewsFileType = DB.ImageFileType.PNG
                    options.ShadowViewsFileType = DB.ImageFileType.PNG
                else:
                    options.HLRandWFViewsFileType = DB.ImageFileType.JPGMedium
                    options.ShadowViewsFileType = DB.ImageFileType.JPGMedium

                options.FilePath = os.path.join(export_dir, safe_name)

                doc.ExportImage(options)
                expected_ext = ".png" if fmt == "png" else ".jpg"

            elif fmt == "pdf":
                # PDF export (Revit 2022+)
                try:
                    pdf_options = DB.PDFExportOptions()
                    pdf_options.FileName = safe_name
                    pdf_options.Combine = True

                    success = doc.Export(export_dir, view_ids, pdf_options)
                except Exception as pdf_err:
                    return routes.make_response(
                        data={
                            "error": "PDF export not available: {}. Try format 'png' as an alternative.".format(str(pdf_err)),
                        },
                        status=500,
                    )
                if not success:
                    return routes.make_response(
                        data={
                            "error": "PDF export failed — ensure Revit PDF printer is configured. Try format 'png' as an alternative.",
                        },
                        status=500,
                    )
                expected_ext = ".pdf"

            else:
                # DWG export
                try:
                    dwg_options = DB.DWGExportOptions()
                    success = doc.Export(export_dir, safe_name, view_ids, dwg_options)
                except Exception as dwg_err:
                    return routes.make_response(
                        data={"error": "DWG export failed: {}".format(str(dwg_err))},
                        status=500,
                    )
                if not success:
                    return routes.make_response(
                        data={"error": "DWG export failed: Revit reported the export did not complete"},
                        status=500,
                    )
                expected_ext = ".dwg"

            file_path = _newest_export(export_dir, safe_name, expected_ext, started)
            if not file_path:
                return routes.make_response(
                    data={
                        "error": "Export finished but no {} file starting with '{}' was written to {}".format(
                            expected_ext, safe_name, export_dir
                        )
                    },
                    status=500,
                )

            # Get file size
            file_size_kb = 0
            try:
                file_size_kb = int(os.path.getsize(file_path) / 1024)
            except Exception:
                pass

            result = {
                "status": "success",
                "exported": {
                    "view_name": actual_view_name,
                    "format": fmt,
                    "file_path": file_path,
                    "file_size_kb": file_size_kb,
                },
                "message": "Exported '{}' to {} ({} KB)".format(
                    actual_view_name, fmt.upper(), file_size_kb
                ),
            }
            if dpi_note:
                result["note"] = dpi_note
            return routes.make_response(data=result)

        except Exception as e:
            logger.error("Failed to export document: {}".format(str(e)))
            error_trace = traceback.format_exc()
            return routes.make_response(
                data={"error": str(e), "traceback": error_trace}, status=500
            )

    logger.info("Documentation routes registered successfully")
