# Contributing to Revit MCP Server

Thanks for your interest in improving this project! Every merged contribution,
even a one-line fix, is credited by name in [CONTRIBUTORS.md](CONTRIBUTORS.md). Whether you are a BIM
professional who found a bug, a Python developer who wants to add a tool, or
someone fixing a typo — contributions of every size are welcome.

This guide covers everything you need to go from "I have an idea" to a merged
pull request.

- [Ways to contribute](#ways-to-contribute)
- [How the project is built](#how-the-project-is-built)
- [Development setup](#development-setup)
- [The edit–reload loop](#the-editreload-loop)
- [Adding a new tool](#adding-a-new-tool)
- [Coding conventions](#coding-conventions)
- [Testing](#testing)
- [Submitting a pull request](#submitting-a-pull-request)
- [Getting credit for your work](#getting-credit-for-your-work)
- [Reporting bugs and requesting features](#reporting-bugs-and-requesting-features)
- [Security](#security)
- [Related repositories](#related-repositories)

---

## Ways to contribute

You do **not** need Revit installed for many useful contributions:

| Contribution | Needs Revit? |
|---|---|
| Fix docs, README tables, `LLM.txt` | No |
| Improve tool docstrings (they are what the AI reads!) | No |
| Offline tests, CI, packaging, `main.py` / `tools/` logic | No |
| Fix or add route handlers in `revit_mcp/` | **Yes** (2024–2027) |
| Verify a bug report on your Revit version | **Yes** |

Good places to start:

- Issues labeled [`good first issue`](https://github.com/Demolinator/revit-mcp-server/labels/good%20first%20issue) — small, well-scoped, and documented.
- Issues labeled [`help wanted`](https://github.com/Demolinator/revit-mcp-server/labels/help%20wanted) — bigger items where help is especially appreciated.
- **Maintaining a fork with improvements?** Please consider upstreaming them.
  Several forks contain fixes (non-ASCII text handling, offline tests, new
  tools) that would benefit everyone. Small, focused PRs are much easier to
  review than one large merge.

Before you start on an existing issue, leave a comment saying you're taking it,
so two people don't do the same work.

If you plan a larger change (new tool family, architecture change, new
dependency), please **open an issue first** so we can agree on the approach
before you invest time.

---

## How the project is built

The project has **two halves that run in two different Python runtimes** and
talk over HTTP. Understanding this split is the single most important thing
for contributors.

```
AI client ──stdio/SSE/HTTP──▶ main.py + tools/        ──HTTP :48884──▶ startup.py + revit_mcp/ ──▶ Revit API
                              (CPython 3.11+, your PC)                  (IronPython 2.7, inside Revit)
```

| Part | Runtime | What it does |
|---|---|---|
| `main.py` | CPython 3.11+ | FastMCP server, shared HTTP client, transport selection |
| `tools/*_tools.py` | CPython 3.11+ | MCP tool definitions — thin wrappers that POST/GET to routes |
| `tools/utils.py` | CPython 3.11+ | `format_response()` turns route JSON into text for the AI |
| `startup.py` | IronPython 2.7 | pyRevit extension entry point; registers every route module |
| `revit_mcp/*.py` | IronPython 2.7 | pyRevit Routes handlers that call the Revit API |
| `revit_mcp/utils.py` | IronPython 2.7 | Shared helpers (ElementId compat, transactions, strings) |

Every tool therefore has **two pieces**: a tool in `tools/` and a route in
`revit_mcp/`. They are usually paired by module name (e.g.
`tools/mep_tools.py` ↔ `revit_mcp/mep.py`).

> **Important:** code in `revit_mcp/` and `startup.py` must be valid
> **IronPython 2.7**. See [Coding conventions](#coding-conventions).

---

## Development setup

### Prerequisites

- Windows 10/11 with **Autodesk Revit 2024, 2025, 2026, or 2027** (only needed for route work)
- [**pyRevit**](https://github.com/pyrevitlabs/pyRevit/releases) installed, with a build that supports your Revit version
- [**uv**](https://docs.astral.sh/uv/getting-started/installation/)
- Git

### 1. Fork and clone

```bash
# Fork on GitHub first, then:
git clone https://github.com/<your-username>/revit-mcp-server.git
cd revit-mcp-server
git remote add upstream https://github.com/Demolinator/revit-mcp-server.git
uv sync
```

Quick sanity check (works without Revit):

```bash
uv run python -c "import main; print('server imports OK')"
```

### 2. Point pyRevit at your clone (so edits are live)

Rather than copying files into `%APPDATA%`, register your working copy
directly so pyRevit loads the code you are editing:

1. Create a folder whose name ends in `.extension`, e.g.
   `C:\dev\pyrevit-ext\revit-mcp-dev.extension`, and make it a **directory
   junction** to your clone:

   ```powershell
   New-Item -ItemType Directory -Force C:\dev\pyrevit-ext | Out-Null
   New-Item -ItemType Junction -Path C:\dev\pyrevit-ext\revit-mcp-dev.extension -Target C:\path\to\revit-mcp-server
   ```

2. In Revit: **pyRevit tab → Settings → Custom Extension Directories** → add
   `C:\dev\pyrevit-ext` → **Save Settings and Reload**.
3. **pyRevit tab → Settings → Routes** → enable **Routes Server** → save.
4. Open any project and browse to <http://localhost:48884/revit_mcp/status/>.
   You should see `"status": "active"`.

> Make sure you don't also have the extension installed from the pyRevit
> Extensions manager, or two copies will fight over the same routes.

### 3. Connect an MCP client to your clone

The easiest way to exercise tools is the MCP Inspector:

```bash
uv run mcp dev main.py      # then open http://127.0.0.1:6274
```

Or point Claude Desktop / Claude Code / Cursor at your clone:

```json
{
  "mcpServers": {
    "revit-dev": {
      "command": "uv",
      "args": ["run", "--directory", "C:\\path\\to\\revit-mcp-server", "main.py"]
    }
  }
}
```

---

## The edit–reload loop

| You changed… | To pick it up… |
|---|---|
| `revit_mcp/*.py` or `startup.py` | **pyRevit tab → Reload** (no Revit restart needed) |
| `tools/*.py` or `main.py` | Restart the MCP server (restart Inspector / reconnect your client) |
| Both | Do both |

Tips:

- Test a route directly, without any AI in the loop:

  ```powershell
  curl http://localhost:48884/revit_mcp/status/
  curl -X POST http://localhost:48884/revit_mcp/save_document/ -H "Content-Type: application/json" -d "{}"
  ```

- Route errors and `logger` output appear in the **pyRevit output window** /
  pyRevit log file.
- If Revit shows a modal dialog, the Routes server is blocked until it is
  dismissed. Any transaction you open must call `suppress_warnings()` (see below).

---

## Adding a new tool

Adding a tool touches **four places** plus docs. Here's a minimal, complete
example for a hypothetical `count_walls` tool.

### 1. Route handler — `revit_mcp/<module>.py` (IronPython 2.7)

```python
# -*- coding: UTF-8 -*-
"""Wall Stats Module for Revit MCP"""

from pyrevit import routes, DB
import json
import logging

logger = logging.getLogger(__name__)


def register_wall_stats_routes(api):
    """Register wall statistics routes with the API."""

    @api.route("/count_walls/", methods=["POST"])
    def count_walls(doc, request):
        """
        Count walls, optionally on one level.

        Payload: {"level_name": "Level 1"}   (optional)
        """
        try:
            if not doc:
                return routes.make_response(
                    data={"error": "No active Revit document"}, status=503
                )

            data = {}
            if request and request.data:
                data = json.loads(request.data) if isinstance(request.data, str) else request.data
            level_name = data.get("level_name")

            walls = (
                DB.FilteredElementCollector(doc)
                .OfCategory(DB.BuiltInCategory.OST_Walls)
                .WhereElementIsNotElementType()
                .ToElements()
            )
            if level_name:
                walls = [w for w in walls
                         if doc.GetElement(w.LevelId) is not None
                         and doc.GetElement(w.LevelId).Name == level_name]

            return routes.make_response(data={
                "status": "success",
                "count": len(walls),
                "message": "Found {} walls".format(len(walls)),
            })
        except Exception as e:
            logger.error("count_walls failed: {}".format(str(e)))
            return routes.make_response(data={"error": str(e)}, status=500)

    logger.info("Wall stats routes registered successfully")
```

### 2. Register the route — `startup.py`

```python
        from revit_mcp.wall_stats import register_wall_stats_routes

        register_wall_stats_routes(api)
```

### 3. Tool definition — `tools/<module>_tools.py` (CPython 3.11+)

```python
# -*- coding: utf-8 -*-
"""Wall statistics tools"""

from .utils import Context, format_response


def register_wall_stats_tools(mcp, revit_get, revit_post, revit_image=None):
    """Register wall statistics tools with the MCP server."""
    _ = revit_get, revit_image  # Acknowledge unused parameters

    @mcp.tool()
    async def count_walls(level_name: str | None = None, ctx: Context = None) -> str:
        """Count the walls in the active Revit model.

        Use this to get a quick wall count, either for the whole model or for
        a single level.

        Args:
            level_name: Name of a level to restrict the count to, e.g. "Level 1".
                Omit to count every wall in the model.
            ctx: MCP context for logging
        """
        response = await revit_post("/count_walls/", {"level_name": level_name}, ctx)
        return format_response(response)
```

> **The docstring is the tool's user interface.** The AI decides *when* and
> *how* to call your tool purely from its name, docstring, and argument
> descriptions. Be explicit about units (mm), valid values, and when to use
> this tool versus a similar one.

### 4. Register the tool — `tools/__init__.py`

Append one row to the `_MODULES` table:

```python
    ("wall_stats_tools", "register_wall_stats_tools", _ALL),
```

Then regenerate the tool contract (see [Testing](#testing)) so the new tool is
recorded.

### 5. Update the docs

- Add a row to the right table in `README.md` and update the **tool count**
  in the headings, the intro line, and the "Supported Tools (N)" heading.
- Update `LLM.txt` if you added a module or changed an architectural convention.

Sanity check that code and README agree:

```bash
grep -c "@mcp.tool" tools/*.py | awk -F: '{s+=$2} END {print s " tools"}'
grep -h "@api.route" revit_mcp/*.py | wc -l
```

---

## Coding conventions

### IronPython 2.7 (`revit_mcp/`, `startup.py`)

These files run inside Revit and **cannot use Python 3 syntax**:

- ❌ No f-strings → use `"{}".format(x)`
- ❌ No type hints, no `async`/`await`, no walrus operator, no `pathlib`
- ❌ No `print()` to stdout for diagnostics → use `logger`
- ✅ Start each file with `# -*- coding: UTF-8 -*-`
- ✅ Import shared helpers as `from utils import ...` (matching existing modules)
- ✅ Parse payloads defensively — `request.data` may be a `str` or a `dict`

### Revit API rules

- **Units:** every tool accepts **millimeters**. Convert to Revit internal
  feet in the route (`mm / 304.8`). Never expose feet to the AI.
- **ElementIds:** always use `make_element_id()` and `get_element_id_value()`
  from `revit_mcp/utils.py`. They handle the `Int64` / `.Value` differences
  across 2024–2027. In Revit 2027 a bare `DB.ElementId(<int>)` can raise
  *"Multiple targets could match"*.
- **Transactions:** wrap model changes in a `DB.Transaction`, and call
  `suppress_warnings(t)` right after `t.Start()`. Otherwise a routine Revit
  warning opens a modal dialog and **hangs the Routes server**. Roll back on
  exceptions.
- **Commit with `commit_transaction(t)`**, never bare `t.Commit()`. When an
  error-level failure occurs, Revit rolls the transaction back *at commit time
  without raising*; `commit_transaction` returns the reason, and the route must
  return it as an error instead of reporting elements that no longer exist.
- **Set parameters with `set_parameter_value(param, value)`**. It converts
  numbers from tool units (length mm, area m², volume m³, angle degrees) to
  Revit's internal units; `param.Set(float(v))` would write feet.
- **Never fall back silently** to another type, level or view when a name
  doesn't match: return 404 with the available names.
- **Return mm / m²** in responses, with the unit in the key (`elevation_mm`,
  `area_m2`), never raw internal feet.
- **Page big results** (`limit`/`offset`, `total`, `truncated`). Query
  parameters reach the handler as keyword arguments of the same name.
- **Don't open a transaction** around `doc.Save()` / `doc.SaveAs()`, exports,
  or pure reads.
- **Version differences:** prefer feature detection (`hasattr`, `try/except`)
  over version-number checks. Note in your PR which Revit versions you tested.

### Route response contract

`tools/utils.py::format_response()` relies on this shape:

| Outcome | Return |
|---|---|
| Success | `{"status": "success", "message": "...", ...data}` with HTTP 200 |
| Failure | `{"error": "human-readable reason", ...}` with 4xx/5xx |

Put an actionable hint in error messages ("provide a file_path…",
"level 'L9' not found; available: L1, L2") because the AI will read them and
retry.

### CPython side (`main.py`, `tools/`)

- Keep tools **thin**: validate/shape arguments, call `revit_get` / `revit_post`,
  return `format_response(...)`. Revit logic belongs in the route.
- `format_response` **raises `ToolError` on failure**, so the client gets
  `isError: true`. Don't return `"Error: ..."` strings yourself: raise
  `ToolError`.
- **Annotate every tool** with one of `READ_ONLY`, `ADDITIVE`, `MODIFYING` or
  `DESTRUCTIVE` from `tools/utils.py` (a test enforces this). Pass
  `timeout=LONG_TIMEOUT` for slow routes (exports, clash checks, saves).
- **Type structured arguments** with the pydantic models in `tools/schemas.py`
  (points in mm, `Literal[...]` for allowed values) instead of `dict` /
  `list[dict]`.
- **Batch, don't loop in the AI.** If a tool is naturally called many times in
  a row (placing families), accept a list and report partial failures, as
  `place_families` and `create_rooms` do (`tools.utils.post_batch`). Every
  round trip costs the AI client time and tokens.
- **Every tool definition is sent with every request.** Keep docstrings short:
  one line of what it does, then only what the schema can't say (units, order,
  side effects). Don't repeat typed fields in an `Args:` list; give a model
  field a `description` only when its name isn't enough. Schemas are compacted
  at registration (no titles, `["T", "null"]` optionals), and
  `test_tool_schemas_are_compact` holds the whole list under 40,000 characters
  (about 9,000 tokens).
- Results drop `None` and `""` values and use minimal JSON separators, so
  return what the AI needs and nothing more.
- Keep `tools/context_tools.py::INSTRUCTIONS` in step when you add a
  capability the AI should know about up front (units, order, geometry).
- Use `revit_post` for anything that changes the model; `revit_get` for reads.
- Match the existing `register_<x>_tools(mcp, revit_get, revit_post, revit_image=None)` signature.
- Write optional arguments as `T | None = None`, not `T = None`. The second form
  publishes a schema whose default isn't an allowed value, so a client that sends
  `null` explicitly gets a validation error
  ([#24](https://github.com/Demolinator/revit-mcp-server/issues/24)). `ctx` is the
  exception: it's injected by the SDK and isn't part of the schema.
- Tool names are `snake_case` verbs: `create_*`, `list_*`, `get_*`, `set_*`, …
  Check the README table to avoid overlapping an existing tool.

### General

- Match the style of the surrounding file; keep diffs focused.
- No new runtime dependencies without discussing in an issue first.

---

## Testing

### Offline tests (no Revit needed)

```bash
uv run pytest
```

`tests/test_offline.py` covers the CPython half: response formatting, the
HTTP client's error handling (Revit unreachable, missing route, timeout),
transport flags, and the **tool contract**. The contract is every tool's name
and input schema, pinned in `tests/tool_contract.json`, so an accidental
rename or argument change fails the build.

When you add or change a tool **on purpose**, regenerate the contract and
mention it in your PR:

```bash
uv run python -c "import asyncio, json, main; json.dump({t.name: t.inputSchema for t in asyncio.run(main.mcp.list_tools())}, open('tests/tool_contract.json', 'w'), indent=1, sort_keys=True)"
```

### Live checks (need Revit)

`tests/live/` holds scripts that talk to a running Revit with the extension
loaded and a project open. pytest does not collect them; run them directly:

```bash
uv run python tests/live/check_model_info_format.py
uv run python tests/live/check_init_latency.py     # stdio cold-start time
```

### Manual verification in Revit

**Before opening a PR that touches `revit_mcp/`**, please verify in Revit:

1. pyRevit reloads without errors, and `/revit_mcp/status/` returns `active`.
2. Your tool works via MCP Inspector or an AI client, **including one
   failure case** (bad ID, missing level, etc.) that returns a clear error.
3. No modal dialogs appeared, and Revit's **Undo** list shows a sensible entry.
4. Record the **Revit + pyRevit versions** you tested in the PR.

Changes that only touch `tools/`, `main.py`, or docs just need `uv run pytest`
to pass.

---

## Submitting a pull request

1. **Sync** with upstream: `git fetch upstream && git checkout -b my-change upstream/master`
2. Make **one logical change per PR**. Separate refactors from features.
   Don't bump dependencies or touch `uv.lock` unless that's the point of the PR.
3. Write commits in [Conventional Commits](https://www.conventionalcommits.org/)
   style, as the history already does:
   - `feat: add count_walls tool`
   - `fix(placement): host doors on walls in Revit 2027`
   - `docs: correct tool counts in README`
   - `perf:`, `refactor:`, `test:`, `chore:` as appropriate
4. Run `uv run pytest` before you push. CI then runs the tests, an IronPython 2.7
   check and lint on your PR, and all of them must pass before it can merge.
   CI on a first PR from a fork starts once a maintainer approves it.
5. Push to your fork and open a PR against **`master`**. Fill in the PR
   template, especially the **tested Revit versions**, and add `Closes #123` so
   the issue closes when the PR merges.
6. A maintainer will review. Expect questions; they're how we keep 48+ tools
   reliable across four Revit versions. Push follow-up commits to the same
   branch.

### What we merge

Size doesn't matter; effect does. A one-line change that fixes a real bug is
as welcome as a new tool. We merge a PR when it does at least one of these:

- fixes a bug, ideally one with an issue
- adds or improves a tool, a test, or CI
- corrects documentation that is wrong, missing, or misleading

We usually close, with thanks, PRs that:

- only reformat, reword, or rename things without fixing anything
- change whitespace, punctuation, or style in code that already works
- duplicate an open PR, or an issue someone else has said they're taking
- bundle unrelated changes together

Not sure your idea is worth a PR? Ask in an issue first, or pick one labeled
[`good first issue`](https://github.com/Demolinator/revit-mcp-server/labels/good%20first%20issue).
Those are real fixes that are ready to start.

By contributing, you agree that your contributions are licensed under the
project's [MIT License](LICENSE).

---

## Getting credit for your work

Everyone whose work helps the project is credited by name in
[CONTRIBUTORS.md](CONTRIBUTORS.md), with a link to the public record of what
they did.

### What gets you listed

Every merged pull request counts, however small. A one-line bug fix gets you
listed just like a new tool does. See [What we merge](#what-we-merge).

| Contribution | Example |
|---|---|
| Code | A new tool, a bug fix, a route handler |
| Tests and CI | Offline tests, workflow improvements |
| Documentation | Guides, corrected tool tables, better docstrings |
| Bug reports | A report with a clear repro that leads to a fix |
| Verification | Confirming a fix in a Revit version the author couldn't test |
| Upstreaming | Bringing a fix from your fork back to this repository |

### How you get added

Add a row to `CONTRIBUTORS.md` in your PR, with a link to the PR or issue. If
you'd rather not, leave it out and a maintainer will add you when it merges.
Tell us in the PR if you'd like a different name shown, or no listing at all.

### Make sure GitHub counts it

- **Use a commit email linked to your GitHub account.** Otherwise your commits
  won't appear on your profile. See
  [GitHub's guide to commit emails](https://docs.github.com/en/account-and-profile/setting-up-and-managing-your-personal-account-on-github/managing-email-preferences/setting-your-commit-email-address).
- **If a maintainer finishes your work,** your commits are kept where possible.
  If they have to be rewritten, you stay on them through a `Co-authored-by:`
  trailer.

### Showing your contribution to others

Your merged work is public and permanent, so you can point employers, clients,
and colleagues to it. Link to the PR itself rather than the repository, so
they can see exactly what you did:

> Open-source contributor to [Revit MCP Server](https://github.com/Demolinator/revit-mcp-server),
> which connects AI assistants to Autodesk Revit. Fixed `<what you fixed>`
> ([PR #123](https://github.com/Demolinator/revit-mcp-server/pull/123)).

Describe what you actually did, and please say "contributor" rather than
"maintainer" or "author" unless that's your role.

---

## Reporting bugs and requesting features

Use the [issue forms](https://github.com/Demolinator/revit-mcp-server/issues/new/choose).
The most useful bug reports include:

- Revit version (e.g. 2026.1) and pyRevit version
- MCP client (Claude Desktop, Claude Code, Cursor, …) and transport (stdio/HTTP)
- The tool name and the arguments that were sent
- The output of <http://localhost:48884/revit_mcp/status/>
- The full error text (the `=== ERROR DETAILS ===` block if present)

Please don't attach confidential project models. A minimal repro in a new
project from the default template is ideal.

---

## Security

`execute_revit_code` runs arbitrary IronPython inside Revit, and pyRevit
Routes has no authentication. Only expose the server on `localhost` or
behind a trusted tunnel. If you find a security problem, please **don't open
a public issue**. See [SECURITY.md](SECURITY.md).

---

## Related repositories

- **[Demolinator/revit-mcp-plugin](https://github.com/Demolinator/revit-mcp-plugin)** —
  a Claude plugin (skills, slash commands, one-click setup scripts) that
  **bundles a copy of this server** under `revit-bim/mcp-server/`.
  Server changes (tools, routes, `main.py`) should be made **here first** and
  are then synced into the plugin. Changes to skills, commands, or setup scripts
  belong in the plugin repo.
- **[pyRevit](https://github.com/pyrevitlabs/pyRevit)** — the Routes framework
  this server builds on.

---

Questions? Open an issue with the `question` label. We're happy to help you
get your first contribution in. 🏗️
