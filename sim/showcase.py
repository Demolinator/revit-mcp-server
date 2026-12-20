# -*- coding: utf-8 -*-
"""Build three landmark-inspired buildings through the real MCP server.

Start the simulator (sim/revit_sim.py), open http://localhost:48884/viewer/,
then:

    uv run python sim/showcase.py               # all three, with pauses to watch
    uv run python sim/showcase.py --delay 0
    uv run python sim/showcase.py --only crescent

Every element is created by an MCP tool call, exactly as an AI client would
make it (main.py over stdio, official MCP client). Runs of family placements
go out as one place_families call each. The buildings use the
curved walls, arc boundaries and pitched roofs that the MCP server accepts:

* An English Gothic cathedral after Salisbury (135 m long, 71 m nave of ten
  bays, crossing spire about 123 m), with a Catholic semicircular apse,
  ambulatory and radiating chapels.
* A Georgian crescent after the Royal Crescent, Bath: 30 houses on a single
  sweeping curve about 150 m across, behind 114 giant Ionic columns.
* An Ottoman palace after Topkapi: the Gate of Salutation's two pointed
  towers, a colonnaded Divan court, the domed Council Hall and Tower of
  Justice, the domed kitchens, the Gate of Felicity and the Baghdad Kiosk.

They are inspired by the real plans, not surveyed copies. Columns and domes
are placed as families ("Column - Round", "Dome"), which in Revit would be
loaded .rfa files.
"""

import argparse
import asyncio
import math
import os
import sys

import httpx
from mcp import ClientSession
from mcp.client.stdio import stdio_client

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from demo import SIM, STATE, server_params, short, text_of  # noqa: E402

GROUND, FIRST, SECOND = "Ground", "First", "Second"
ELEVATION = {GROUND: 0, FIRST: 4500, SECOND: 9000}
STONE, ASHLAR, MASONRY = "Exterior - 900mm Stone", "Exterior - 600mm Ashlar", "Exterior - 1200mm Masonry"
PARTY, INNER = "Interior - 300mm Party", "Interior - 200mm"


# --- geometry helpers (all millimetres) ------------------------------------------

def p(x, y, z=0):
    return {"x": round(x, 1), "y": round(y, 1), "z": z}


def polar(c, r, deg):
    a = math.radians(deg)
    return p(c[0] + r * math.cos(a), c[1] + r * math.sin(a))


def loop(points):
    """Closed straight-edged boundary through the points."""
    return [{"p0": points[i], "p1": points[(i + 1) % len(points)]} for i in range(len(points))]


def rect(x0, y0, x1, y1):
    return loop([p(x0, y0), p(x1, y0), p(x1, y1), p(x0, y1)])


def gabled(x0, y0, x1, y1):
    """Rectangle whose two short edges are gable ends."""
    segs = rect(x0, y0, x1, y1)
    short_edges = (1, 3) if abs(x1 - x0) > abs(y1 - y0) else (0, 2)
    for i in short_edges:
        segs[i]["defines_slope"] = False
    return segs


def polygon(c, r, n, rot=0.0):
    return [polar(c, r, rot + 360.0 * i / n) for i in range(n)]


def circle(c, r):
    """A circle as two half-circle arcs."""
    return [{"p0": polar(c, r, 0), "p1": polar(c, r, 180), "mid": polar(c, r, 90)},
            {"p0": polar(c, r, 180), "p1": polar(c, r, 0), "mid": polar(c, r, 270)}]


def wall(a, b, height, wall_type, offset=0, mid=None, level=GROUND):
    spec = {"element_type": "wall", "start_point": a, "end_point": b, "height": height,
            "type_name": wall_type, "level_name": level}
    if offset:
        spec["offset"] = offset
    if mid:
        spec["mid_point"] = mid
    return spec


def ring(points, height, wall_type, offset=0):
    return [wall(points[i], points[(i + 1) % len(points)], height, wall_type, offset)
            for i in range(len(points))]


def round_tower(c, r, height, wall_type, offset=0):
    return [wall(polar(c, r, 0), polar(c, r, 180), height, wall_type, offset, mid=polar(c, r, 90)),
            wall(polar(c, r, 180), polar(c, r, 0), height, wall_type, offset, mid=polar(c, r, 270))]


def floor(boundary, level=GROUND, name=None, type_name=None):
    return {"element_type": "floor", "boundary": boundary, "level_name": level, "name": name,
            "type_name": type_name}


def ceiling(boundary, offset, type_name, level=GROUND, name=None):
    return {"element_type": "ceiling", "boundary": boundary, "level_name": level, "offset": offset,
            "type_name": type_name, "name": name}


def roof(boundary, offset, slope=None, name=None):
    spec = {"element_type": "roof", "boundary": boundary, "level_name": GROUND, "offset": offset,
            "name": name}
    if slope:
        spec["slope"] = slope
    return spec


def column(x, y, z, height, diameter, style="Plain"):
    return ("place_family", {"family_name": "Column - Round", "type_name": style, "x": x, "y": y,
                             "z": z, "level_name": GROUND,
                             "properties": {"Height": height, "Diameter": diameter}})


def dome(x, y, z, diameter, style="Hemispherical"):
    return ("place_family", {"family_name": "Dome", "type_name": style, "x": x, "y": y, "z": z,
                             "level_name": GROUND, "properties": {"Diameter": diameter}})


