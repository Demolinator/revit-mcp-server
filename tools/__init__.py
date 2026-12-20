# -*- coding: utf-8 -*-
"""MCP tool modules.

Each module in this package defines ``register_<name>_tools(mcp, ...)`` and
pairs with a route module in ``revit_mcp/``. To add a module, create it and
append one row to ``_MODULES``.
"""

from importlib import import_module

# (module, registration function, HTTP helpers it takes after `mcp`)
_ALL = ("get", "post", "image")
_MODULES = (
    ("status_tools", "register_status_tools", ("get",)),
    ("view_tools", "register_view_tools", _ALL),
    ("family_tools", "register_family_tools", ("get", "post")),
    ("model_tools", "register_model_tools", ("get",)),
    ("colors_tools", "register_colors_tools", ("get", "post")),
    ("code_execution_tools", "register_code_execution_tools", _ALL),
    ("building_tools", "register_building_tools", _ALL),
    ("editing_tools", "register_editing_tools", _ALL),
    ("structure_tools", "register_structure_tools", _ALL),
    ("annotation_tools", "register_annotation_tools", _ALL),
    ("analysis_tools", "register_analysis_tools", _ALL),
    ("documentation_tools", "register_documentation_tools", _ALL),
    ("room_tools", "register_room_tools", _ALL),
    ("view_management_tools", "register_view_management_tools", _ALL),
    ("tag_tools", "register_tag_tools", _ALL),
    ("transform_tools", "register_transform_tools", _ALL),
    ("mep_tools", "register_mep_tools", _ALL),
    ("parameter_tools", "register_parameter_tools", _ALL),
    ("interop_tools", "register_interop_tools", _ALL),
    ("detail_tools", "register_detail_tools", _ALL),
    ("clash_tools", "register_clash_tools", _ALL),
    ("document_tools", "register_document_tools", _ALL),
    ("context_tools", "register_context_tools", ("get",)),
)


def register_tools(mcp_server, revit_get, revit_post, revit_image):
    """Register every tool module with ``mcp_server``."""
    helpers = {"get": revit_get, "post": revit_post, "image": revit_image}
    for module_name, func_name, needs in _MODULES:
        register = getattr(import_module("." + module_name, __name__), func_name)
        register(mcp_server, *(helpers[n] for n in needs))
    compact_schemas(mcp_server)


def _strip_titles(schema):
    """Drop pydantic's generated "title" keywords: they repeat the property name.

    Only schema-level titles go; a property that is itself called "title"
    stays, since its name is a key of "properties", not a keyword.
    """
    if isinstance(schema, dict):
        if isinstance(schema.get("title"), str):
            del schema["title"]
        for key, value in schema.items():
            if key in ("properties", "$defs"):
                for sub in value.values():
                    _strip_titles(sub)
            else:
                _strip_titles(value)
    elif isinstance(schema, list):
        for item in schema:
            _strip_titles(item)


def _compact_optionals(schema):
    """{"anyOf": [{"type": "string"}, {"type": "null"}], "default": null}
    -> {"type": ["string", "null"]}: same meaning, a third of the size.
    A missing optional argument already means None, so "default": null goes too.
    """
    if isinstance(schema, dict):
        options = schema.get("anyOf")
        if (isinstance(options, list) and len(options) == 2 and {"type": "null"} in options):
            other = options[0] if options[1] == {"type": "null"} else options[1]
            if set(other) == {"type"} and isinstance(other["type"], str):
                del schema["anyOf"]
                schema["type"] = [other["type"], "null"]
        if "default" in schema and schema["default"] is None:
            del schema["default"]
        for value in schema.values():
            _compact_optionals(value)
    elif isinstance(schema, list):
        for item in schema:
            _compact_optionals(item)


def compact_schemas(mcp_server):
    """Shrink every tool's input schema in place. Every client request carries
    the full tool list, so this saves tokens on every turn."""
    for tool in mcp_server._tool_manager.list_tools():
        _strip_titles(tool.parameters)
        _compact_optionals(tool.parameters)
