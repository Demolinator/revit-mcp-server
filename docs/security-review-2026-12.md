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