def window(x, y, z, size, level=GROUND):
    return ("place_family", {"family_name": "Fixed", "type_name": size, "x": x, "y": y, "z": z,
                             "level_name": level})


def door(x, y, size="0915 x 2134mm", level=GROUND):
    return ("place_family", {"family_name": "Single-Flush", "type_name": size, "x": x, "y": y,
                             "level_name": level})


def room(name, number, x, y, level=GROUND):
    return ("create_room", {"level_name": level, "location": {"x": x, "y": y},
                            "name": name, "number": number})


def fam(family, type_name, x, y, z=0, rotation=0, level=GROUND, **props):
    """Any family instance. rotation: degrees; 0 faces south (-y), 90 east, 180 north."""
    spec = {"family_name": family, "type_name": type_name, "x": round(x, 1), "y": round(y, 1),
            "z": z, "rotation": round(rotation % 360, 1), "level_name": level}
    if props:
        spec["properties"] = props
    return ("place_family", spec)


def duct(a, b, width=600, height=400, level=GROUND, system="Supply Air"):
    return ("create_duct", {"start_point": a, "end_point": b, "width": width, "height": height,
                            "level_name": level, "system_type": system})


def lines(*elements):
    return ("create_line_based_element", {"elements": list(elements)})


def surfaces(*elements):
    return ("create_surface_based_element", {"elements": [
        {k: v for k, v in e.items() if v is not None} for e in elements]})


# A step is (title, [(tool, args), ...]); the viewer pauses after each step.

# --- 1. English Gothic cathedral (Salisbury), nave along +x, west front at x=0 ----

