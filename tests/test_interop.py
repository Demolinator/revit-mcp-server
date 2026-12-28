"""Offline tests for revit_mcp/interop.py route handlers."""

import importlib
import sys
import types
from unittest import mock

import pytest


def _view(name, view_id, view_type="ThreeD", is_template=False):
    return types.SimpleNamespace(Name=name, Id=view_id, ViewType=view_type, IsTemplate=is_template)


VIEWS = [
    _view("{3D}", 1),
    _view("Level 1", 2, "FloorPlan"),
    _view("Coordination", 3, is_template=True),
    _view("Project Browser", 4, "ProjectBrowser"),
]


@pytest.fixture
def export_ifc(monkeypatch):
    collector = mock.MagicMock()
    collector.OfClass.return_value = collector
    collector.WhereElementIsNotElementType.return_value = collector
    collector.ToElements.return_value = VIEWS

    fake_pyrevit = types.ModuleType("pyrevit")
    fake_pyrevit.routes = types.SimpleNamespace(
        make_response=lambda data=None, status=200: {"data": data, "status": status}
    )
    fake_pyrevit.revit = types.SimpleNamespace()
    fake_pyrevit.DB = types.SimpleNamespace(
        IFCExportOptions=lambda: types.SimpleNamespace(FilterViewId=None),
        IFCVersion=types.SimpleNamespace(IFC2x3="IFC2x3", IFC4="IFC4"),
        FilteredElementCollector=lambda _doc: collector,
        View=object,
        ViewType=types.SimpleNamespace(Internal="Internal", ProjectBrowser="ProjectBrowser"),
        Transaction=mock.MagicMock(),
    )
    fake_utils = types.ModuleType("utils")
    fake_utils.get_element_name = lambda elem: elem.Name
    fake_utils.get_element_id_value = lambda elem: elem.Id
    fake_utils.suppress_warnings = lambda _transaction: None

    monkeypatch.setitem(sys.modules, "pyrevit", fake_pyrevit)
    monkeypatch.setitem(sys.modules, "utils", fake_utils)
    monkeypatch.setitem(sys.modules, "clr", types.ModuleType("clr"))
    monkeypatch.delitem(sys.modules, "revit_mcp.interop", raising=False)
    interop = importlib.import_module("revit_mcp.interop")

    registered = {}

    class FakeAPI:
        def route(self, path, methods=None):
            return lambda fn: registered.setdefault(path, fn)

    interop.register_interop_routes(FakeAPI())
    return registered["/export_ifc/"]


@pytest.mark.parametrize("view_name", ["does not exist", "Coordination"])
def test_export_ifc_unknown_view_is_an_error(export_ifc, tmp_path, view_name):
    doc = mock.MagicMock()
    data = {"file_path": str(tmp_path / "model.ifc"), "view_name": view_name}

    resp = export_ifc(doc, types.SimpleNamespace(data=data))

    assert resp["status"] == 404
    assert resp["data"] == {
        "error": "View '{}' not found".format(view_name),
        "available_views": ["{3D}", "Level 1"],
    }
    doc.Export.assert_not_called()


@pytest.mark.parametrize("view_name,filter_id", [("Level 1", 2), (None, None)])
def test_export_ifc_filters_by_the_given_view(export_ifc, tmp_path, view_name, filter_id):
    doc = mock.MagicMock()
    data = {"file_path": str(tmp_path / "model.ifc"), "view_name": view_name}

    resp = export_ifc(doc, types.SimpleNamespace(data=data))

    assert resp["status"] == 200
    assert doc.Export.call_args.args[2].FilterViewId == filter_id
