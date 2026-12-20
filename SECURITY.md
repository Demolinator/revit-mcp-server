# Security Policy

## Threat model in brief

- pyRevit Routes (`localhost:48884`) has no authentication of its own, so the
  extension adds one: every `revit_mcp` route except `/status/` requires an
  `X-Revit-MCP-Token` header matching a random token stored in
  `%APPDATA%\revit-mcp\token` (or `REVIT_MCP_TOKEN`). Requests carrying an
  `Origin` header (browsers) are refused. To rotate the token, delete the file
  and reload pyRevit.
- The `execute_revit_code` tool **runs arbitrary IronPython inside Revit** with
  the user's permissions. It is **disabled unless the MCP server is started with
  `REVIT_MCP_ALLOW_CODE=1`**.
- Tools that delete, save, export or link files carry MCP `destructiveHint`
  annotations, so clients can ask before running them. `save_document` no
  longer overwrites an existing file unless `overwrite=true`.
- File paths sent to Revit must be absolute local paths. Network (UNC) paths are
  refused because opening one sends the user's NTLM hash to that host.
  `REVIT_MCP_ALLOWED_DIRS` can restrict paths further. A mapped network drive
  letter still counts as local; restrict with `REVIT_MCP_ALLOWED_DIRS` if that
  matters.
- The HTTP transports (`--sse`, `--http`, `--combined`) bind to `127.0.0.1`,
  accept only loopback `Host` / `Origin` values (DNS-rebinding protection), and
  require `Authorization: Bearer $MCP_AUTH_TOKEN` when a token is set. The server
  **refuses to start** beyond loopback, or with `MCP_ALLOWED_HOSTS` set (e.g. a
  tunnel domain), unless `MCP_AUTH_TOKEN` is set.

The latest review is in [docs/security-review-2026-12.md](docs/security-review-2026-12.md).

## Supported versions

Security fixes are made on the latest `master` only.

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Email **talal.ahmed.work@proton.me** with:

- a description of the issue and its impact
- steps to reproduce (Revit / pyRevit / client versions)
- any suggested fix

You should get an acknowledgement within a few days. Once a fix is released,
we're happy to credit you in the release notes unless you prefer otherwise.