def cathedral():
    steps = []
    apse_c = (120000, 0)
    outline = [
        {"p0": p(0, -12000), "p1": p(0, 12000)},
        {"p0": p(0, 12000), "p1": p(71000, 12000)},
        {"p0": p(71000, 12000), "p1": p(71000, 36000)},
        {"p0": p(71000, 36000), "p1": p(83000, 36000)},
        {"p0": p(83000, 36000), "p1": p(83000, 12000)},
        {"p0": p(83000, 12000), "p1": p(120000, 12000)},
        {"p0": p(120000, 12000), "p1": p(120000, -12000), "mid": p(132000, 0)},
        {"p0": p(120000, -12000), "p1": p(83000, -12000)},
        {"p0": p(83000, -12000), "p1": p(83000, -36000)},
        {"p0": p(83000, -36000), "p1": p(71000, -36000)},
        {"p0": p(71000, -36000), "p1": p(71000, -12000)},
        {"p0": p(71000, -12000), "p1": p(0, -12000)},
    ]
    steps.append(("Cathedral: Latin-cross floor with a round east end",
                  [surfaces(floor(outline, name="Cathedral floor", type_name="Marble Chequer"))]))

    outer = []
    for seg in outline:
        transept = seg["p0"]["x"] in (71000, 83000) and abs(seg["p0"]["y"]) + abs(seg["p1"]["y"]) > 24000
        west = seg["p0"]["x"] == 0 and seg["p1"]["x"] == 0
        if west:
            outer += [wall(p(0, -12000), p(0, -6000), 13000, STONE), wall(p(0, -6000), p(0, 6000), 26000, STONE),
                      wall(p(0, 6000), p(0, 12000), 13000, STONE)]
        else:
            outer.append(wall(seg["p0"], seg["p1"], 26000 if transept else 13000, STONE, mid=seg.get("mid")))
    steps.append(("Cathedral: aisle, transept and ambulatory walls (curved east end)", [lines(*outer)]))

    piers = [column(x, y, 0, 14000, 1500) for x in range(7100, 71000, 7100) for y in (-6000, 6000)]
    piers += [column(x, y, 0, 14000, 1500) for x in range(89000, 120000, 6200) for y in (-6000, 6000)]
    piers += [column(q["x"], q["y"], 0, 14000, 1500)
              for q in (polar(apse_c, 6000, a) for a in (-60, -30, 0, 30, 60))]
    piers += [column(x, y, 0, 26000, 3000) for x in (71000, 83000) for y in (-6000, 6000)]
    steps.append(("Cathedral: nave arcade, choir and apse piers, crossing piers", piers))

    clerestory = [wall(p(0, y), p(71000, y), 12000, ASHLAR, offset=14000) for y in (-6000, 6000)]
    clerestory += [wall(p(83000, y), p(120000, y), 12000, ASHLAR, offset=14000) for y in (-6000, 6000)]
    clerestory.append(wall(p(120000, 6000), p(120000, -6000), 12000, ASHLAR, offset=14000, mid=p(126000, 0)))
    steps.append(("Cathedral: clerestory walls over the arcades, curved round the apse", [lines(*clerestory)]))

    tower = ring([p(71000, -6000), p(83000, -6000), p(83000, 6000), p(71000, 6000)], 43000, STONE, offset=26000)
    turrets = round_tower((0, -12000), 2500, 32000, ASHLAR) + round_tower((0, 12000), 2500, 32000, ASHLAR)
    chapels = []
    for a in (-60, 0, 60):
        c = polar(apse_c, 15500, a)
        chapels += round_tower((c["x"], c["y"]), 3500, 11000, ASHLAR)
    steps.append(("Cathedral: crossing tower, west stair turrets, radiating chapels",
                  [lines(*tower), lines(*turrets), lines(*chapels)]))

    windows = []
    for k in range(10):
        x = 3550 + 7100 * k
        windows += [window(x, y, 4000, "1500 x 6000mm Lancet") for y in (-12000, 12000)]
        windows += [window(x, y, 17500, "1500 x 6000mm Lancet") for y in (-6000, 6000)]
    for x in range(86000, 120000, 6200):
        windows += [window(x, y, 4000, "1500 x 6000mm Lancet") for y in (-12000, 12000)]
        windows += [window(x, y, 17500, "1500 x 6000mm Lancet") for y in (-6000, 6000)]
    for a in (-60, -30, 0, 30, 60):
        q = polar(apse_c, 6000, a)
        windows.append(window(q["x"], q["y"], 17500, "1500 x 6000mm Lancet"))
    for y in (-30000, -20000, 20000, 30000):
        windows += [window(x, y, 6000, "1500 x 9000mm Lancet") for x in (71000, 83000)]
    windows.append(window(0, 0, 14500, "3000 x 9000mm Great West Window"))
    windows += [door(0, y, "1800 x 4500mm Great Door") for y in (-3000, 3000)]
    windows += [door(77000, y, "1800 x 4500mm Great Door") for y in (-36000, 36000)]
    steps.append(("Cathedral: lancet windows, great west window and portals", windows))

    roofs = [
        roof(gabled(0, -6500, 71000, 6500), 26000, 55, "Nave roof"),
        roof(gabled(83000, -6500, 120000, 6500), 26000, 55, "Choir roof"),
        roof(gabled(71000, -36000, 83000, 36000), 26000, 55, "Transept roof"),
        roof([{"p0": p(120000, -6500), "p1": p(120000, 6500), "mid": p(126500, 0)},
              {"p0": p(120000, 6500), "p1": p(120000, -6500)}], 26000, 55, "Apse roof"),
        roof(rect(0, 6000, 71000, 12000), 13000, None, "North aisle roof"),
        roof(rect(0, -12000, 71000, -6000), 13000, None, "South aisle roof"),
        roof(rect(83000, 6000, 120000, 12000), 13000, None, "North choir aisle roof"),
        roof(rect(83000, -12000, 120000, -6000), 13000, None, "South choir aisle roof"),
        roof([{"p0": p(120000, 12000), "p1": p(120000, -12000), "mid": p(132000, 0)},
              {"p0": p(120000, -12000), "p1": p(120000, -6000)},
              {"p0": p(120000, -6000), "p1": p(120000, 6000), "mid": p(126000, 0)},
              {"p0": p(120000, 6000), "p1": p(120000, 12000)}], 13000, None, "Ambulatory roof"),
    ]
    roofs += [roof(rect(71000, -6000, 83000, 6000), 69000, 83.7, "Crossing spire")]
    roofs += [roof(circle((0, y), 2500), 32000, 76, "Turret spirelet") for y in (-12000, 12000)]
    for a in (-60, 0, 60):
        c = polar(apse_c, 15500, a)
        roofs.append(roof(circle((c["x"], c["y"]), 3500), 11000, 50, "Chapel roof"))
    steps.append(("Cathedral: pitched lead roofs, apse cone and the 123 m crossing spire",
                  [surfaces(*roofs)]))

    steps += cathedral_interior(apse_c)
    steps.append(("Cathedral: rooms", [
        room("Nave", "C1", 35000, 0), room("Crossing", "C2", 77000, 0),
        room("North Transept", "C3", 77000, 24000), room("South Transept", "C4", 77000, -24000),
        room("Choir", "C5", 101000, 0), room("Presbytery and Apse", "C6", 122000, 0),
        room("Lady Chapel", "C7", 135500, 0)]))
    return steps


# --- 2. Georgian crescent (Royal Crescent, Bath) -------------------------------------

