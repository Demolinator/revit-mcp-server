# Code & security review — December 2026

Reviewed at commit `1111179` (master, after PR #55). Scope: `main.py`, `tools/`,
`startup.py`, `revit_mcp/`, tests and CI. Findings come from reading the code
and pyRevit's Routes server source; nothing was run against a live Revit.

## Architecture

```
AI client ──stdio/HTTP──> FastMCP server (main.py, tools/*) ──HTTP :48884──> pyRevit Routes (revit_mcp/*) ──> Revit API
```

About 10.6k lines of Python: 22 route modules inside Revit, each with a matching
tool module in the MCP server.

## Grades

| Area | Grade | Notes |
|---|---|---|
| Architecture | **8/10** | The two sides are cleanly split. Each route module registers on its own, so one failure stays local (`startup.py`). One shared async HTTP client that never raises and returns readable hints. |
| Code quality | **7/10** | Clear and well commented, and it keeps to IronPython 2.7 rules. A few very long modules (`colors.py` is about 1,250 lines) and error handling repeated in many places. |
| Reliability | **7/10** | Transactions roll back on failure, and the failure handler keeps Revit dialogs from freezing the server. But `_FailureSwallower` deletes *every* warning without telling anyone, so the AI never learns about real model problems such as overlapping walls. |
| Testing / CI | **6.5/10** | Strong CI: actions pinned to exact commits, a locked dependency file, a tool-contract test, an IronPython 2.7 syntax check and ruff. But only about 40 offline tests, and the route handlers themselves are untested. |
| Docs | **8/10** | A good README, and `SECURITY.md` is honest about the risks. |
| **Security** | **3/10** | See below. |

**Overall: about 6/10.** The engineering is good, but the security model amounts
to "localhost is trusted," and for this tool that isn't enough.

## Security findings

1. **Revit runs any code it is sent, with no login.** `/revit_mcp/execute_code/`
   runs IronPython with full built-ins, and pyRevit Routes checks no credentials.
   pyRevit only parses the body as JSON when it is `application/json`; otherwise
   the raw string reaches the handler, and the handler parses it itself. So a web
   page can send a `text/plain` POST, which browsers send without asking the
   server first. Result: any web page open in a browser on that machine, and any
   local process, can run code in Revit.
2. **The HTTP transports have no protection against browsers.** `mcp<1.10` has
   no `Host`/`Origin` checking (DNS rebinding), and `--http`, `--sse` and
   `--combined` have no login.
3. **File-path tools trust any path.**
   - `save_document` can overwrite any file.
   - `export_ifc` creates folders and writes files anywhere.
   - `link_file` and `load_family` accept network share paths
     (`\\host\share\x`), which makes Windows send the user's hashed network
     login (NTLM) to that host.
4. **Smaller issues.**
   - The code runner replaces `sys.stdout` without `finally`, and a
     `SystemExit` (or other `BaseException`) leaves it replaced and the
     transaction open.
   - Responses echo the full code that was run or attempted.
   - No tool carries the MCP labels (`destructiveHint` / `readOnlyHint`) that
     let clients ask the user before destructive calls.

## Fixes that change the most

1. **Pair the MCP server and the Revit routes with a shared secret.**
   - The extension creates a random token in `%APPDATA%\revit-mcp\token`; the MCP
     server sends it as `X-Revit-MCP-Token`.
   - Every route except `/status/` checks it in constant time and rejects any
     request that carries an `Origin` header.
   - Because the header is custom, browsers must ask the server's permission
     first, which pyRevit never grants. That closes finding 1.
2. **Make running code opt-in and limit file paths.**
   - `execute_revit_code` refuses to run unless `REVIT_MCP_ALLOW_CODE=1`.
   - Destructive tools carry MCP annotations so clients ask before running them.
   - Output capture moves to `try/finally`, and responses stop echoing the code.
   - Every path parameter is checked by one shared helper: no network share
     paths, absolute paths only, and an optional `REVIT_MCP_ALLOWED_DIRS`
     allowlist.
3. **Harden the HTTP transports.**
   - All HTTP modes are served through one app with `Host`/`Origin` checking
     (localhost by default).
   - `Authorization: Bearer $MCP_AUTH_TOKEN` is required whenever the server
     binds beyond loopback (and optional otherwise).
   - Upgrading the MCP SDK past 1.10 (blocked on #13) can later replace the
     hand-written Host/Origin check with the SDK's own.

## Implementation status (branch `security/hardening`)

| Fix | Status | Where |
|---|---|---|
| 1. Shared token for the Revit routes, browser `Origin` refused | Done | `revit_mcp/auth.py`, `startup.py`, `main.py` (`RevitClient` sends the token and re-reads it after a 401) |
| 2a. `execute_revit_code` opt-in (`REVIT_MCP_ALLOW_CODE=1`) | Done | `tools/code_execution_tools.py` |
| 2b. Destructive-tool annotations | Done | `tools/utils.py` (`DESTRUCTIVE`), editing / document / interop / family tools |
| 2c. Output capture in `try/finally`, catching `BaseException`, no code echo | Done | `revit_mcp/code_execution.py` |
| 2d. Path validation (no UNC paths, absolute local paths only, optional allowlist), no overwrite by default | Done | `revit_mcp/paths.py`, `document.py`, `interop.py`, `placement.py` |
| 3a. Host / Origin / bearer guard on every HTTP transport, refusal to start when exposed without a token | Done | `http_guard.py`, `main.py` |
| 3b. Upgrade MCP SDK past 1.10 and use its own transport security | Not started (blocked on #13) | — |

Tests: `tests/test_security.py` (46 new tests); the suite went from 42 to 88
passing. The IronPython 2.7 check (vermin) and ruff pass.

**Simulator check (no Revit needed).** `sim/` runs the real MCP server,
`startup.py`, `auth.py` and `paths.py` against a stand-in for pyRevit Routes, with
a live 3D viewer (see `sim/README.md`). Result: 20/20 security checks pass when
secured; in `--insecure` mode (routes like master) the four token checks fail.

The simulator found a real bug that the unit tests missed. The auth guard
called `make_response(status, data)`, but pyRevit's signature is
`make_response(data, status=...)`, so every refused request would have crashed
instead of returning 401/403. It is fixed, and the unit test now uses pyRevit's
signature.

**Still needs a live check in Revit.** Reload pyRevit, confirm the token file
appears, confirm tools work through the MCP server, and confirm a request
without the header (for example
`curl -X POST http://localhost:48884/revit_mcp/execute_code/ -d "{}"`)
gets 401.

**Breaking changes for users:**
- `execute_revit_code` is off until `REVIT_MCP_ALLOW_CODE=1` is set.
- `save_document` defaults to `overwrite=false`.
- If Revit runs on a different machine from the MCP server, copy that
  machine's token into `REVIT_MCP_TOKEN`.
- Network (UNC) paths are refused.

## Round 2: full code review (correctness and MCP quality)

Three reviewers covered the whole codebase: Revit routes (two halves) and the
MCP server. Each finding was checked on both the tool side and the route side.
About 35 verified issues; the MCP server was graded **5.5/10** from the AI
client's point of view.

### Fixed on this branch

**Everything (systemic)**
- Rolled-back transactions were reported as success. A Revit error at commit
  time rolls the change back without raising, so tools returned element IDs
  that didn't exist. Now `commit_transaction()` is used at every commit
  (~30 sites), and the reason is returned.
- Failures came back with `isError=false`. Now `format_response` raises
  `ToolError`. A batch where every item failed is also an error.
- Any 404 was reported as "route missing, reinstall the extension", hiding
  messages like "view not found" and their `available_*` lists. Now JSON 404s
  pass through.

**MCP server**
- All 48 tools annotated as `READ_ONLY`, `ADDITIVE`, `MODIFYING` or
  `DESTRUCTIVE`.
- 10-minute timeout for slow tools (exports, clash, save, load, link), and the
  timeout message warns against retrying blindly.
- Typed schemas for walls/beams, floors/roofs/ceilings, levels, grids and room
  locations: mm points and allowed values.
- Compact JSON, a 60k-character cap with a hint, and paging for
  `get_current_view_elements`.
- `get_revit_status` now verifies the token.
- Token files with a BOM are read correctly. The bearer scheme is
  case-insensitive. A trailing-dot host is accepted. Websockets are refused.

**Units and data**
- Double parameters were written in feet. They now convert from mm / m² / m³ /
  degrees.
- `get_current_view_elements` and `model_info` returned feet and square feet;
  they now return mm and m², with the unit in the key.
- `model_info` warning counts were always 0.

**Wrong results**
- Ceilings were created as floors.
- `create_room` without a location made an unplaced room.
- Room separation lines ignored `level_name`.
- Mirror used a 45° plane.
- Deleting a wall together with its door failed; moves and copies acted
  element by element.
- `list_families` ignored `contains` and `limit`.
- Doors and windows were hosted on a wall at any distance.

**Silent fallbacks** (a wrong name used another item without saying so)
- Framing type and level, MEP system and level, and ignored duct sizes.
- `create_mep_system` wrote the name into Comments.

**Broken annotation tools**
- `create_dimensions` had no valid references for walls, and ignored
  `dimension_type`.
- `tag_walls` ignored the tag type and duplicated tags on 2023+.
- Rooms couldn't be tagged.

**Views and exports**
- Section views had a left-handed transform, so `CreateSection` failed.
  Elevation markers were created at scale 1.
- Image export treated DPI as pixel width and returned a path that didn't
  exist. Exports also ran inside a transaction.
- Views were looked up by name only, so a ceiling plan could be picked instead
  of the floor plan.

**Link and IFC**
- `link_file` ignored `position` and used the wrong import overloads.
- `export_ifc` exported the whole model when the view wasn't found.

**Large models**
- The clash check had no quick pre-filter and no work cap, so it could hang
  Revit.
- Colour splash overrode elements in every view of the same type.

All of these pass the offline tests (96), the IronPython 2.7 check and the
simulator demo. **They change Revit-API code that can only be proven in
Revit.** The fix notes list what most needs a live check: ceiling creation,
dimension references, room tags, link moves, 3DM import, and image/PDF export
paths.

### Not done yet (see round 3 for what has since been done)
- Upgrade the MCP SDK past 1.10 (issue #13) for structured output and the SDK's
  own transport security.
- Merge overlapping tools (`modify_element`/`set_parameter`,
  `tag_walls`/`tag_elements`, beam via `create_line_based_element` vs
  `create_structural_framing`).


## Round 3: building real architecture through the MCP

To test the server the way a user would, I asked it, through the simulator,
for three demanding buildings: an English Gothic cathedral after Salisbury, the
Royal Crescent in Bath, and Topkapi Palace. Proportions came from published
figures (Salisbury: 135 m long, 71 m nave, 123 m spire; Royal Crescent: 30
houses, about 150 m across, 114 Ionic columns; Topkapi: Gate of Salutation's
octagonal towers, colonnaded courts, domed kitchens and Council Hall). I
looked at every render and fixed what the attempt exposed.

### What building them exposed
- **No curves at all.** Walls, floors and roofs only took straight segments,
  so no apse, round tower or crescent was possible, although Revit's API has
  `Arc.Create`. Walls and beams now take `mid_point`, and boundary segments
  take `mid`. A circle is two arcs, and a semicircle is an arc plus a line.
- **Roofs were always flat and ignored `offset`.** Roofs now take a `slope` in
  degrees (hip roof), with gable ends marked `defines_slope: false`. Steep
  slopes on small footprints make spires and cones, and `offset` is applied.
- **One family per call.** 114 columns meant 114 round trips. The new
  `place_families` tool places up to 500 instances, reports progress and
  partial failures, and stops early if Revit becomes unreachable. The whole
  site went from 596 tool calls to 78.
- **Open boundaries reached Revit**, which fails on them with a geometry error
  that says nothing useful. Boundaries are now checked to be closed before
  sending, and the error names the segment that doesn't join up.
- **The rest of the dict arguments are now typed:** points, vectors, mirror
  plane, section box, framing, separation lines, tag offset and parameter
  values.
- **Clients got no orientation.** The server now sends instructions on
  connect: units, build order, curves and roofs, exact names, retry safety and
  destructive tools. It also has four resources (`revit://model/info`,
  `revit://levels`, `revit://families`, `revit://views`) and two prompts
  (`design-building`, `audit-model`).
- **Progress reporting** crashed when a tool ran outside a request. It is now
  best-effort (found by the new tests).

**Simulator and viewer:**
- Arcs are drawn as true curved walls, sloped roofs as hips, gables, spires and
  cones, and columns and domes as real shapes.
- Labels keep their size at any scale, and plan annotation scales with the
  site.
- The camera follows the model while it is built.

Tests: 96 -> 110. Simulator: the security demo is still 20/20, and the
showcase completes all 78 calls with no errors.

**Needs a live Revit check:**
- `Arc.Create` walls and arc footprints.
- `FootPrintRoof.set_SlopeAngle`: the code passes rise/run, assumed from the
  API docs.
- `ROOF_LEVEL_OFFSET_PARAM`.

### Grade after round 3
The MCP server side goes from 5.5 to about 8/10:
- typed and validated inputs, with errors flagged as errors;
- annotations, instructions, resources and prompts;
- batching, curves, and long timeouts.

What would take it further:
- the SDK upgrade, for structured output and the SDK's own transport security;
- merging overlapping tools;
- and a live-Revit test pass, to confirm the Revit-side code.

## Round 4: every tool tested, cost and speed, furnished interiors

### Every tool runs, end to end
- The simulator now implements all of the server's routes, 33 more than
  before.
- `tests/test_every_tool.py` drives all 50 tools through a real MCP client
  session and `RevitClient`, against the simulator, with the real token.
- It checks about 70 failure cases, each of which must come back as a
  `ToolError` with a usable message.
- A final test fails if any registered tool was never called.

Bugs it found, all fixed in `revit_mcp/` and mirrored in the simulator:

- **Reported success when nothing happened:**
  - `tag_elements` when no element was tagged.
  - `modify_element` when every parameter failed.
  - A zero-length beam, which was dropped with only a log line.
- **Silent fallbacks to a different name:**
  - Unknown title block, wall tag type or tag type.
  - Unknown line style, which was ignored.
  - All of these now return 404 and list the available names.
- **Wrong units:** `modify_element`'s `old_value` and `selected_elements`
  reported feet. Both now use the tool units (mm, m², m³).
- **Unknown inputs:**
  - `material_quantities` skipped unknown categories; it now returns 400.
  - `color_splash` put everything in one "None" group when no element has the
    parameter; it now returns 404 and lists the parameters.
- **Misleading or wrong behaviour:**
  - `create_mep_system` gave a misleading message for walls; it now explains
    connectors.
  - Ducts and pipes went to the nearest level, even one above them; they now
    go to the level they stand on.
  - `current_view_elements` left out the level of walls and floors.
  - `get_view` could return another export's image; file names are now unique
    per call.
  - `get_revit_view` dropped the `available_views` hint.
  - `get_element_properties` ignored `include_type_params`.
- **Pinned elements and status codes:**
  - Pinned elements can now be unpinned, with `modify_element {"Pinned": false}`.
  - Several 500s are now 400, 404 or 409.

### Cost and speed
- **Tool list:** about 15,400 → 9,200 tokens per request, sent on every call.
  - Docstrings no longer repeat typed fields.
  - Schemas are compacted at registration: no titles, and `["T", "null"]`
    optionals.
  - A test holds the list under 40,000 characters.
- **Results:** minimal JSON separators, and `None`/`""` values dropped.
- **Round trips:** new `create_rooms` batch tool; the shared
  `tools.utils.post_batch` powers both batch tools.
- **`REVIT_HOST` defaults to `127.0.0.1`.** On Windows, `localhost` tried IPv6
  first and added about 2 s to every call against pyRevit's IPv4-only
  listener (measured 2.04 s against 0.006 s). The 148-call showcase went from
  11 minutes to 19 seconds.

### Needs a live Revit check
- Every route edit above.
- `Pinned` through `modify_element`.
- `get_element_properties` reading `include_type_params` from the query
  string.
- `System.Guid` in `get_view`.
- The level fallback in `current_view_elements`.

### Grade after round 4
The MCP server side is about 8.5/10:
- every tool is exercised end to end;
- no known silent failures remain;
- definitions are about 40% cheaper;
- calls are about 35× faster on Windows.

What remains: the SDK upgrade, and a live-Revit pass.
