# -*- coding: utf-8 -*-
"""Shared helpers for tool modules.

Tool modules import ``Context`` and ``format_response`` from here so they all
share one way of turning route results into text for the model.

Failures raise ``ToolError``: FastMCP then returns the result with
``isError=True``, so clients and agent loops can tell a failed call from a
successful one instead of having to parse "Error:" out of the text.
"""

import json

from mcp.server.fastmcp import Context  # re-exported for tool modules
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

__all__ = ["Context", "ADDITIVE", "DESTRUCTIVE", "LONG_TIMEOUT", "MODIFYING", "READ_ONLY",
           "ToolError", "format_response"]

# Tool annotations (MCP clients use them to decide when to ask the user):
# READ_ONLY   reads the model, changes nothing
# ADDITIVE    creates new elements; nothing existing is changed
# MODIFYING   changes existing elements or view state, can be undone in Revit
# DESTRUCTIVE deletes elements, overwrites files, or runs arbitrary code
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
ADDITIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
MODIFYING = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)

# Seconds to wait for slow routes (exports, clash checks, saves, family loads).
LONG_TIMEOUT = 600.0

# Results longer than this are cut, with a note telling the model how to narrow
# the request, so one call can't flood the model's context.
MAX_RESULT_CHARS = 60000

# Keys that describe the envelope rather than the payload.
_ENVELOPE_KEYS = ("status", "health", "success")
_FAILURE_STATUSES = ("error", "failed", "failure", "exception")


def _to_text(value):
    """Render a payload value: compact JSON for containers, str otherwise."""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str, separators=(", ", ": "))
    return str(value)


def _limit(text):
    if len(text) <= MAX_RESULT_CHARS:
        return text
    return text[:MAX_RESULT_CHARS] + (
        "\n... [truncated: {} more characters. Narrow the request, e.g. with a "
        "category, limit or name filter.]".format(len(text) - MAX_RESULT_CHARS))


def _is_failure(payload):
    status = str(payload.get("status", "")).lower()
    if payload.get("error") or status in _FAILURE_STATUSES:
        return True
    # A batch where every item failed: nothing created, only errors.
    return bool(payload.get("errors")) and payload.get("count") == 0


def _describe_failure(payload):
    lines = ["Error: {}".format(payload.get("error") or payload.get("message")
                                or "Revit reported a failure")]
    if payload.get("details"):
        lines.append("Details: {}".format(_to_text(payload["details"])))
    extra = {k: v for k, v in payload.items()
             if k not in ("error", "details", "traceback") + _ENVELOPE_KEYS}
    if extra:
        lines.append("Context: {}".format(_to_text(extra)))
    if payload.get("traceback"):
        lines.append("Traceback:\n{}".format(payload["traceback"]))
    return "\n".join(lines)


def _describe_status(payload):
    lines = ["Revit MCP status: {} ({})".format(payload.get("status"), payload.get("health", "unknown"))]
    for key in sorted(k for k in payload if k not in ("status", "health")):
        lines.append("  {}: {}".format(key, payload[key]))
    return "\n".join(lines)


def format_response(response):
    """Turn a route result into text for the model, raising ToolError on failure.

    * strings come from the HTTP client and are always transport errors: raised
    * failures (an ``error`` key, a failure ``status``, or a batch with only
      errors) raise ToolError with an ``Error:`` block, so the result is marked
      ``isError``
    * code-execution results return their captured ``output``
    * health checks (``status == "active"``) get a short status summary
    * anything else returns its ``message`` followed by the remaining data as
      JSON, so IDs and values created by a tool are never dropped

    Long results are cut at MAX_RESULT_CHARS with a note.
    """
    if not isinstance(response, dict):
        raise ToolError(str(response))
    if _is_failure(response):
        raise ToolError(_limit(_describe_failure(response)))
    if "output" in response:
        return _limit(str(response["output"]))
    if str(response.get("status", "")).lower() == "active":
        return _describe_status(response)

    message = response.get("message")
    data = {k: v for k, v in response.items() if k not in _ENVELOPE_KEYS + ("message",)}
    if not data:
        return message or "Done."
    if not message and list(data) in (["result"], ["data"]):
        return _limit(_to_text(next(iter(data.values()))))  # generic wrapper key adds nothing
    body = _to_text(data)
    return _limit("{}\n{}".format(message, body) if message else body)