def crescent():
    steps = []
    c = (60000, 70000)                 # centre of the curve, on the lawn side
    r_front, r_back = 85000, 99000     # 14 m deep houses
    a0, a1 = 28.1, 151.9               # 150 m chord, 45 m deep curve
    houses = 30
    step = (a1 - a0) / houses

    def band(r_in, r_out):
        return [{"p0": polar(c, r_out, a0), "p1": polar(c, r_out, a1), "mid": polar(c, r_out, 90)},
                {"p0": polar(c, r_out, a1), "p1": polar(c, r_in, a1)},
                {"p0": polar(c, r_in, a1), "p1": polar(c, r_in, a0), "mid": polar(c, r_in, 90)},
                {"p0": polar(c, r_in, a0), "p1": polar(c, r_out, a0)}]

    steps.append(("Crescent: three storeys of oak floors on one curve, and the great lawn", [surfaces(
        floor(band(r_front, r_back), GROUND, "Ground floor", "Oak Board"),
        floor(band(r_front, r_back), FIRST, "First floor", "Oak Board"),
        floor(band(r_front, r_back), SECOND, "Second floor", "Oak Board"),
        floor(band(30000, r_front - 1500), GROUND, "Crescent lawn", "Lawn"))]))

    facades = [wall(polar(c, r, a0), polar(c, r, a1), 15000, ASHLAR, mid=polar(c, r, 90))
               for r in (r_front, r_back)]
    facades += [wall(polar(c, r_front, a), polar(c, r_back, a), 15000, ASHLAR) for a in (a0, a1)]
    steps.append(("Crescent: the sweeping front and back facades, each a single curved wall",
                  [lines(*facades)]))

    party = [wall(polar(c, r_front, a0 + step * i), polar(c, r_back, a0 + step * i), 15000, PARTY)
             for i in range(1, houses)]
    steps.append(("Crescent: 29 party walls dividing 30 houses", [lines(*party)]))

    cols = []
    for i in range(114):
        q = polar(c, r_front - 700, a0 + 0.6 + (a1 - a0 - 1.2) * i / 113)
        cols.append(column(q["x"], q["y"], 4500, 9000, 760, "Ionic"))
    steps.append(("Crescent: 114 giant Ionic columns on the rusticated ground floor", cols))

    openings = []
    for i in range(houses):
        mid = a0 + step * (i + 0.5)
        d = polar(c, r_front, mid - step * 0.22)
        w = polar(c, r_front, mid + step * 0.22)
        openings.append(door(d["x"], d["y"], "1100 x 2800mm Panelled"))
        openings.append(window(w["x"], w["y"], 900, "1000 x 1800mm Sash"))
        for z, size in ((5400, "1100 x 2600mm Sash"), (10200, "1000 x 1500mm Sash")):
            for off in (-0.22, 0.22):
                q = polar(c, r_front, mid + step * off)
                openings.append(window(q["x"], q["y"], z, size))
    steps.append(("Crescent: front doors and sash windows for every house", openings))

    steps.append(("Crescent: roof behind the balustrade",
                  [surfaces(roof(band(r_front, r_back), 15000, None, "Crescent roof"))]))

    steps += crescent_interior(c, r_front, r_back, a0, a1, houses, band)
    return steps


# --- 3. Ottoman palace (Topkapi), entered from the west ---------------------------------

def palace():
    steps = []
    x0, x1, y0, y1 = 200000, 330000, -55000, 55000
    steps.append(("Palace: paving of the Divan court and the Fourth Court terrace", [surfaces(
        floor(rect(x0, y0, x1, y1), name="Divan court", type_name="Marble Paving"),
        floor(rect(x1, -25000, 385000, 25000), name="Fourth court terrace", type_name="Terrace Paving"))]))

    steps.append(("Palace: the high court walls", [lines(*ring(
        [p(x0, y0), p(x1, y0), p(x1, y1), p(x0, y1)], 9000, MASONRY))]))

    gate = ring(polygon((x0, -8000), 4500, 8, 22.5), 20000, MASONRY)
    gate += ring(polygon((x0, 8000), 4500, 8, 22.5), 20000, MASONRY)
    gate += ring([p(x0 - 4000, -3500), p(x0 + 4000, -3500), p(x0 + 4000, 3500), p(x0 - 4000, 3500)],
                 12000, MASONRY)
    steps.append(("Palace: Gate of Salutation, two octagonal towers", [
        lines(*gate),
        surfaces(roof(loop(polygon((x0, -8000), 4800, 8, 22.5)), 20000, 72, "Tower cap"),
                 roof(loop(polygon((x0, 8000), 4800, 8, 22.5)), 20000, 72, "Tower cap"),
                 roof(rect(x0 - 4500, -4000, x0 + 4500, 4000), 12000, 25, "Gate roof")),
        door(x0 - 4000, 0, "1800 x 4500mm Great Door")]))

    cols = [column(x, y, 0, 5000, 500) for x in range(206000, 325000, 6000) for y in (-49000, 49000)]
    cols += [column(x, y, 0, 5000, 500) for y in range(-43000, 44000, 6000) for x in (206000, 324000)]
    steps.append(("Palace: colonnaded porticoes round the court", cols + [surfaces(
        roof(rect(x0, 42000, x1, 52500), 5000, 22, "North portico"),
        roof(rect(x0, -52500, x1, -42000), 5000, 22, "South portico"),
        roof(rect(x0 + 2500, -42000, 209500, 42000), 5000, 22, "West portico"),
        roof(rect(320500, -42000, x1 - 2500, 42000), 5000, 22, "East portico"))]))

    hall = []
    domes = []
    for k in range(3):
        hx = 212000 + 12000 * k
        hall += ring([p(hx, 24000), p(hx + 12000, 24000), p(hx + 12000, 36000), p(hx, 36000)], 9000, MASONRY)
        domes.append(dome(hx + 6000, 30000, 9000, 11000))
    tower = ring([p(248000, 26000), p(256000, 26000), p(256000, 34000), p(248000, 34000)], 22000, MASONRY)
    tower += ring(polygon((252000, 30000), 4200, 8, 22.5), 8000, ASHLAR, offset=22000)
    steps.append(("Palace: domed Imperial Council Hall and the Tower of Justice", [
        lines(*hall), lines(*tower)] + domes + [
        surfaces(roof(loop(polygon((252000, 30000), 4500, 8, 22.5)), 30000, 76, "Tower of Justice spire")),
        window(252000, 26000, 14000, "1200 x 2400mm Arched"), window(252000, 34000, 14000, "1200 x 2400mm Arched")]))

    kitchens = ring([p(215000, -48000), p(315000, -48000), p(315000, -36000), p(215000, -36000)], 8000, MASONRY)
    kitchens += [wall(p(215000 + 10000 * k, -48000), p(215000 + 10000 * k, -36000), 8000, INNER) for k in range(1, 10)]
    steps.append(("Palace: the long kitchens under ten domes, each with a door to the court",
                  [lines(*kitchens)] + [dome(220000 + 10000 * k, -42000, 8000, 8000) for k in range(10)] +
                  [door(220000 + 10000 * k, -36000, "1100 x 2800mm Panelled") for k in range(10)]))

    felicity = ring([p(x1 - 6000, -8000), p(x1 + 6000, -8000), p(x1 + 6000, 8000), p(x1 - 6000, 8000)], 9000, ASHLAR)
    steps.append(("Palace: Gate of Felicity with its broad eaves", [
        lines(*felicity),
        surfaces(roof(rect(x1 - 9000, -11000, x1 + 9000, 11000), 9000, 20, "Gate of Felicity roof")),
        door(x1 - 6000, 0, "1800 x 4500mm Great Door")] + [
        column(x1 - 8000, y, 0, 9000, 600) for y in (-9500, -3200, 3200, 9500)]))

    kc = (362000, 0)
    kiosk = ring(polygon(kc, 7000, 8, 22.5), 7000, ASHLAR)
    steps.append(("Palace: Baghdad Kiosk - octagon, colonnade, eaves and dome", [
        lines(*kiosk),
        surfaces(*[roof(loop([polar(kc, 7000, a), polar(kc, 11500, a), polar(kc, 11500, a + 45),
                                  polar(kc, 7000, a + 45)]), 6000, None, "Kiosk eaves")
                   for a in [22.5 + 45 * k for k in range(8)]])] + [
        column(q["x"], q["y"], 0, 6000, 450) for q in polygon(kc, 10200, 16)] + [
        dome(kc[0], kc[1], 7000, 12500)] + [
        window(q["x"], q["y"], 1200, "1200 x 2400mm Arched") for q in polygon(kc, 6600, 8, 0)]))

    steps += palace_interior(x0, x1, kc)
    steps.append(("Palace: rooms", [
        room("Divan Square", "P1", 265000, 8000), room("Council Chamber", "P2", 218000, 30000),
        room("Inner Treasury", "P6", 230000, 30000), room("Grand Vizier's Office", "P7", 242000, 30000),
        room("Palace Kitchens", "P3", 265000, -42000), room("Gate of Felicity", "P4", x1, 4000),
        room("Baghdad Kiosk", "P5", kc[0], kc[1] + 3000)]))
    return steps


