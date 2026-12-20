# -*- coding: UTF-8 -*-
"""Validation for file paths that tools read from or write to.

Every route that takes a ``file_path`` passes it through ``check_path`` first:

* only absolute local paths (``C:\\...``) are accepted;
* UNC / network paths (``\\\\host\\share``, ``//host``, ``\\\\?\\``) are refused,
  because opening one makes Windows send the user's NTLM hash to that host;
* if ``REVIT_MCP_ALLOWED_DIRS`` is set (``;``-separated folders), the path must
  be inside one of them.

Pure Python (``ntpath``) so it behaves the same under IronPython in Revit and
CPython on any OS in tests. IronPython 2.7 compatible.
"""

import ntpath
import os
import re

ALLOWED_DIRS_ENV = "REVIT_MCP_ALLOWED_DIRS"
_DRIVE_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")


def allowed_dirs():
    raw = os.environ.get(ALLOWED_DIRS_ENV, "")
    return [ntpath.normpath(d.strip()) for d in raw.split(";") if d.strip()]


def _inside(path, folder):
    path = path.lower()
    folder = folder.lower().rstrip("\\") + "\\"
    return path.startswith(folder)


def check_path(path, extensions=None, allowed=None):
    """Return ``(normalized_path, None)`` or ``(None, error_message)``.

    ``extensions``: optional tuple of lowercase extensions such as (".ifc",).
    ``allowed``: folders to restrict to; defaults to REVIT_MCP_ALLOWED_DIRS.
    """
    if not path or not isinstance(path, basestring_types()):
        return None, "file_path must be a non-empty string"
    raw = path.strip()
    if raw.startswith("\\\\") or raw.startswith("//"):
        return None, ("Network (UNC) paths are not allowed: {}. Copy the file to a "
                      "local drive first.".format(raw))
    if not _DRIVE_ABSOLUTE.match(raw):
        return None, ("file_path must be an absolute local path such as "
                      "C:\\Models\\file.rvt, got: {}".format(raw))

    normalized = ntpath.normpath(raw)
    if extensions and not normalized.lower().endswith(tuple(extensions)):
        return None, "file_path must end in {}".format(" or ".join(extensions))

    folders = allowed_dirs() if allowed is None else allowed
    if folders and not any(_inside(normalized, f) for f in folders):
        return None, ("file_path is outside the folders allowed by {}: {}".format(
            ALLOWED_DIRS_ENV, "; ".join(folders)))
    return normalized, None


def basestring_types():
    """``basestring`` under IronPython 2.7, ``str`` under CPython 3."""
    try:
        return (basestring,)  # noqa: F821 (Python 2 builtin)
    except NameError:
        return (str,)
