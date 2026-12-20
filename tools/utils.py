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
           "ToolError", "format_response", "post_batch", "report_progress"]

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


def _prune(value):
    """Drop None and "" values from dicts (recursively): they carry no
    information and cost the client tokens. 0, False and [] are kept."""
    if isinstance(value, dict):
        return {k: _prune(v) for k, v in value.items() if v is not None and v != ""}
    if isinstance(value, (list, tuple)):
        return [_prune(v) for v in value]
    return value


def _to_text(value):
    """Render a payload value: minimal JSON for containers, str otherwise."""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(_prune(value), ensure_ascii=False, default=str, separators=(",", ":"))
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
    errors = payload.get("errors")
    if not payload.get("error") and isinstance(errors, list) and errors:
        # a batch that did nothing: lead with why, not with "Created 0 ..."
        head = "nothing was done. " + "; ".join(str(e) for e in errors[:10])
        payload = {k: v for k, v in payload.items()
                   if k not in ("errors", "message", "count") and v not in ([], {})}
    else:
        head = payload.get("error") or payload.get("message") or "Revit reported a failure"
    lines = ["Error: {}".format(head)]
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


async def report_progress(ctx, done, total):
    """Report progress when the client asked for it; never fail a tool over it."""
    if ctx is None:
        return
    try:
        await ctx.report_progress(done, total)
    except ValueError:  # called outside an MCP request (scripts, tests)
        pass


async def post_batch(revit_post, path, items, ctx, noun, result_keys):
    """POST one payload per item to a single-item route and summarise.

    items: (label, payload) pairs. Each is sent on its own, so one bad item is
    reported without stopping the rest; a transport error (Revit unreachable,
    token refused) stops the batch, since every later call would fail too.
    Raises ToolError when nothing succeeded.
    """
    done, errors = [], []
    total = len(items)
    for index, (label, payload) in enumerate(items):
        result = await revit_post(path, payload, ctx)
        if not isinstance(result, dict):
            raise ToolError("{}\nStopped after {} of {} {}.".format(result, len(done), total, noun))
        if _is_failure(result):
            errors.append("#{} {}: {}".format(index, label, result.get("error") or result.get("message")))
        else:
            row = {"index": index}
            row.update({k: result.get(k) for k in result_keys})
            done.append(row)
        await report_progress(ctx, index + 1, total)
    if not done:
        raise ToolError("Error: none of the {} {} succeeded.\n{}".format(total, noun, "\n".join(errors[:20])))
    summary = {"status": "success", "message": "{} of {} {} done".format(len(done), total, noun),
               "done": done}
    if errors:
        summary["errors"] = errors
    return format_response(summary)