# --- interiors ----------------------------------------------------------------------

def cathedral_interior(apse_c):
    """Vaults, pews, choir, sanctuary, coronas, frescoes, rose windows, underfloor heating."""
    steps = []
    apse = [{"p0": p(120000, -6000), "p1": p(120000, 6000), "mid": p(126000, 0)},
            {"p0": p(120000, 6000), "p1": p(120000, -6000)}]
    ambulatory = [{"p0": p(120000, 12000), "p1": p(120000, -12000), "mid": p(132000, 0)},
                  {"p0": p(120000, -12000), "p1": p(120000, -6000)},
                  {"p0": p(120000, -6000), "p1": p(120000, 6000), "mid": p(126000, 0)},
                  {"p0": p(120000, 6000), "p1": p(120000, 12000)}]
    vaults = [ceiling(rect(0, -6000, 71000, 6000), 25500, "Rib Vault", name="Nave vault"),
              ceiling(rect(71000, -36000, 83000, 36000), 25500, "Rib Vault", name="Transept vault"),
              ceiling(rect(83000, -6000, 120000, 6000), 25500, "Rib Vault", name="Choir vault"),
              ceiling(apse, 25500, "Rib Vault", name="Apse vault"),
              ceiling(ambulatory, 12500, "Rib Vault - Aisle", name="Ambulatory vault")]
    vaults += [ceiling(rect(x0, y0, x1, y1), 12500, "Rib Vault - Aisle", name="Aisle vault")
               for x0, x1 in ((0, 71000), (83000, 120000)) for y0, y1 in ((6000, 12000), (-12000, -6000))]
    for a in (-60, 0, 60):
        q = polar(apse_c, 15500, a)
        vaults.append(ceiling(circle((q["x"], q["y"]), 3500), 10500, "Rib Vault - Aisle", name="Chapel vault"))
    steps.append(("Cathedral: stone rib vaults over nave, choir, aisles and chapels", [surfaces(*vaults)]))

    seats = [fam("Pew", "4000 x 900mm Oak", x, y, rotation=90)
             for x in range(9000, 66000, 1300) for y in (-3300, 3300)]
    seats += [fam("Choir Stall", "4000 x 900mm Canopied", x, y, rotation=r)
              for x in range(88000, 112000, 4300) for y, r in ((4300, 0), (-4300, 180))]
    sanctuary = [fam("Altar", "High Altar", 121500, 0, rotation=270),
                 fam("Pulpit", "Hexagonal Oak", 69000, 5000, rotation=200),
                 fam("Font", "Octagonal Stone", 5000, -9000)]
    sanctuary += [fam("Candle Stand", "Brass", 120500, y) for y in (-2200, 2200)]
    sanctuary += [fam("Altar", "High Altar", q["x"], q["y"], rotation=a + 270)
                  for a in (-60, 0, 60) for q in [polar(apse_c, 16500, a)]]
    steps.append(("Cathedral: 88 oak pews, canopied choir stalls, high altar, pulpit and font",
                  seats + sanctuary))

    light = [fam("Chandelier", "Corona", x, 0, 15000) for x in range(7100, 71000, 14200)]
    light += [fam("Chandelier", "Corona", 77000, y, 15000) for y in (-24000, 0, 24000)]
    light += [fam("Chandelier", "Corona", 101000, 0, 15000)]
    art = [fam("Wall Art", "3000 x 2000mm Fresco", x, y, 1400)
           for x in range(7100, 71000, 7100) for y in (-11400, 11400)]
    art += [fam("Wall Art", "8000 x 8000mm Rose Window", 77000, y, 13000) for y in (-35500, 35500)]
    art += [fam("Wall Art", "3000 x 2000mm Fresco", q["x"], q["y"], 3000)
            for a in (-35, 35) for q in [polar(apse_c, 11500, a)]]
    steps.append(("Cathedral: hanging coronas, painted frescoes, two rose windows", light + art))

    heat = [fam("Floor Grille", "1200 x 300mm Bronze", x, y, rotation=90)
            for x in range(3550, 71000, 7100) for y in (-9000, 9000)]
    heat += [duct(p(2000, y, -600), p(69000, y, -600), 900, 450, system="Supply Air") for y in (-9000, 9000)]
    heat.append(fam("AHU - Air Handling Unit", "12000 m3/h", 77000, -31000, rotation=0))
    steps.append(("Cathedral: underfloor warm-air heating - plant, trench ducts and bronze grilles", heat))
    return steps


