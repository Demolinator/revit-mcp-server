# Revit simulator

Test the MCP server and its security fixes **without Revit**. It installs
nothing beyond the repo's own dependencies; the viewer loads three.js from a CDN
in the browser.

## What is real, what is simulated

| Real (the code under test) | Simulated |
|---|---|
| `main.py`, `tools/` (the whole MCP server, over stdio or HTTP) | pyRevit Routes, in `pyrevit_shim.py`: same body parsing, header handling and argument injection as pyRevit's source |
| `startup.py` (token loading, `GuardedAPI`) | The Revit model: an in-memory list of levels, walls, floors and so on, in mm |
| `revit_mcp/auth.py`, `revit_mcp/paths.py`, `revit_mcp/status.py` | The other 21 route modules, which need the Revit API, are replaced by `revit_sim.py` routes that take the same payloads |
| `http_guard.py` | `/execute_code/` **never runs code**; it only records that Revit would have |

What this proves: the MCP protocol, the tool → route → response path, and every
security control. What it can't prove: that the Revit-API code in `revit_mcp/*.py`
behaves the same inside real Revit. That still needs one session in Revit.

## Run it

One command (Windows): it starts the simulator, opens the viewer and builds:

```powershell
powershell -ExecutionPolicy Bypass -File sim\run.ps1            # secured (this branch)
powershell -ExecutionPolicy Bypass -File sim\run.ps1 -Insecure  # routes without the token check, like master
```

Or by hand, in two terminals:

```bash
uv run python sim/revit_sim.py          # then open http://localhost:48884/viewer/
uv run python sim/demo.py --delay 1.5   # builds a 2-storey office, then 20 security checks
```

`demo.py` writes `sim/.state/report.md`. The secured simulator passes all 20
checks. `--insecure` fails the four token checks, which is the vulnerability on
master.

## Landmark showcase: curves, roofs, domes, furnished interiors

```bash
uv run python sim/showcase.py            # all three, pausing so you can watch
uv run python sim/showcase.py --only palace --delay 0
```

Builds three landmark-inspired buildings through the MCP server, using curved
walls, arc boundaries, pitched roofs and batch placement:

| Building | After | Shows |
|---|---|---|
| Building | After | Shell | Interior |
|---|---|---|---|
| English Gothic cathedral | Salisbury: 135 m long, ten-bay nave, 123 m spire | Latin cross, round apse, ambulatory, radiating chapels, gabled roofs, spire | Rib vaults, marble chequer floor, 88 pews, choir stalls, high altar, pulpit, font, coronas, frescoes, two rose windows, underfloor warm-air heating (AHU, trench ducts, bronze grilles) |
| Georgian crescent | Royal Crescent, Bath: 30 houses, 114 Ionic columns | One continuous curved facade, 29 party walls, three curved floors, the lawn | Per house and floor: dining and morning rooms, drawing room and library, two bedrooms (180 rooms), plaster ceilings, furniture, paintings, a wall-split AC and a diffuser per room, rooftop condensers and AHUs, a riser and supply ducts |
| Ottoman palace | Topkapi: Gate of Salutation, Divan court, kitchens, Baghdad Kiosk | Octagonal towers, colonnades, domes, broad eaves | Divans, Hereke carpets, Iznik tile panels, calligraphy, lanterns, the throne at the Gate of Felicity, cypress walks and fountains, ten kitchens with ranges and an extract duct |

They follow the real plans' proportions; they are not surveyed copies, and
the wall art is original patterns in those styles. The whole site is about
2,800 model elements from 148 tool calls (about 20 seconds). Walk inside to
see the ceilings: walk mode keeps roofs, ceilings and dome linings.

Columns, domes, furniture, lights, AC units and wall art are family
placements; in Revit they need loaded `.rfa` families of those names. Ducts
need a project with mechanical families (an MEP template).

## Try the browser attack yourself

Open <http://localhost:48886/>. It is a separate origin playing a malicious
website, and it sends the same `text/plain` POST a real attack would. Watch the
viewer's request log: **403 blocked** when secured, and **CODE WOULD HAVE RUN IN
REVIT** with `--insecure`.

## Drive it yourself from Claude Code

With the simulator running, register the MCP server and ask Claude to build
something:

```bash
claude mcp add revit-sim -e REVIT_MCP_TOKEN_FILE=<repo>\sim\.state\token -- uv run --directory <repo> main.py
```

Then in Claude Code: *"Using revit-sim, add a third level at 10.5 m and walls
around it"*. The viewer updates as the tools run. Remove it afterwards with
`claude mcp remove revit-sim`.

Supported tools: status, model info, statistics, levels, grids, walls/beams,
floors/roofs/ceilings, rooms, place_family (doors, windows, furniture),
list_families, delete, save, IFC export, execute_revit_code (gated). Any
other tool gets the server's normal "route not provided" message.