def crescent_interior(c, r_front, r_back, a0, a1, houses, band):
    """A Georgian town house plan in every one of the 30 houses, floor by floor."""
    steps = []
    step = (a1 - a0) / houses
    r_mid = (r_front + r_back) / 2
    heights = {GROUND: 4500, FIRST: 4500, SECOND: 6000}

    def at(i, r, t=0.0):
        """Point at radius r, t mm along the curve from house i's centre line."""
        return polar(c, r, a0 + step * (i + 0.5) + math.degrees(t / r))

    def ang(i):
        return a0 + step * (i + 0.5)

    walls, doors = [], []
    for level, h in heights.items():
        walls.append(wall(polar(c, r_mid, a0), polar(c, r_mid, a1), h - 300, INNER,
                          mid=polar(c, r_mid, 90), level=level))
        for i in range(houses):
            q = at(i, r_mid, -1800)
            doors.append(door(q["x"], q["y"], "0915 x 2134mm", level))
    steps.append(("Crescent: spine wall on every floor, front rooms to the lawn, back rooms behind",
                  [lines(*walls)] + doors))

    steps.append(("Crescent: plaster cornice and ceiling-rose ceilings", [surfaces(
        ceiling(band(r_front, r_back), 4200, "Plaster Cornice", GROUND, "Ground floor ceiling"),
        ceiling(band(r_front, r_back), 4200, "Plaster Rose", FIRST, "First floor ceiling"),
        ceiling(band(r_front, r_back), 5600, "Plaster Cornice", SECOND, "Second floor ceiling"))]))

    names = {GROUND: ("Dining Room", "Morning Room"), FIRST: ("Drawing Room", "Library"),
             SECOND: ("Principal Bedroom", "Bedroom")}
    rooms = []
    for i in range(houses):
        n = houses - i
        for level, (front, back) in names.items():
            for name, r in ((front, (r_front + r_mid) / 2), (back, (r_mid + r_back) / 2)):
                q = at(i, r, 900)
                rooms.append(room("No. {} {}".format(n, name), "{}{}{}".format(n, level[0], "F" if r < r_mid else "B"),
                                  q["x"], q["y"], level))
    steps.append(("Crescent: 180 rooms - dining, morning, drawing, library and bedrooms", rooms))

    rf, rb = (r_front + r_mid) / 2, (r_mid + r_back) / 2     # room centre lines
    for label, level, fill in (("ground floor", GROUND, "dining"), ("first floor", FIRST, "drawing"),
                               ("second floor", SECOND, "bedrooms")):
        items = []
        for i in range(houses):
            a = ang(i)
            out_, in_, along = a + 90, a + 270, a + 90       # facing the back, the lawn, tangent
            if fill == "dining":
                q = at(i, rf, 300)
                items += [fam("Dining Table", "2400 x 1000mm 6 Seat", q["x"], q["y"], rotation=along, level=level),
                          fam("Chandelier", "Crystal 12 Arm", q["x"], q["y"], 3100, level=level)]
                q = at(i, rb, 0)
                items += [fam("Armchair", "Wing Back", *xy(at(i, rb, -1200)), rotation=in_, level=level),
                          fam("Armchair", "Wing Back", *xy(at(i, rb, 1200)), rotation=in_, level=level),
                          fam("Carpet", "3000 x 4000mm Ushak", q["x"], q["y"], rotation=along, level=level),
                          fam("Bookcase", "1200 x 400mm Library", *xy(at(i, r_back - 600, 0)), rotation=in_, level=level)]
            elif fill == "drawing":
                q = at(i, rf, 300)
                items += [fam("Carpet", "3000 x 4000mm Ushak", q["x"], q["y"], rotation=along, level=level),
                          fam("Sofa", "2100 x 900mm Chesterfield", *xy(at(i, r_mid - 1000, 300)), rotation=in_, level=level),
                          fam("Armchair", "Wing Back", *xy(at(i, r_front + 1700, -600)), rotation=out_, level=level),
                          fam("Armchair", "Wing Back", *xy(at(i, r_front + 1700, 1200)), rotation=out_, level=level),
                          fam("Piano", "Grand", *xy(at(i, rf, -2000)), rotation=along, level=level),
                          fam("Chandelier", "Crystal 12 Arm", q["x"], q["y"], 3100, level=level)]
                for t in (-2200, 0, 2200):
                    items.append(fam("Bookcase", "1200 x 400mm Library", *xy(at(i, r_back - 600, t)), rotation=in_, level=level))
                items.append(fam("Desk", "1525 x 762mm", *xy(at(i, rb - 500, 300)), rotation=in_, level=level))
            else:
                items += [fam("Bed", "1600 x 2000mm Four Poster", *xy(at(i, r_mid - 1400, 300)), rotation=in_, level=level),
                          fam("Wardrobe", "Mahogany", *xy(at(i, rf, -2600)), rotation=a + 180, level=level),
                          fam("Bed", "1000 x 2000mm Single", *xy(at(i, r_back - 1400, 1200)), rotation=out_, level=level),
                          fam("Wardrobe", "Mahogany", *xy(at(i, rb, -2600)), rotation=a + 180, level=level)]
            # paintings on the party wall, a wall split AC on the other, a diffuser per room
            lo, hi = a0 + step * i, a0 + step * (i + 1)
            for r, kind in ((rf, "1200 x 900mm Landscape" if fill != "bedrooms" else "800 x 1000mm Portrait"),
                            (rb, "800 x 1000mm Portrait")):
                q = polar(c, r, lo + math.degrees(300.0 / r))
                items.append(fam("Wall Art", kind, q["x"], q["y"], 1500, level=level))   # hosted on the party wall
                q = polar(c, r, hi - math.degrees(200.0 / r))
                items.append(fam("AC Unit - Wall Split", "3.5 kW", q["x"], q["y"], 2600, rotation=hi, level=level))
                q = polar(c, r, (lo + hi) / 2)
                items.append(fam("Supply Diffuser", "600 x 600mm Square", q["x"], q["y"],
                                 heights[level] - 320, level=level))
        steps.append(("Crescent: furnish the {} of all 30 houses".format(label), items))

    plant = [fam("Condenser Unit", "10 kW", *xy(at(i, r_back - 1500)), z=15000, rotation=ang(i) + 90)
             for i in range(houses)]
    plant += [fam("AHU - Air Handling Unit", "12000 m3/h", *xy(polar(c, (r_front + r_back) / 2, a)), z=15000,
                  rotation=a) for a in (a0 + step, a1 - step)]
    runs = []
    for level, h in heights.items():
        z = ELEVATION[level] + h - 700          # duct points are absolute elevations
        pts = [polar(c, r_back - 1800, a0 + step * (k + 0.5)) for k in range(houses)]
        runs += [duct(dict(pts[k], z=z), dict(pts[k + 1], z=z), 500, 300, level)
                 for k in range(houses - 1)]
    riser = polar(c, r_back - 1800, a0 + step * 0.5)
    runs.append(duct(dict(riser, z=500), dict(riser, z=15000), 600, 600, GROUND))
    trees = [fam("Tree - Plane", "14m", *xy(polar(c, 45000, a))) for a in (35, 60, 90, 120, 145)]
    steps.append(("Crescent: rooftop condensers and air handlers, riser and supply ducts, plane trees",
                  plant + runs + trees))
    return steps


def palace_interior(x0, x1, kc):
    """Divans, carpets, Iznik tiles, calligraphy, lanterns, the throne, kitchens and the court."""
    steps = []
    hall = []
    for k in range(3):
        hx = 212000 + 12000 * k
        cx = hx + 6000
        hall += [fam("Carpet", "6000 x 9000mm Hereke", cx, 30000, rotation=90),
                 fam("Divan", "6000 x 900mm Ottoman", cx, 35000, rotation=0),
                 fam("Divan", "6000 x 900mm Ottoman", hx + 1000, 30000, rotation=270),
                 fam("Divan", "6000 x 900mm Ottoman", hx + 11000, 30000, rotation=90),
                 fam("Low Table", "Brass Tray", cx, 30000),
                 fam("Lantern", "Ottoman Brass", cx, 30000, 6500),
                 fam("AC Unit - Floor Console", "3.5 kW", cx - 4000, 24700, rotation=180)]
        hall += [fam("Wall Art", "2000 x 1500mm Iznik Tile Panel", x, 35600, 1200) for x in (cx - 3000, cx, cx + 3000)]
        hall += [fam("Wall Art", "2000 x 1500mm Iznik Tile Panel", x, 30000 + t, 1200)
                 for x in (hx + 400, hx + 11600) for t in (-3000, 3000)]
        hall += [fam("Wall Art", "2400 x 800mm Calligraphy", x, 35600, 4500) for x in (cx - 3000, cx + 3000)]
        hall.append(door(cx, 24000, "1100 x 2800mm Panelled"))
    steps.append(("Palace: Council Hall - divans, Hereke carpets, Iznik tiles, calligraphy, lanterns", hall))

    kiosk = [fam("Carpet", "6000 x 9000mm Hereke", kc[0], kc[1]),
             fam("Low Table", "Brass Tray", kc[0], kc[1]),
             fam("Lantern", "Ottoman Brass", kc[0], kc[1], 4500),
             fam("Fountain", "Octagonal Marble", kc[0] + 16000, 0)]
    for k in range(8):
        a = 22.5 + 45 * k
        if k in (2, 6):
            continue
        q = polar(kc, 5800, a)
        kiosk.append(fam("Divan", "3000 x 900mm Ottoman", q["x"], q["y"], rotation=a + 90))
        q = polar(kc, 6450, a)
        kiosk.append(fam("Wall Art", "2000 x 1500mm Iznik Tile Panel", q["x"], q["y"], 1400))
    kiosk.append(door(*xy(polar(kc, 6600, 180)), size="1100 x 2800mm Panelled"))
    steps.append(("Palace: Baghdad Kiosk - divans round the octagon, tiled walls, a marble fountain", kiosk))

    throne = [fam("Throne", "Canopied Gilt", x1 - 2500, 0, rotation=270),
              fam("Carpet", "6000 x 9000mm Hereke", x1 - 2000, 0, rotation=90),
              fam("Lantern", "Ottoman Brass", x1 - 2000, 0, 6000)]
    court = [fam("Fountain", "Octagonal Marble", 265000, 0)]
    court += [fam("Tree - Cypress", "11m", x, y) for x in range(222000, 312000, 9000) for y in (-15000, 15000)]
    court += [fam("Tree - Plane", "14m", x, y) for x, y in ((240000, 0), (290000, 0))]
    steps.append(("Palace: the gilt throne at the Gate of Felicity; cypress walks and a fountain",
                  throne + court))

    kitchen = []
    for k in range(10):
        cx = 220000 + 10000 * k
        kitchen += [fam("Kitchen Range", "Cast Iron", cx, -46500, rotation=180),
                    fam("Work Table", "Scrubbed Pine", cx, -41500, rotation=0),
                    fam("Lantern", "Ottoman Brass", cx, -42000, 5000)]
    kitchen.append(duct(p(216000, -46000, 6200), p(314000, -46000, 6200), 900, 600, system="Exhaust Air"))
    kitchen += [fam("Condenser Unit", "10 kW", x, -48600, rotation=180) for x in (250000, 280000)]
    steps.append(("Palace: ten kitchens - ranges, work tables, lanterns and an extract duct", kitchen))
    return steps


def xy(q):
    return q["x"], q["y"]


SETUP = [("Levels shared by all three buildings", [("create_level", {"levels": [
    {"name": GROUND, "elevation": 0}, {"name": FIRST, "elevation": 4500},
    {"name": SECOND, "elevation": 9000}]})])]

BUILDINGS = {"cathedral": cathedral, "crescent": crescent, "palace": palace}


def batched(calls):
    """Merge runs of place_family / create_room calls into one batch call each
    (place_families, create_rooms), at most 500 items per call."""
    batch_of = {"place_family": ("place_families", "instances"), "create_room": ("create_rooms", "rooms")}
    out, pending, kind = [], [], None

    def flush():
        for i in range(0, len(pending), 500):
            tool, key = batch_of[kind]
            out.append((tool, {key: pending[i:i + 500]}))
        del pending[:]

    for tool, args in calls:
        if tool in batch_of:
            if kind != tool and pending:
                flush()
            kind = tool
            pending.append(args)
            continue
        if pending:
            flush()
        out.append((tool, args))
    if pending:
        flush()
    return out


async def run(session, steps, delay, tally):
    for title, calls in steps:
        ok = failed = 0
        first_error = ""
        for tool, args in batched(calls):
            result = await session.call_tool(tool, args)
            text = text_of(result)
            if result.isError or '"errors"' in text:
                failed += 1
                first_error = first_error or text
            else:
                ok += 1
        tally[0] += ok
        tally[1] += failed
        mark = "x" if failed else "+"
        note = "  first error: " + short(first_error, 150) if failed else ""
        print("  [{}] {:<78} {:>3} call(s){}".format(mark, title, ok + failed, note))
        await asyncio.sleep(delay)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between steps")
    parser.add_argument("--only", choices=sorted(BUILDINGS))
    args = parser.parse_args()
    try:
        httpx.get(SIM + "/state", timeout=5)
    except httpx.HTTPError:
        sys.exit("The simulator is not running. Start it with: uv run python sim/revit_sim.py")
    httpx.get(SIM + "/reset", timeout=5)

    tally = [0, 0]
    errlog = open(os.path.join(STATE, "mcp-server.log"), "w", encoding="utf-8")
    async with stdio_client(server_params(), errlog=errlog) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await run(session, SETUP, args.delay, tally)
            for name, build in BUILDINGS.items():
                if args.only in (None, name):
                    print("\n=== {} ===".format(name.title()))
                    await run(session, build(), args.delay, tally)
            info = text_of(await session.call_tool("get_revit_model_info", {}))
    print("\n{} tool calls succeeded, {} failed.".format(*tally))
    print(short(info, 400))
    return tally[1] == 0


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
