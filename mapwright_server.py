#!/usr/bin/env python3
"""Mapwright: an MCP server for building maps in Draw Steel Codex.

Codex runs a Lua mod (mod/Main.lua) that long-polls this process over HTTP on
127.0.0.1:47800, runs each command inside the game and posts the result back.
This process is both the MCP server (stdio) and that HTTP bridge.

Coordinates are map tiles: x grows east, y grows NORTH (up on screen).
"""
from __future__ import annotations

import functools
import io
import math
import json
import os
import queue
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

from PIL import Image as PILImage, ImageDraw, ImageFont
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
HOST = "127.0.0.1"
PORT = int(os.environ.get("MAPWRIGHT_PORT", "47800"))
LONG_POLL_SECONDS = 15
PROTON_PREFIX = Path(os.path.expanduser(
    os.environ.get("MAPWRIGHT_PROTON_PREFIX", "~/.steam/steam/steamapps/compatdata/2902740/pfx")
))
DOCS_DIR = Path(os.path.expanduser(os.environ.get(
    "MAPWRIGHT_DOCS_DIR",
    "~/.steam/steam/steamapps/common/Draw Steel Codex/mcp-server/lua-api-docs",
)))
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
# Mapwright coordinates put GRID LINES on integers: tile (x, y) spans
# (x, y)-(x+1, y+1), and Codex's tile index for it is (x, y). Codex world
# coordinates put tile CENTRES on integers, so world = mapwright - 0.5.
# Map bounds from Codex are tile indices (x2/y2 exclusive), which are exactly
# the grid-line extents in Mapwright coordinates.
GRID_OFFSET = 0.5


def to_world(v: float) -> float:
    return float(v) - GRID_OFFSET


def from_world(v: float | None) -> float | None:
    return None if v is None else round(float(v) + GRID_OFFSET, 4)


def objects_from_world(items: Any) -> Any:
    """Shift x/y of object records (from Codex) into Mapwright coordinates."""
    if isinstance(items, list):
        for o in items:
            if isinstance(o, dict) and "x" in o and "y" in o:
                o["x"], o["y"] = from_world(o["x"]), from_world(o["y"])
    return items


def bounds_from_world(b: Any) -> Any:
    if isinstance(b, dict) and "x1" in b:
        return {k: from_world(v) for k, v in b.items()}
    return b


def log(msg: str) -> None:
    # stdout is the MCP channel: log to stderr only.
    print(f"[mapwright] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# HTTP bridge (Codex polls us)
# --------------------------------------------------------------------------
class Bridge:
    def __init__(self) -> None:
        self.pending: queue.Queue[dict] = queue.Queue()
        self.waiters: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.last_poll: float | None = None
        self.current_gen: str | None = None
        self.seen_gens: set[str] = set()
        self.start_error: str | None = None

    # ---- called by the MCP tools ----
    def call(self, cmd: str, args: dict | None = None, timeout: float = 30) -> Any:
        if cmd == "draw_geometry" and args is not None:
            args = _guard_floor_op(args)
        if self.start_error:
            raise RuntimeError(f"bridge not running: {self.start_error}")
        if not self.connected():
            raise RuntimeError(
                "Codex is not connected. Make sure Codex is running, you are in a game "
                "with the Mapwright mod enabled, and nothing else is using port "
                f"{PORT}."
            )
        cid = uuid.uuid4().hex
        w = {"event": threading.Event(), "response": None}
        with self.lock:
            self.waiters[cid] = w
        self.pending.put({"id": cid, "cmd": cmd, "args": strip_none(args or {})})
        try:
            if not w["event"].wait(timeout):
                raise TimeoutError(f"Codex did not answer '{cmd}' within {timeout}s")
        finally:
            with self.lock:
                self.waiters.pop(cid, None)
        resp = w["response"]
        if not resp.get("ok"):
            raise RuntimeError(f"Codex error in '{cmd}': {resp.get('error')}")
        return resp.get("result")

    def connected(self) -> bool:
        return self.last_poll is not None and time.time() - self.last_poll < LONG_POLL_SECONDS + 10

    # ---- called by the HTTP handler ----
    def next_command(self, gen: str) -> dict:
        self.last_poll = time.time()
        if gen not in self.seen_gens:  # a fresh mod load takes over
            self.seen_gens.add(gen)
            self.current_gen = gen
            log(f"Codex connected (mod load {gen})")
        if gen != self.current_gen:
            return {"id": None, "stop": True}
        try:
            cmd = self.pending.get(timeout=LONG_POLL_SECONDS)
        except queue.Empty:
            return {"id": None}
        if gen != self.current_gen:
            self.pending.put(cmd)  # a newer mod load arrived while we waited
            return {"id": None, "stop": True}
        return cmd

    def deliver(self, data: dict) -> None:
        with self.lock:
            w = self.waiters.get(data.get("id"))
        if w:
            w["response"] = data
            w["event"].set()


BRIDGE = Bridge()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # silence default access log
        pass

    def _json(self, code: int, obj: Any) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/next"):
            gen = (parse_qs(urlparse(self.path).query).get("gen") or [""])[0]
            return self._json(200, BRIDGE.next_command(gen))
        if self.path.startswith("/status"):
            return self._json(200, {"connected": BRIDGE.connected()})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            data = {}
        if self.path.startswith("/result"):
            BRIDGE.deliver(data)
            return self._json(200, {"received": True})
        if self.path.startswith("/call"):  # handy for curl debugging
            try:
                result = BRIDGE.call(data.get("cmd"), data.get("args"), float(data.get("timeout", 30)))
                return self._json(200, {"ok": True, "result": result})
            except Exception as e:  # noqa: BLE001
                return self._json(200, {"ok": False, "error": str(e)})
        self._json(404, {"error": "not found"})


def start_bridge() -> None:
    try:
        server = ThreadingHTTPServer((HOST, PORT), _Handler)
    except OSError as e:
        BRIDGE.start_error = f"cannot listen on {HOST}:{PORT} ({e}); is another Mapwright running?"
        log(BRIDGE.start_error)
        return
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True, name="mapwright-bridge").start()
    log(f"bridge listening on http://{HOST}:{PORT}")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def strip_none(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: strip_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [strip_none(v) for v in obj]
    return obj


def win_to_linux(path: str) -> Path:
    """C:/users/... -> <prefix>/drive_c/users/...; Z:/foo -> /foo."""
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", path)
    if not m:
        return Path(path)
    drive, rest = m.group(1).lower(), m.group(2).replace("\\", "/")
    if drive == "z":
        return Path("/" + rest)
    return PROTON_PREFIX / f"drive_{drive}" / rest


def linux_to_win(path: str | Path) -> str:
    """A Linux path as Codex (under Proton) sees it: drive_c -> C:, else Z:."""
    p = Path(path).expanduser().resolve()
    drive_c = (PROTON_PREFIX / "drive_c").resolve()
    try:
        rel = p.relative_to(drive_c)
        return "C:\\" + str(rel).replace("/", "\\")
    except ValueError:
        return "Z:" + str(p).replace("/", "\\")


def flatten(points: list[list[float]]) -> list[float]:
    out: list[float] = []
    for p in points:
        if len(p) != 2:
            raise ValueError(f"each point must be [x, y], got {p!r}")
        out.extend([to_world(p[0]), to_world(p[1])])
    return out


def dumps(obj: Any) -> str:
    return json.dumps(obj, indent=1, default=str)


def wait_for_image(folder: Path, timeout: float = 8.0) -> Path:
    """Wait until a frame file appears in folder and stops growing."""
    deadline = time.time() + timeout
    last_size = -1
    while time.time() < deadline:
        files = sorted(folder.glob("*.jpg")) + sorted(folder.glob("*.png"))
        if files:
            size = files[0].stat().st_size
            if size > 0 and size == last_size:
                return files[0]
            last_size = size
        time.sleep(0.15)
    raise TimeoutError(f"no frame written to {folder}")


def encode(img: PILImage.Image, max_size: int) -> Image:
    img = img.convert("RGB")
    if max(img.size) > max_size:
        img.thumbnail((max_size, max_size), PILImage.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return Image(data=buf.getvalue(), format="jpeg")


def draw_grid(img: PILImage.Image, to_px, rect: dict, label_every: int = 5) -> None:
    """Overlay tile grid lines and coordinate labels (tile coords, y up)."""
    d = ImageDraw.Draw(img, "RGBA")
    x1, y1, x2, y2 = (int(rect[k]) for k in ("x1", "y1", "x2", "y2"))
    px_per_tile = abs(to_px(1, 0)[0] - to_px(0, 0)[0])
    font = ImageFont.truetype(FONT_PATH, max(10, min(18, int(px_per_tile * 0.45))))
    for x in range(x1, x2 + 1):
        major = x % label_every == 0
        px, _ = to_px(x, 0)
        d.line([(px, 0), (px, img.height)], fill=(255, 255, 255, 110 if major else 45), width=1)
    for y in range(y1, y2 + 1):
        major = y % label_every == 0
        _, py = to_px(0, y)
        d.line([(0, py), (img.width, py)], fill=(255, 255, 255, 110 if major else 45), width=1)
    for x in range(x1, x2 + 1):
        if x % label_every == 0:
            px, _ = to_px(x, 0)
            d.text((px + 2, 2), str(x), fill=(255, 255, 0, 230), font=font, stroke_width=2, stroke_fill=(0, 0, 0, 230))
    for y in range(y1, y2 + 1):
        if y % label_every == 0:
            _, py = to_px(0, y)
            d.text((2, py + 1), str(y), fill=(0, 255, 255, 230), font=font, stroke_width=2, stroke_fill=(0, 0, 0, 230))


def rect_perimeter_paths(x1: float, y1: float, x2: float, y2: float,
                         gaps: list[tuple[float, float]]) -> list[list[list[float]]]:
    """Walls around a rectangle as polylines, leaving gaps.

    The perimeter is walked counter-clockwise from (x1, y1); a gap is an
    interval (s0, s1) of distance along it. Returns open polylines (or the
    closed loop when there are no gaps, with the start repeated).
    """
    corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]
    seg_len = [abs(x2 - x1), abs(y2 - y1), abs(x2 - x1), abs(y2 - y1)]
    total = sum(seg_len)

    def point_at(s: float) -> list[float]:
        s = max(0.0, min(total, s))
        for i, L in enumerate(seg_len):
            if s <= L or i == 3:
                (ax, ay), (bx, by) = corners[i], corners[i + 1]
                t = 0 if L == 0 else s / L
                return [ax + (bx - ax) * t, ay + (by - ay) * t]
            s -= L
        return list(corners[0])

    cum = [0.0]
    for L in seg_len:
        cum.append(cum[-1] + L)
    if not gaps:
        return [[list(c) for c in corners]]
    gaps = sorted((max(0.0, a), min(total, b)) for a, b in gaps)
    # Rotate the walk to start at the end of the first gap so one wall run
    # can wrap past the starting corner.
    spans: list[tuple[float, float]] = []
    for i, (a, b) in enumerate(gaps):
        na = gaps[(i + 1) % len(gaps)][0] + (total if i == len(gaps) - 1 else 0)
        if na - b > 1e-6:
            spans.append((b, na))
    paths = []
    for s0, s1 in spans:
        pts = [point_at(s0 % total if s0 < total else s0 - total)]
        for c in cum[1:5] + [total + v for v in cum[1:4]]:
            if s0 < c < s1:
                pts.append(point_at(c % total))
        pts.append(point_at(s1 - total if s1 > total else s1))
        paths.append(pts)
    return paths


# --------------------------------------------------------------------------
# MCP server
# --------------------------------------------------------------------------
INSTRUCTIONS = """\
Mapwright builds maps in Draw Steel Codex (a VTT) through a Lua bridge mod.

Coordinates: integers are GRID LINES. Tile (x, y) is the square from (x, y) to
(x+1, y+1); its centre is (x+0.5, y+0.5). x grows east (right), y grows NORTH
(up on screen). Draw walls and room corners on integers so they follow the
grid; put props at tile centres. get_state shows the map bounds.

Workflow:
1. get_state to see the current map/floors (or create_map for a new one).
2. list_assets to find asset ids: 'floors' (floor tiles), 'walls' (use
   visible walls for art; 'invisible' walls are rules-only barriers; 'door'
   walls are openable), 'objects' (props; components such as Light are listed),
   'terrain' (ground fills).
3. Build with build_floorplan (a whole floor from rectangles, walls traced),
   build_dungeon (rooms plus routed corridors) or build_room / paint_floor /
   draw_walls / add_door / set_elevation. Each drawing call is one undo step
   (undo). Avoid erase on a real map: erases stay in the map for good.
   Furnish with furnish_room (props along walls, in corners, centred, in a
   grid or scattered, kept out of doorways; items may be furnishing groups
   such as a table with chairs or a bed with nightstands, see place_group),
   then light_room (wall, ceiling or floor lights, spaced by their radius),
   or place_objects. measure_objects gives props' real size, since names like
   '_2x1' are often wrong. Rotation is counter-clockwise. Hanging props get
   "elevation". Props are removed with undo_placement or delete_objects, not
   undo.
4. Check your work with screenshot: mode='map' renders the map itself (lit, no
   UI, no tokens) cropped to a region, with grid=True overlaying tile
   coordinates (x labels in yellow along the top, y labels in cyan on the
   left); mode='view' grabs the live Codex screen (UI, grid, tokens) after
   framing the camera.
5. Rules and atmosphere: add_zone marks Draw Steel terrain (difficult
   terrain, water, lava, darkness...); set_lighting sets time of day and
   light colours. Storeys: create_floor (goes under the roof floor),
   add_stairs between storeys, add_teleporter for ladders and portals (any
   floor or map), build_roof over a building, set_floor_properties.
   NPCs: place_npcs puts bestiary creatures on the map as tokens (e.g.
   "Civilian" into the "Non-Combatants" party); list_bestiary, list_parties,
   list_tokens, delete_tokens.
6. Asset library: get_asset / update_asset / duplicate_asset / create_asset
   (from an image file) / delete_asset for objects, walls and tilesheets.
   Prefer duplicate_asset over editing shared assets in place.
run_lua is an escape hatch; lua_docs searches the engine's Lua API docs.
"""

mcp = MCPServer("mapwright", instructions=INSTRUCTIONS)
_register_tool = mcp.tool


def _tool(**kwargs):
    """mcp.tool, but errors reach the agent: the SDK shows only 'Error executing tool X' for anything
    that is not a ToolError, which hides Codex's Lua errors and our own validation messages."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            try:
                return fn(*a, **kw)
            except ToolError:
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced to the agent as the tool's error
                raise ToolError(f"{type(exc).__name__}: {exc}") from exc
        return _register_tool(**kwargs)(wrapper)
    return deco


mcp.tool = _tool  # type: ignore[method-assign]

Point = list[float]


@mcp.tool(structured_output=False)
def get_state() -> str:
    """Current map (id, name, bounds in grid coordinates, floors with ids), current floor and camera."""
    st = BRIDGE.call("get_state")
    cam = st.get("camera") if isinstance(st, dict) else None
    if cam:
        cam["x"], cam["y"] = from_world(cam.get("x")), from_world(cam.get("y"))
        cam["bounds"] = bounds_from_world(cam.get("bounds"))
    return dumps(st)


@mcp.tool(structured_output=False)
def list_maps() -> str:
    """List all maps in the game (id, name, tile bounds)."""
    return dumps(BRIDGE.call("list_maps"))


@mcp.tool(structured_output=False)
def create_map(name: str, switch: bool = True) -> str:
    """Create a new empty map (default 51x51 tiles, centred on 0,0) and switch to it."""
    return dumps(BRIDGE.call("create_map", {"name": name, "switch": switch}))


@mcp.tool(structured_output=False)
def change_map(map_id: str, floor_id: str | None = None) -> str:
    """Switch the view to another map (and optionally a floor)."""
    return dumps(BRIDGE.call("change_map", {"mapid": map_id, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def list_assets(
    kind: Literal["floors", "walls", "objects", "terrain", "tilesheets", "biomes", "brushes"],
    query: str | None = None,
    limit: int = 40,
    visible_only: bool = False,
) -> str:
    """Search the asset library. query matches all words against name/keywords/components (case-insensitive).
    floors = building floor tiles (for paint_floor); walls = wall types (visible_only hides rules-only
    invisible walls; door=true means openable); objects = props (components list e.g. Light);
    terrain = ground tilesheets (for fill_terrain / paint_floor with terrain=True)."""
    return dumps(BRIDGE.call("list_assets", {
        "kind": kind, "query": query, "limit": limit, "visibleOnly": visible_only,
    }))


@mcp.tool(structured_output=False)
def paint_floor(
    polygon: list[Point],
    tile_id: str,
    terrain: bool = False,
    floor_id: str | None = None,
) -> str:
    """Fill a polygon (list of [x, y] tile corners) with a floor tilesheet.
    terrain=True paints on the Ground layer (outdoor ground) instead of the Building layer."""
    return dumps(BRIDGE.call("draw_geometry", {
        "points": [flatten(polygon)], "tileid": tile_id, "terrain": terrain or None, "floorid": floor_id,
    }))


@mcp.tool(structured_output=False)
def draw_walls(
    path: list[Point],
    wall_id: str,
    closed: bool = False,
    height: float | None = None,
    floor_id: str | None = None,
) -> str:
    """Draw walls along a polyline of [x, y] tile points. closed=True joins the last point to the first.
    height is in tiles (omit for full height)."""
    return dumps(BRIDGE.call("draw_geometry", {
        "points": [flatten(path)], "wallid": wall_id, "closed": closed,
        "wallheight": height, "floorid": floor_id,
    }))


@mcp.tool(structured_output=False)
def add_door(
    start: Point,
    end: Point,
    wall_id: str,
    open: bool = False,
    locked: bool = False,
    secret: bool = False,
    floor_id: str | None = None,
) -> str:
    """Place a door segment from start to end using an openable wall type (list_assets kind='walls', door=true).
    Leave a gap in the surrounding walls for it (build_room does this for you)."""
    return dumps(BRIDGE.call("draw_geometry", {
        "points": [flatten([start, end])], "wallid": wall_id, "closed": False,
        "doorOpen": open, "doorLocked": locked, "doorSecret": secret, "floorid": floor_id,
    }))


@mcp.tool(structured_output=False)
def build_room(
    x1: float, y1: float, x2: float, y2: float,
    floor_tile_id: str | None = None,
    wall_id: str | None = None,
    doors: list[dict] | None = None,
    door_wall_id: str | None = None,
    floor_id: str | None = None,
) -> str:
    """Build a rectangular room from corner (x1,y1) to (x2,y2): floor tiles, walls around it, and doors.
    doors: list of {"side": "north"|"south"|"east"|"west", "offset": tiles from the west/south end of
    that side (default: centred), "width": tiles (default 2), "open"/"locked"/"secret": bool}.
    Door gaps are left in the walls; if door_wall_id is given a door is placed in each gap."""
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    w, h = x2 - x1, y2 - y1
    results: dict[str, Any] = {}
    if floor_tile_id:
        results["floor"] = BRIDGE.call("draw_geometry", {
            "points": [flatten([[x1, y1], [x2, y1], [x2, y2], [x1, y2]])],
            "tileid": floor_tile_id, "floorid": floor_id,
        })
    gaps: list[tuple[float, float]] = []
    door_segments = []
    for d in doors or []:
        side = d.get("side", "south")
        width = float(d.get("width", 2))
        length = w if side in ("north", "south") else h
        offset = float(d.get("offset", (length - width) / 2))
        # distance along the CCW perimeter walk from (x1,y1): S, E, N (west->east reversed), W
        if side == "south":
            s0 = offset
            a, b = [x1 + offset, y1], [x1 + offset + width, y1]
        elif side == "east":
            s0 = w + offset
            a, b = [x2, y1 + offset], [x2, y1 + offset + width]
        elif side == "north":
            s0 = w + h + (w - offset - width)
            a, b = [x1 + offset, y2], [x1 + offset + width, y2]
        elif side == "west":
            s0 = 2 * w + h + (h - offset - width)
            a, b = [x1, y1 + offset], [x1, y1 + offset + width]
        else:
            raise ValueError(f"bad door side {side!r}")
        gaps.append((s0, s0 + width))
        door_segments.append((a, b, d))
    if wall_id:
        paths = rect_perimeter_paths(x1, y1, x2, y2, gaps)
        results["walls"] = [
            BRIDGE.call("draw_geometry", {
                "points": [flatten(p)], "wallid": wall_id, "closed": False, "floorid": floor_id,
            }) for p in paths
        ]
    if door_wall_id:
        results["doors"] = [
            BRIDGE.call("draw_geometry", {
                "points": [flatten([a, b])], "wallid": door_wall_id, "closed": False,
                "doorOpen": d.get("open", False), "doorLocked": d.get("locked", False),
                "doorSecret": d.get("secret", False), "floorid": floor_id,
            }) for a, b, d in door_segments
        ]
    results["door_segments"] = [{"from": a, "to": b} for a, b, _ in door_segments]
    return dumps(results)


def _guard_floor_op(args: dict) -> dict:
    """Codex applies every op with floor=true and closed=true (both default to true) as a floor op,
    and its floor code does polygons.ContainsKey(op.tileid): with no tileid that throws a null-key
    exception every time the floor is rebuilt, e.g. on every door toggle, forever, because ops cannot
    be deleted. So: ops that draw no floor say floor=false, and floor erases carry a real tileid (an
    erase clears every tilesheet, its own included)."""
    args = dict(args)
    if args.get("tileid") or args.get("solid"):
        return args
    if args.get("erase") and args.get("floor", True) and args.get("closed", True):
        res = BRIDGE.call("list_assets", {"kind": "floors", "query": None, "limit": 1, "visibleOnly": False})
        items = (res or {}).get("items") or []
        if not items:
            raise ToolError("a floor erase needs a floor tilesheet id and the library has none")
        args["tileid"] = items[0]["id"]
        args["floor"] = True
    else:
        args["floor"] = False
    return args


@mcp.tool(structured_output=False)
def erase(
    polygon: list[Point],
    what: Literal["walls", "floor", "all", "invisible_walls"] = "all",
    floor_id: str | None = None,
) -> str:
    """Erase map geometry inside a polygon of [x, y] tile points: walls, floor tiles, or both."""
    args: dict[str, Any] = {"points": [flatten(polygon)], "erase": True, "floorid": floor_id}
    if what == "walls":
        args["walls"] = True
    elif what == "floor":
        args["floor"] = True
    elif what == "invisible_walls":
        args["walls"] = True
        args["eraseInvisibleOnly"] = True
    else:  # "all": the engine erases nothing unless walls/floor are named
        args["walls"] = True
        args["floor"] = True
    if what in ("walls", "invisible_walls"):
        args["floor"] = False
    return dumps(BRIDGE.call("draw_geometry", args))


@mcp.tool(structured_output=False)
def draw_geometry_raw(options: dict, floor_id: str | None = None) -> str:
    """Full-control pass-through to MapFloorLua:ExecutePolygonOperation. options keys: points (list of
    interleaved [x1,y1,x2,y2,...] paths), tileid, wallid, wallheight, erase, eraseInvisibleOnly, walls,
    floor, solid, closed, terrain, layer, fade, doorOpen, doorLocked, doorSecret."""
    opts = dict(options)
    if "points" in opts:
        opts["points"] = [[to_world(v) for v in path] for path in opts["points"]]
    return dumps(BRIDGE.call("draw_geometry", {**opts, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def set_elevation(
    shape: Literal["rectangle", "ellipse", "polygon"],
    height: float,
    add: bool = False,
    p1: Point | None = None,
    p2: Point | None = None,
    center: Point | None = None,
    radius: float | None = None,
    points: list[Point] | None = None,
    opacity: float = 1.0,
    floor_id: str | None = None,
) -> str:
    """Change terrain elevation (in tiles). rectangle uses p1/p2 corners, ellipse uses center+radius,
    polygon uses points. add=True raises/lowers by height; otherwise sets it. opacity 0-1 blends."""
    return dumps(BRIDGE.call("change_elevation", {
        "type": shape, "height": height, "add": add, "opacity": opacity,
        "p1": {"x": to_world(p1[0]), "y": to_world(p1[1])} if p1 else None,
        "p2": {"x": to_world(p2[0]), "y": to_world(p2[1])} if p2 else None,
        "center": {"x": to_world(center[0]), "y": to_world(center[1])} if center else None,
        "radius": radius, "floorid": floor_id,
        "points": [[to_world(p[0]), to_world(p[1])] for p in points] if points else None,
    }))


@mcp.tool(structured_output=False)
def sample_altitude(points: list[Point], floor_id: str | None = None) -> str:
    """Read the ground altitude of the tile containing each [x, y] point."""
    tiles = [[math.floor(p[0]), math.floor(p[1])] for p in points]
    res = BRIDGE.call("sample_altitude", {"points": tiles, "floorid": floor_id})
    for r, p in zip(res, points):
        r["x"], r["y"] = p[0], p[1]
    return dumps(res)


@mcp.tool(structured_output=False)
def fill_terrain(terrain_id: str | None) -> str:
    """Set the map's background terrain fill (a terrain tilesheet id from list_assets kind='terrain'); null clears it."""
    return dumps(BRIDGE.call("fill_terrain", {"terrainid": terrain_id}))


@mcp.tool(structured_output=False)
def place_objects(objects: list[dict], floor_id: str | None = None) -> str:
    """Place props. objects: list of {"asset_id": str, "x": float, "y": float, "rotation"?: degrees (counter-clockwise),
    "scale"?: float, "zorder"?: int, "elevation"?: tiles above the ground (hanging props such as
    chandeliers: 3), "components"?: {component name: {property: value}} to set on this instance only
    (e.g. {"Light": {"radius": 6}}, {"Teleporter": {"linkName": "cellar"}})}. x,y is where the prop's
    pivot goes: use a tile centre such as (3.5, 2.5) for a 1x1 prop. Returns the new instance ids."""
    specs = [{
        "assetid": o.get("asset_id") or o.get("assetid"), "x": to_world(o["x"]), "y": to_world(o["y"]),
        "rotation": o.get("rotation"), "scale": o.get("scale"), "zorder": o.get("zorder"),
        "elevation": o.get("elevation"), "components": o.get("components"),
    } for o in objects]
    res = BRIDGE.call("place_objects", {"objects": specs, "floorid": floor_id})
    objects_from_world(res.get("placed"))
    ids = [o["id"] for o in res.get("placed", []) if isinstance(o, dict) and o.get("id")]
    if ids:
        PLACEMENT_JOURNAL.append({"ids": ids, "floorid": res.get("floorid")})
    return dumps(res)


@mcp.tool(structured_output=False)
def list_map_objects(
    x1: float | None = None, y1: float | None = None, x2: float | None = None, y2: float | None = None,
    query: str | None = None, limit: int = 200, floor_id: str | None = None,
) -> str:
    """List objects placed on a floor, optionally within a rectangle and/or matching a name query."""
    rect = None
    if None not in (x1, y1, x2, y2):
        rect = {"x1": to_world(min(x1, x2)), "y1": to_world(min(y1, y2)),
                "x2": to_world(max(x1, x2)), "y2": to_world(max(y1, y2))}
    res = BRIDGE.call("list_map_objects", {"rect": rect, "query": query, "limit": limit, "floorid": floor_id})
    objects_from_world(res.get("items"))
    return dumps(res)


@mcp.tool(structured_output=False)
def update_objects(objects: list[dict], floor_id: str | None = None) -> str:
    """Move/rotate/scale placed objects. objects: list of {"id": str, "x"?, "y"?, "rotation"?, "scale"?, "zorder"?,
    "elevation"?: tiles, "components"?: {component name: {property: value}}} (as for place_objects)."""
    specs = []
    for o in objects:
        o = dict(o)
        if "x" in o:
            o["x"] = to_world(o["x"])
        if "y" in o:
            o["y"] = to_world(o["y"])
        specs.append(o)
    res = BRIDGE.call("update_objects", {"objects": specs, "floorid": floor_id})
    return dumps(objects_from_world(res))


@mcp.tool(structured_output=False)
def delete_objects(
    ids: list[str] | None = None,
    x1: float | None = None, y1: float | None = None, x2: float | None = None, y2: float | None = None,
    query: str | None = None,
    floor_id: str | None = None,
) -> str:
    """Delete placed objects: by instance id, or every object whose pivot lies in a rectangle and/or
    whose name matches query (at least one of ids, rectangle, query)."""
    ids = list(ids or [])
    if None not in (x1, y1, x2, y2) or query:
        found = json.loads(list_map_objects(x1, y1, x2, y2, query=query, limit=10000, floor_id=floor_id))
        ids += [o["id"] for o in found.get("items", [])]
    elif not ids:
        raise ValueError("give ids, a rectangle (x1, y1, x2, y2) or a query")
    if not ids:
        return dumps({"deleted": 0})
    return dumps(BRIDGE.call("delete_objects", {"ids": ids, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def frame_view(
    x1: float | None = None, y1: float | None = None, x2: float | None = None, y2: float | None = None,
    x: float | None = None, y: float | None = None, margin: float | None = None,
) -> str:
    """Move the user's camera: frame a rectangle (x1,y1,x2,y2), centre on (x,y), or with no args frame the whole map."""
    # FrameMapArea takes tile indices with x2/y2 exclusive: the same numbers as grid-line extents.
    res = BRIDGE.call("frame_view", {
        "x1": x1, "y1": y1, "x2": x2, "y2": y2,
        "x": to_world(x) if x is not None else None, "y": to_world(y) if y is not None else None,
        "margin": margin,
    })
    res["bounds"] = bounds_from_world(res.get("bounds"))
    return dumps(res)


@mcp.tool(structured_output=False)
def screenshot(
    mode: Literal["map", "view"] = "map",
    x1: float | None = None, y1: float | None = None, x2: float | None = None, y2: float | None = None,
    grid: bool = True,
    max_size: int = 1400,
) -> list:
    """Look at the map.
    mode='map': renders the current map (all visible floors, lit, no tokens/UI) and crops it to the tile
    rectangle x1,y1,x2,y2 if given. grid=True overlays tile lines with coordinate labels (x yellow along
    the top, y cyan on the left; y grows upward). Does not move the user's camera.
    mode='view': the live Codex screen as the user sees it (UI, grid, tokens, door icons). If a rectangle
    is given the camera is framed on it first; grid=True overlays the same labelled grid. Needs Codex in
    tabletop mode."""
    region = None if None in (x1, y1, x2, y2) else {
        "x1": min(x1, x2), "y1": min(y1, y2), "x2": max(x1, x2), "y2": max(y1, y2)}
    if mode == "view":
        if region:
            BRIDGE.call("frame_view", {**region, "settle": 0.6})
        res = BRIDGE.call("capture_view")
        path = wait_for_image(win_to_linux(res["folder"]))
        img = PILImage.open(path).convert("RGB")
        cb = bounds_from_world(res.get("bounds"))
        if grid and cb:
            # cameraBounds is the whole frame in world units (HUD panels draw over it).
            def view_px(x: float, y: float) -> tuple[float, float]:
                return ((x - cb["x1"]) / (cb["x2"] - cb["x1"]) * img.width,
                        (cb["y2"] - y) / (cb["y2"] - cb["y1"]) * img.height)
            span = max(cb["x2"] - cb["x1"], cb["y2"] - cb["y1"])
            rect = {"x1": math.floor(cb["x1"]), "y1": math.floor(cb["y1"]),
                    "x2": math.ceil(cb["x2"]), "y2": math.ceil(cb["y2"])}
            draw_grid(img, view_px, rect, label_every=1 if span <= 16 else (5 if span <= 80 else 10))
        return [dumps({"mode": "view", "camera_bounds": cb, "file": str(path)}), encode(img, max_size)]

    # map mode: render big enough that a cropped region still has detail
    res = BRIDGE.call("capture_map", {"maxDimension": 4096 if region else 2048}, timeout=60)
    path = win_to_linux(res["path"])
    img = PILImage.open(path).convert("RGB")
    # The preview runs from the centre of the first tile to the centre of the
    # last one, i.e. half a tile inside the map's grid-line extents on every
    # side (measured with walls drawn at x = -20, 0, 20).
    rb = res["bounds"]
    b = {"x1": rb["x1"] + 0.5, "y1": rb["y1"] + 0.5, "x2": rb["x2"] - 0.5, "y2": rb["y2"] - 0.5}
    W, H = img.size
    sx = W / (b["x2"] - b["x1"])
    sy = H / (b["y2"] - b["y1"])

    def to_px_full(x: float, y: float) -> tuple[float, float]:
        return ((x - b["x1"]) * sx, (b["y2"] - y) * sy)

    shown = region or b
    if region:
        left, top = to_px_full(region["x1"], region["y2"])
        right, bottom = to_px_full(region["x2"], region["y1"])
        img = img.crop((int(left), int(top), int(right), int(bottom)))
        # Upscale small crops so grid labels stay legible.
        if max(img.size) < 900:
            f = 900 / max(img.size)
            img = img.resize((int(img.width * f), int(img.height * f)), PILImage.LANCZOS)
    scale_x = img.width / (shown["x2"] - shown["x1"])
    scale_y = img.height / (shown["y2"] - shown["y1"])

    def to_px(x: float, y: float) -> tuple[float, float]:
        return ((x - shown["x1"]) * scale_x, (shown["y2"] - y) * scale_y)

    if grid:
        span = max(shown["x2"] - shown["x1"], shown["y2"] - shown["y1"])
        draw_grid(img, to_px, shown, label_every=1 if span <= 16 else (5 if span <= 80 else 10))
    info = {"mode": "map", "region": shown, "map_bounds": res["bounds"], "pixels_per_tile": round(scale_x, 1), "file": str(path)}
    return [dumps(info), encode(img, max_size)]


# ---------------------------------------------------------------- floors
@mcp.tool(structured_output=False)
def create_floor(
    name: str,
    parent_floor_id: str | None = None,
    properties: dict | None = None,
    below_floor_id: str | None = None,
    on_top: bool = False,
) -> str:
    """Add a floor (storey) to the current map, or with parent_floor_id a layer inside that floor.
    A new storey goes directly under the map's roof floor (new maps come with one), so a building
    reads ground floor, upper floors, roof; below_floor_id puts it under another floor instead, and
    on_top=True above everything. properties are floor fields (see set_floor_properties).
    Switch to it with change_map(map_id, floor_id). Connect storeys with add_stairs."""
    below = None
    if not parent_floor_id and not on_top:
        below = below_floor_id
        if below is None:
            roofs = [f for f in _floors() if f.get("roof")]
            below = roofs[-1]["id"] if roofs else None
    return dumps(BRIDGE.call("create_floor", {
        "name": name, "parentFloor": parent_floor_id, "properties": properties, "belowFloor": below},
        timeout=60))


def _floors() -> list[dict]:
    """The current map's storeys (not layers), bottom to top."""
    st = BRIDGE.call("get_state")
    floors = ((st or {}).get("currentMap") or {}).get("floors") or []
    return sorted([f for f in floors if f.get("isPrimaryLayer") and (f.get("floorIndex") or 0) >= 0],
                  key=lambda f: f["floorIndex"])


def _current_floor_id() -> str | None:
    return (BRIDGE.call("get_state") or {}).get("currentFloorId")


def _storey_of(floor_id: str | None) -> dict:
    """The storey a floor or layer id belongs to (the current floor when None)."""
    st = BRIDGE.call("get_state") or {}
    fid = floor_id or st.get("currentFloorId")
    allf = ((st.get("currentMap") or {}).get("floors")) or []
    f = next((f for f in allf if f["id"] == fid), None)
    if f is None:
        raise ValueError(f"no floor {fid} on the current map")
    if not f.get("isPrimaryLayer") and f.get("parentFloor"):
        f = next((g for g in allf if g["id"] == f["parentFloor"]), f)
    return f


@mcp.tool(structured_output=False)
def add_stairs(
    x1: float | None = None, y1: float | None = None, x2: float | None = None, y2: float | None = None,
    up: Literal["north", "south", "east", "west"] | None = None,
    path: list[Point] | None = None,
    width: float | None = None,
    cut_hole: bool = True,
    floor_id: str | None = None,
    up_floor_id: str | None = None,
    art_asset_id: str | None = None,
    art_up: Literal["north", "south", "east", "west"] = "north",
) -> str:
    """Connect two storeys with a staircase (Codex's markup stairs): tokens walking up the flight move
    to the floor above at its top edge, and the floor above gets a hole over the stairs' top
    (cut_hole). Give either a straight flight as the rectangle (x1,y1)-(x2,y2) (grid lines) climbing
    toward side `up`, or a centerline `path` of [x, y] points from the bottom to the top with a
    `width` in tiles (even widths: run the path along grid lines; odd: through tile centres).
    floor_id is the lower storey (default: current). The stairs lead to up_floor_id, by default the
    next storey up that is not a roof. The markup itself draws nothing: art_asset_id (a stairs prop,
    rectangle form only) is turned, scaled and centred over the flight. art_up: which way the top of
    the stairs points in that art at rotation 0 (top-down stairs art doesn't show it reliably, so
    check the result in a screenshot and flip it if needed). Art with its own Stairway component has
    that disabled, so only the markup moves tokens. With cut_hole off, leave the floor above open
    where the flight arrives."""
    lower = _storey_of(floor_id)
    if up_floor_id is None:
        above = [f for f in _floors() if f["floorIndex"] > lower["floorIndex"]]
        nonroof = [f for f in above if not f.get("roof")]
        if not above:
            raise ValueError("there is no floor above; create_floor first")
        target = nonroof[0] if nonroof else above[0]
        up_floor_id = target["id"] if target["id"] != above[0]["id"] else None
        target_name = target["description"]
    else:
        target_name = up_floor_id
    if path is None:
        if None in (x1, y1, x2, y2) or up is None:
            raise ValueError("give x1, y1, x2, y2 and up, or a path and width")
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        if up in ("north", "south"):
            width, cx = x2 - x1, (x1 + x2) / 2
            path = [[cx, y1], [cx, y2]] if up == "north" else [[cx, y2], [cx, y1]]
        else:
            width, cy = y2 - y1, (y1 + y2) / 2
            path = [[x1, cy], [x2, cy]] if up == "east" else [[x2, cy], [x1, cy]]
    if width is None:
        raise ValueError("a path needs a width")
    if not 1 <= width <= 8:
        raise ValueError("stairs are 1 to 8 tiles wide")
    res = BRIDGE.call("add_stairs", {
        "points": [to_world(v) for p in path for v in p], "width": width, "cutHole": cut_hole,
        "floorid": lower["id"], "upFloor": up_floor_id})
    res["leadsTo"] = target_name
    res["path"] = path
    res["width"] = width
    if art_asset_id:
        if up is None:
            raise ValueError("art_asset_id needs the rectangle form (x1, y1, x2, y2, up)")
        obj = stairs_art(art_asset_id, (x1, y1, x2, y2), up, art_up)
        placed = json.loads(place_objects([obj], floor_id=lower["id"]))
        res["art"] = {k: obj[k] for k in ("x", "y", "rotation", "scale") if k in obj}
        res["art"]["ids"] = [p.get("id") for p in placed.get("placed") or []]
    return dumps(res)


DIR_ANGLE = {"north": 0, "west": 90, "south": 180, "east": 270}


def fit_stairs_art(size: dict, rect: tuple, up: str, art_up: str) -> dict:
    """Rotation, scale and centre that lay stairs art over a flight rectangle: the art's width
    across the flight matches the flight's width, unless the art would then overrun the flight's
    length by more than 10% (then its length matches). size: measure_sizes entry."""
    x1, y1, x2, y2 = rect
    rot = (DIR_ANGLE[up] - DIR_ANGLE[art_up]) % 360
    along_art = size["h"] if art_up in ("north", "south") else size["w"]
    across_art = size["w"] if art_up in ("north", "south") else size["h"]
    flight_len = (y2 - y1) if up in ("north", "south") else (x2 - x1)
    flight_w = (x2 - x1) if up in ("north", "south") else (y2 - y1)
    k = flight_w / across_art
    if along_art * k > flight_len * 1.1:
        k = flight_len / along_art
    return {"x": (x1 + x2) / 2, "y": (y1 + y2) / 2, "rotation": rot,
            "scale": round(size["default_scale"] * k, 4)}


def stairs_art(asset_id: str, rect: tuple, up: str, art_up: str) -> dict:
    size = measure_sizes([asset_id]).get(asset_id, {})
    if "w" not in size:
        raise ValueError(f"could not measure the stairs art {asset_id}: {size}")
    obj = {"asset_id": asset_id, **fit_stairs_art(size, rect, up, art_up)}
    asset = BRIDGE.call("asset_get", {"kind": "object", "id": asset_id}) or {}
    if any(c.get("name") == "Stairway" for c in (asset.get("components") or {}).values()):
        obj["components"] = {"Stairway": {"disabled": True}}
    return centre_to_pivot([obj])[0]


@mcp.tool(structured_output=False)
def add_teleporter(
    x: float, y: float,
    link_name: str,
    asset_id: str | None = None,
    trigger: str | None = None,
    entire_party: bool | None = None,
    floor_id: str | None = None,
) -> str:
    """Place a teleporter: tokens using it go to the other teleporters with the same link_name, on any
    floor or any map (ladders, trapdoors, portals, a stairwell between distant floors; several with
    one name offer a choice). asset_id: an object with a Teleporter component (default: the library's
    invisible markup 'Teleporter'). trigger: how it fires, e.g. 'move' (walking onto it; the default)
    or as the component offers. entire_party moves the whole party. Place the matching teleporter(s)
    with the same link_name on the destination floor or map (change_map there first, or floor_id)."""
    if asset_id is None:
        found = BRIDGE.call("list_assets", {"kind": "objects", "query": "teleporter", "limit": 50})
        cands = [i for i in (found or {}).get("items", []) if "Teleporter" in (i.get("components") or [])]
        cands.sort(key=lambda i: ("markup" not in (i.get("keywords") or ""), i.get("name") != "Teleporter"))
        if not cands:
            raise ValueError("no object with a Teleporter component in the library; pass asset_id")
        asset_id = cands[0]["id"]
    comp: dict[str, Any] = {"linkName": link_name}
    if trigger is not None:
        comp["trigger"] = trigger
    if entire_party is not None:
        comp["entireParty"] = entire_party
    res = json.loads(place_objects([{"asset_id": asset_id, "x": x, "y": y, "components": {"Teleporter": comp}}],
                                   floor_id=floor_id))
    res["link_name"] = link_name
    res["asset_id"] = asset_id
    return dumps(res)


@mcp.tool(structured_output=False)
def build_roof(
    tile_id: str,
    areas: list[dict] | None = None,
    polygons: list[list[Point]] | None = None,
    overhang: int = 0,
    roof_floor_id: str | None = None,
) -> str:
    """Cover a building with a roof: paints the footprint on the map's roof floor, which Codex shows
    from outside and hides over creatures inside. areas: rectangles {"x1","y1","x2","y2"} (grid
    lines, e.g. the same areas as build_floorplan), polygons: lists of [x, y] points; overhang grows
    rectangles by that many tiles. tile_id: a floor tilesheet (shingles, thatch, slate...; make one
    with create_asset if the library has none). The roof floor is the map's floor with roof=true
    (new maps have one named Roof), created on top if missing. For the ceiling of a storey use
    set_floor_properties(ceiling='yes'|'no'|'auto')."""
    if not areas and not polygons:
        raise ValueError("give areas or polygons")
    if roof_floor_id is None:
        roofs = [f for f in _floors() if f.get("roof")]
        if roofs:
            roof_floor_id = roofs[-1]["id"]
        else:
            made = json.loads(create_floor("Roof", properties={"roof": True}, on_top=True))
            roof_floor_id = made["id"]
    shapes = [list(p) for p in polygons or []]
    for a in areas or []:
        ax1, ax2 = sorted((a["x1"], a["x2"]))
        ay1, ay2 = sorted((a["y1"], a["y2"]))
        ax1, ay1, ax2, ay2 = ax1 - overhang, ay1 - overhang, ax2 + overhang, ay2 + overhang
        shapes.append([[ax1, ay1], [ax2, ay1], [ax2, ay2], [ax1, ay2]])
    for poly in shapes:
        paint_floor(poly, tile_id, floor_id=roof_floor_id)
    return dumps({"roof_floor_id": roof_floor_id, "painted": len(shapes)})


@mcp.tool(structured_output=False)
def set_floor_properties(properties: dict, floor_id: str | None = None) -> str:
    """Edit a floor: description (name), invisible, locked, opacity (0-100), roof, canopy,
    ceiling ('auto'|'yes'|'no'), floorHeightInTiles, shadowCasting, shareLighting, shareVision..."""
    return dumps(BRIDGE.call("set_floor_properties", {"properties": properties, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def delete_floor(floor_id: str) -> str:
    """Delete a floor and its layers (everything drawn on it). Not the floor currently shown."""
    return dumps(BRIDGE.call("delete_floor", {"floorid": floor_id}))


# ---------------------------------------------------------------- lighting
@mcp.tool(structured_output=False)
def set_lighting(
    time_of_day_hours: float | None = None,
    ambient_light: float | None = None,
    underground_illumination: float | None = None,
    indoor_color: dict | None = None,
    outdoor_color: dict | None = None,
) -> str:
    """Read (no arguments) or change lighting. time_of_day_hours 0-24 (12 = noon light, evenings are
    warm and dark; it moves the game clock). ambient_light and underground_illumination are 0-1 and
    game-wide. indoor_color / outdoor_color {r,g,b} (0-1) tint this map's light. For light sources
    place objects with a Light component (list_assets kind='objects' query='light')."""
    return dumps(BRIDGE.call("lighting", {
        "timeOfDayHours": time_of_day_hours, "ambientLight": ambient_light,
        "undergroundIllumination": underground_illumination,
        "indoorColor": indoor_color, "outdoorColor": outdoor_color,
    }))


# ---------------------------------------------------------------- NPC tokens
def _tokens_from_world(tokens: list) -> list:
    for t in tokens or []:
        if isinstance(t, dict):
            t["x"], t["y"] = from_world(t.get("x")), from_world(t.get("y"))
    return tokens


@mcp.tool(structured_output=False)
def list_bestiary(query: str | None = None, limit: int = 40) -> str:
    """Search the game's bestiary (the creatures NPC tokens are made from: 'Civilian', 'Guard',
    monsters...) by name. Returns ids and names for place_npcs."""
    return dumps(BRIDGE.call("list_bestiary", {"query": query, "limit": limit}))


@mcp.tool(structured_output=False)
def list_parties() -> str:
    """The game's parties (e.g. Players, Allies, Enemies, Non-Combatants) with ids and member counts.
    NPCs placed into a party are controlled and grouped with it."""
    return dumps(BRIDGE.call("list_parties"))


@mcp.tool(structured_output=False)
def place_npcs(
    npcs: list[dict],
    party: str | None = None,
    floor_id: str | None = None,
    map_id: str | None = None,
) -> str:
    """Put NPC tokens on the map from the bestiary. npcs: [{"monster": bestiary id or name (e.g.
    "Civilian"), "x": float, "y": float (a tile centre such as 4.5, -0.5), "party"?: party name or id,
    "name"?: token name}]. party: the default party for all of them, by name or id (e.g.
    "Non-Combatants" for bystanders, "Enemies" for foes; see list_parties); without one a token is
    Director-controlled. Each NPC is its own initiative group. floor_id: the floor (default: current);
    map_id: another map (default: current). A taken tile (another token, even one deleted a moment
    ago) makes Codex use the nearest free one, and a token on stairs stands raised, so check the
    returned positions. Remove them with delete_tokens."""
    st = BRIDGE.call("get_state") or {}
    floor_index = None
    if floor_id:
        allf = ((st.get("currentMap") or {}).get("floors")) or []
        f = next((f for f in allf if f["id"] == floor_id), None)
        if f is None:
            raise ValueError(f"no floor {floor_id} on the current map")
        floor_index = f["floorIndex"]
    spawns = []
    for n in npcs:
        monster = n.get("monster") or n.get("monster_id") or n.get("asset_id")
        if not monster:
            raise ValueError("each npc needs a monster (bestiary id or name)")
        spawns.append({"monster": monster, "x": to_world(n["x"]), "y": to_world(n["y"]),
                       "party": n.get("party", party), "name": n.get("name")})
    res = BRIDGE.call("spawn_tokens", {"spawns": spawns, "floor": floor_index, "mapid": map_id}, timeout=60)
    _tokens_from_world(res.get("tokens"))
    return dumps(res)


@mcp.tool(structured_output=False)
def list_tokens(query: str | None = None, map_id: str | None = None) -> str:
    """Tokens on a map (default: current): id, name, position (tile centre), floor index, party.
    query filters by name or party name."""
    res = BRIDGE.call("list_tokens", {"query": query, "mapid": map_id})
    _tokens_from_world(res.get("tokens"))
    return dumps(res)


@mcp.tool(structured_output=False)
def delete_tokens(ids: list[str]) -> str:
    """Delete tokens (characters) by id, e.g. NPCs from place_npcs. Never delete player characters
    without the user's say-so."""
    return dumps(BRIDGE.call("delete_tokens", {"ids": ids}))


# ---------------------------------------------------------------- zones
def tiles_in_polygon(poly: list[Point]) -> list[list[int]]:
    """Tiles whose centre lies inside the polygon (Mapwright coordinates)."""
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    out = []
    n = len(poly)
    for ty in range(math.floor(min(ys)), math.ceil(max(ys))):
        for tx in range(math.floor(min(xs)), math.ceil(max(xs))):
            cx, cy = tx + 0.5, ty + 0.5
            inside = False
            j = n - 1
            for i in range(n):
                (ax, ay), (bx, by) = poly[i], poly[j]
                if (ay > cy) != (by > cy) and cx < ax + (cy - ay) * (bx - ax) / (by - ay):
                    inside = not inside
                j = i
            if inside:
                out.append([tx, ty])
    return out


@mcp.tool(structured_output=False)
def list_zone_types() -> str:
    """Draw Steel terrain zone types (Difficult Terrain, Water, Deep Water, Lava, Darkness,
    Concealing, Rocky, ...) with their rules flags and descriptions."""
    return dumps(BRIDGE.call("list_zone_types"))


@mcp.tool(structured_output=False)
def add_zone(
    zone_type: str,
    polygon: list[Point] | None = None,
    tiles: list[list[int]] | None = None,
    name: str | None = None,
    player_visible: bool = True,
    color: str | None = None,
    height: float | None = None,
    floor_id: str | None = None,
) -> str:
    """Mark terrain with rules: zone_type is a name or id from list_zone_types. Give a polygon of [x, y]
    corners (a rectangle is 4 corners; tiles whose centres fall inside are included) or explicit tile
    indices [[x, y], ...] (tile (x, y) spans x..x+1, y..y+1). color '#rrggbb' for the stripe overlay;
    height limits it to that many tiles above ground (omit for unlimited)."""
    locs = tiles or []
    if polygon:
        locs = locs + tiles_in_polygon(polygon)
    if not locs:
        raise ValueError("give a polygon or tiles")
    return dumps(BRIDGE.call("set_zone", {
        "zoneType": zone_type, "locs": locs, "name": name, "playerVisible": player_visible,
        "color": color, "height": height, "floorid": floor_id,
    }))


@mcp.tool(structured_output=False)
def list_zones(with_tiles: bool = False, floor_id: str | None = None) -> str:
    """List the terrain zones on a floor (id, type, name, tile count)."""
    return dumps(BRIDGE.call("list_zones", {"withTiles": with_tiles, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def remove_zone(zone_id: str, floor_id: str | None = None) -> str:
    """Delete a terrain zone."""
    return dumps(BRIDGE.call("remove_zone", {"zoneid": zone_id, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def check_tiles(points: list[Point]) -> str:
    """Rules check for the tiles containing each [x, y] point: is it difficult terrain?"""
    tiles = [[math.floor(p[0]), math.floor(p[1])] for p in points]
    res = BRIDGE.call("tile_rules", {"points": tiles})
    for r, p in zip(res, points):
        r["x"], r["y"] = p[0], p[1]
    return dumps(res)


# ---------------------------------------------------------------- prop journal
PLACEMENT_JOURNAL: list[dict] = []


@mcp.tool(structured_output=False)
def undo_placement(batches: int = 1) -> str:
    """Remove the props added by the last place_objects call(s) in this session (engine undo can't)."""
    removed = []
    for _ in range(max(0, batches)):
        if not PLACEMENT_JOURNAL:
            break
        entry = PLACEMENT_JOURNAL.pop()
        removed.append(BRIDGE.call("delete_objects", {"ids": entry["ids"], "floorid": entry["floorid"]}))
    return dumps({"removed": removed, "remaining_batches": len(PLACEMENT_JOURNAL)})


# ---------------------------------------------------------------- generation
def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _unit_edges(seg: list) -> set:
    """Unit grid edges along an axis-aligned segment [[x1,y1],[x2,y2]] (integers)."""
    (ax, ay), (bx, by) = [(int(round(p[0])), int(round(p[1]))) for p in seg]
    out = set()
    if ay == by:
        for x in range(min(ax, bx), max(ax, bx)):
            out.add(((x, ay), (x + 1, ay)))
    elif ax == bx:
        for y in range(min(ay, by), max(ay, by)):
            out.add(((ax, y), (ax, y + 1)))
    else:
        raise ValueError(f"segment {seg} is not horizontal or vertical")
    return out


def _chain_edges(edges: set) -> list[list[list[int]]]:
    """Join unit edges into polylines (straight runs merged), following corners."""
    adj: dict = {}
    for a, b in edges:
        adj.setdefault(a, []).append((a, b))
        adj.setdefault(b, []).append((a, b))
    left = set(edges)
    paths = []

    def walk(start):
        pts = [start]
        cur = start
        while True:
            nxt = next((e for e in adj[cur] if e in left), None)
            if nxt is None:
                break
            left.discard(nxt)
            cur = nxt[1] if nxt[0] == cur else nxt[0]
            pts.append(cur)
            if len(adj[cur]) != 2:  # stop at junctions and dead ends
                break
        return pts

    # Start at dead ends and junctions first so open chains are whole, then closed loops.
    starts = [v for v, es in adj.items() if len(es) != 2] + list(adj)
    for s in starts:
        while any(e in left for e in adj[s]):
            pts = walk(s)
            simple = [pts[0]]
            for i in range(1, len(pts) - 1):
                p, q, r = simple[-1], pts[i], pts[i + 1]
                if (q[0] - p[0]) * (r[1] - q[1]) != (q[1] - p[1]) * (r[0] - q[0]):
                    simple.append(q)
            simple.append(pts[-1])
            paths.append([list(p) for p in simple])
    return paths


def plan_floorplan(areas: list[dict], walls: list[list] | None = None, doors: list[dict] | None = None) -> dict:
    """Pure planner behind build_floorplan.
    areas: [{"x1","y1","x2","y2", "floor_tile_id"?}] rectangles (grid lines); their union is the floor.
    walls: extra interior wall segments [[x1,y1],[x2,y2]] (axis-aligned), e.g. between touching rooms.
    doors: [{"from": [x,y], "to": [x,y], "door": bool (default True; False = open gap)}] cut out of
      any wall. Returns {"floors": [(rect, tile)], "walls": [polyline], "doors": [door]}."""
    tiles = set()
    for a in areas:
        x1, x2 = sorted((int(a["x1"]), int(a["x2"])))
        y1, y2 = sorted((int(a["y1"]), int(a["y2"])))
        tiles |= {(x, y) for x in range(x1, x2) for y in range(y1, y2)}
    edges = set()
    for (x, y) in tiles:
        if (x, y - 1) not in tiles:
            edges.add(((x, y), (x + 1, y)))
        if (x, y + 1) not in tiles:
            edges.add(((x, y + 1), (x + 1, y + 1)))
        if (x - 1, y) not in tiles:
            edges.add(((x, y), (x, y + 1)))
        if (x + 1, y) not in tiles:
            edges.add(((x + 1, y), (x + 1, y + 1)))
    for w in walls or []:
        edges |= _unit_edges(w)
    for d in doors or []:
        cut = _unit_edges([d["from"], d["to"]])
        missing = cut - edges
        if missing:
            raise ValueError(f"door {d['from']}-{d['to']} is not on a wall (no wall along {sorted(missing)[:2]})")
        edges -= cut
    floors = [((a["x1"], a["y1"], a["x2"], a["y2"]), a.get("floor_tile_id")) for a in areas]
    return {"floors": floors, "walls": _chain_edges(edges), "doors": [d for d in doors or [] if d.get("door", True)]}


@mcp.tool(structured_output=False)
def build_floorplan(
    areas: list[dict],
    floor_tile_id: str,
    wall_id: str,
    door_wall_id: str | None = None,
    walls: list[list[list[int]]] | None = None,
    doors: list[dict] | None = None,
    floor_id: str | None = None,
) -> str:
    """Build a whole floor plan from overlapping/touching rectangles: rooms, halls and corridors merge
    into one floor, and walls are traced around the outline automatically (no walls between touching
    rectangles unless you add them).
    areas: [{"x1","y1","x2","y2" (grid lines), "floor_tile_id"?: str (default floor_tile_id)}], painted in
      order, so later areas paint over earlier ones (e.g. a dais or carpet of another tile).
    walls: extra interior walls as segments [[x1,y1],[x2,y2]] (horizontal or vertical).
    doors: [{"from": [x,y], "to": [x,y], "door"?: bool}] on any wall (outline or interior): the gap is cut
      and, unless "door": false (an open archway), a door is placed with door_wall_id.
    For non-rectangular rooms use paint_floor and draw_walls afterwards (cut their doorway with a door
    entry here)."""
    plan = plan_floorplan(areas, walls, doors)
    for (x1, y1, x2, y2), tile in plan["floors"]:
        paint_floor([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], tile or floor_tile_id, floor_id=floor_id)
    for path in plan["walls"]:
        draw_walls(path, wall_id, floor_id=floor_id)
    placed = []
    if door_wall_id:
        for d in plan["doors"]:
            add_door(d["from"], d["to"], door_wall_id, floor_id=floor_id)
            placed.append([d["from"], d["to"]])
    return dumps({"walls": plan["walls"], "doors": placed,
                  "note": "" if door_wall_id or not plan["doors"] else "no door_wall_id: doorways left open"})


# Rotation (degrees, counter-clockwise in Codex) that puts the back of a prop drawn with its back to
# the north (chairs, shelves: the usual top-down convention) against the given wall.
WALL_ROTATION = {"north": 0, "west": 90, "south": 180, "east": 270}


def _door_tiles(x1: int, y1: int, x2: int, y2: int, doors: list[dict], depth: int) -> set:
    """Tiles inside the room in front of each door, `depth` tiles deep."""
    out = set()
    for d in doors:
        side = d.get("side", "south")
        width = int(d.get("width", 2))
        length = (x2 - x1) if side in ("north", "south") else (y2 - y1)
        off = int(math.floor(float(d.get("offset", (length - width) / 2))))
        for i in range(off - 1, off + width + 1):  # one tile of margin either side
            for k in range(depth):
                if side == "south":
                    out.add((x1 + i, y1 + k))
                elif side == "north":
                    out.add((x1 + i, y2 - 1 - k))
                elif side == "west":
                    out.add((x1 + k, y1 + i))
                else:
                    out.add((x2 - 1 - k, y1 + i))
    return out


def _spread_order(cands: list, count: int | None) -> list:
    """Evenly spaced picks first (so `count` items spread out), then the rest as fallbacks."""
    if count is None or count >= len(cands):
        return list(cands)
    step = len(cands) / count
    picks = [int(step * i + step / 2) for i in range(count)]
    return [cands[i] for i in picks] + [c for i, c in enumerate(cands) if i not in set(picks)]


def _footprint_of(size: float) -> int:
    return max(1, math.ceil(size - 0.2))


def plan_furnishing(x1: int, y1: int, x2: int, y2: int, items: list[dict], doors: list[dict] | None = None,
                    keep_clear: list[list[int]] | None = None, seed: int | None = None,
                    wall_gap: float = 0) -> dict:
    """Pure planner behind furnish_room: returns {"objects": [...], "skipped": [...]}.
    Each item may carry "size": [w, h], the prop's real size in tiles (unrotated, scaled), which
    sets the default footprint and lets wall props sit flush against the wall."""
    import random
    rng = random.Random(seed)
    x1, x2 = sorted((int(x1), int(x2)))
    y1, y2 = sorted((int(y1), int(y2)))
    used = _door_tiles(x1, y1, x2, y2, doors or [], 2)
    used |= {(int(t[0]), int(t[1])) for t in keep_clear or []}
    objects, skipped = [], []
    corner_side = {"nw": "north", "ne": "north", "se": "south", "sw": "south"}
    for n, it in enumerate(items):
        place = it.get("placement", "along_walls")
        count = it.get("count")
        count = int(count) if count is not None else None
        inset = int(it.get("inset", 0))
        sides = it.get("sides") or ["north", "east", "south", "west"]
        spacing = max(1, int(it.get("spacing", 1)))
        size = it.get("size")
        foot = it.get("footprint") or ([_footprint_of(size[0]), _footprint_of(size[1])] if size else [1, 1])
        fw0, fh0 = max(1, int(foot[0])), max(1, int(foot[1]))

        def rotation_for(side):
            rot = it.get("rotation", "face_in" if side else 0)
            if rot == "face_in":
                rot = WALL_ROTATION[side] if side else 0
            elif rot == "face_out":
                rot = (WALL_ROTATION[side] + 180) % 360 if side else 0
            elif rot == "random":
                rot = rng.choice([0, 90, 180, 270])
            return (float(rot) + float(it.get("rotation_offset", 0))) % 360

        def dims(rot):
            quarter = round(rot / 90) % 2 == 1
            return (fh0, fw0) if quarter else (fw0, fh0)

        cands: list[tuple] = []  # (tx, ty, w, h, rotation, wall side or None)
        if place == "along_walls":
            for side in sides:
                rot = rotation_for(side)
                w, h = dims(rot)
                if side in ("north", "south"):
                    ty = y2 - h - inset if side == "north" else y1 + inset
                    xs = range(x1 + 1 + inset, x2 - 1 - inset - w + 1, spacing)
                    cands += [(x, ty, w, h, rot, side) for x in xs]
                else:
                    tx = x1 + inset if side == "west" else x2 - w - inset
                    ys = range(y1 + 1 + inset, y2 - 1 - inset - h + 1, spacing)
                    cands += [(tx, y, w, h, rot, side) for y in ys]
        elif place == "corners":
            for c in it.get("corners") or ["nw", "ne", "se", "sw"]:
                rot = rotation_for(corner_side[c])
                w, h = dims(rot)
                tx = x1 + inset if c in ("nw", "sw") else x2 - w - inset
                ty = y2 - h - inset if c in ("nw", "ne") else y1 + inset
                cands.append((tx, ty, w, h, rot, corner_side[c]))
        elif place == "center":
            rot = rotation_for(None)
            w, h = dims(rot)
            cands = [(x1 + (x2 - x1 - w) // 2, y1 + (y2 - y1 - h) // 2, w, h, rot, None)]
        elif place in ("grid", "scatter"):
            m = 1 + inset if place == "grid" else inset
            rot0 = rotation_for(None)
            w, h = dims(rot0)
            stepx, stepy = (w + spacing - 1, h + spacing - 1) if place == "grid" else (1, 1)
            for y in range(y1 + m, y2 - m - h + 1, stepy):
                for x in range(x1 + m, x2 - m - w + 1, stepx):
                    rot = rotation_for(None) if it.get("rotation") == "random" else rot0
                    cw, ch = dims(rot)
                    if x + cw <= x2 - m and y + ch <= y2 - m:
                        cands.append((x, y, cw, ch, rot, None))
            if place == "scatter":
                rng.shuffle(cands)
        elif place == "at":
            for p in it.get("tiles", []):
                rot = rotation_for(None)
                w, h = dims(rot)
                cands.append((int(p[0]), int(p[1]), w, h, rot, None))
        else:
            raise ValueError(f"item {n}: unknown placement {place!r}")

        def tiles_of(c):
            return {(c[0] + i, c[1] + j) for i in range(c[2]) for j in range(c[3])}

        free = [c for c in cands if not (tiles_of(c) & used)]
        if place in ("along_walls", "grid"):
            free = _spread_order(free, count)
        chosen = []
        for c in free:
            if count is not None and len(chosen) >= count:
                break
            ts = tiles_of(c)
            if ts & used:
                continue
            used |= ts
            chosen.append(c)
        if count is not None and len(chosen) < count:
            skipped.append({"item": n, "asset_id": it.get("asset_id", "group"), "wanted": count, "placed": len(chosen)})
        for tx, ty, w, h, rot, side in chosen:
            cx, cy = tx + w / 2, ty + h / 2
            if size and side:
                # Sit flush: the prop's back edge on the wall line (plus inset), not the footprint centre.
                quarter = round(rot / 90) % 2 == 1
                depth = size[0] if side in ("east", "west") and not quarter or \
                    side in ("north", "south") and quarter else size[1]
                depth = min(depth, h if side in ("north", "south") else w)
                gap = inset + float(it.get("wall_gap", wall_gap))
                if side == "north":
                    cy = y2 - gap - depth / 2
                elif side == "south":
                    cy = y1 + gap + depth / 2
                elif side == "west":
                    cx = x1 + gap + depth / 2
                else:
                    cx = x2 - gap - depth / 2
            if it.get("members"):
                objects.extend(expand_members(it["members"], cx, cy, rot))
                continue
            obj = {"asset_id": it["asset_id"], "x": round(cx, 3), "y": round(cy, 3), "rotation": rot}
            if it.get("scale") is not None:
                obj["scale"] = it["scale"]
            objects.append(obj)
    return {"objects": objects, "skipped": skipped}


ASSET_SIZES: dict[str, dict] = {}


MEASURE_BATCH = 4


def measure_sizes(asset_ids: list[str]) -> dict[str, dict]:
    """Real size in tiles of library objects as they spawn ({w, h, default_scale}: at the asset's
    default scale, before rotation), cached."""
    missing = [a for a in dict.fromkeys(asset_ids) if "w" not in ASSET_SIZES.get(a, {})]
    # A spawn whose art was not cached yet never gets a size, so measure twice: the first pass loads
    # the art, the second (fresh spawns) reads it.
    for timeout in (4, 8):
        if not missing:
            break
        # Spawning many props at once starves the art loader: measure in small batches.
        res = {}
        for i in range(0, len(missing), MEASURE_BATCH):
            res.update(BRIDGE.call("measure_objects", {"ids": missing[i:i + MEASURE_BATCH],
                                                       "timeout": timeout}, timeout=30) or {})
        for k, v in res.items():
            if isinstance(v, dict) and "w" in v:
                ASSET_SIZES[k] = {"w": round(v["w"], 3), "h": round(v["h"], 3),
                                  "default_scale": round(float(v.get("defaultScale") or 1), 3),
                                  "cx": round(float(v.get("cx") or 0), 3), "cy": round(float(v.get("cy") or 0), 3)}
            else:
                ASSET_SIZES[k] = v
        missing = [a for a in missing if "w" not in ASSET_SIZES.get(a, {})]
    return {a: ASSET_SIZES.get(a, {"error": "not measured"}) for a in asset_ids}


def centre_to_pivot(objs: list[dict]) -> list[dict]:
    """Planners place props by the centre of their art; Codex places them by their pivot, which some
    art has at an edge (wall lamps: at the mount). Shift x, y by the measured offset, turned with the
    prop and scaled."""
    for o in objs:
        sz = ASSET_SIZES.get(o["asset_id"], {})
        cx, cy = sz.get("cx") or 0, sz.get("cy") or 0
        if not (cx or cy):
            continue
        k = float(o["scale"]) / sz["default_scale"] if o.get("scale") else 1.0
        dx, dy = _rotate(cx * k, cy * k, float(o.get("rotation") or 0))
        o["x"], o["y"] = round(o["x"] - dx, 3), round(o["y"] - dy, 3)
    return objs


def _object_tiles(o: dict, shrink: float = 0.15) -> set:
    """Tiles a placed object covers (list_map_objects item: x, y and its rendered size box, which is
    already turned), ignoring slivers under `shrink` tiles."""
    if o.get("x") is None or o.get("y") is None:
        return set()
    sz = o.get("size") or {}
    if "w" not in sz:
        return {(math.floor(o["x"]), math.floor(o["y"]))}
    cx, cy = o["x"] + (sz.get("cx") or 0), o["y"] + (sz.get("cy") or 0)
    ax1, ax2 = cx - sz["w"] / 2 + shrink, cx + sz["w"] / 2 - shrink
    ay1, ay2 = cy - sz["h"] / 2 + shrink, cy + sz["h"] / 2 - shrink
    if ax2 <= ax1 or ay2 <= ay1:
        return {(math.floor(cx), math.floor(cy))}
    return {(x, y) for x in range(math.floor(ax1), math.floor(ax2) + 1)
            for y in range(math.floor(ay1), math.floor(ay2) + 1)}


def back_offset(sz: dict) -> float:
    """rotation_offset for art whose pivot sits at one edge (wall-mounted art: at its mount), so the
    mount goes against the wall: 0 when the mount is at the north (the convention), 180 at the south,
    90 at the east, -90 at the west."""
    cx, cy, w, h = sz.get("cx") or 0, sz.get("cy") or 0, sz.get("w") or 1, sz.get("h") or 1
    if abs(cy) >= abs(cx) and abs(cy) > 0.15 * h:
        return 180 if cy > 0 else 0   # art centre north of the pivot: the mount is at the south
    if abs(cx) > 0.15 * w:
        return -90 if cx > 0 else 90
    return 0


@mcp.tool(structured_output=False)
def measure_objects(asset_ids: list[str]) -> str:
    """Real rendered size of library objects in tiles as place_objects spawns them (the asset's
    default_scale, rotation 0): {"w", "h", "default_scale", "cx", "cy", "footprint": whole tiles}.
    cx, cy: where the art's centre lies relative to the pivot (non-zero for art pivoted at an edge,
    such as wall lamps; the furnishing tools correct for it). Size scales linearly with an explicit
    scale. Asset names like '_2x1' are often wrong; use this instead."""
    out = {}
    for k, v in measure_sizes(asset_ids).items():
        if "w" in v:
            v = {**v, "footprint": [_footprint_of(v["w"]), _footprint_of(v["h"])]}
        out[k] = v
    return dumps(out)


@mcp.tool(structured_output=False)
def furnish_room(
    x1: int, y1: int, x2: int, y2: int,
    items: list[dict],
    doors: list[dict] | None = None,
    keep_clear: list[list[int]] | None = None,
    seed: int | None = None,
    wall_gap: float = 0,
    dry_run: bool = False,
    floor_id: str | None = None,
) -> str:
    """Place props in a rectangular room (x1,y1)-(x2,y2) (grid lines, as for build_room) by rule.
    items, placed in order, each on free tiles only: {"asset_id": str (or "group": a furnishing group as
      for place_group, e.g. a table with chairs or a bed with nightstands, placed and turned as one
      piece: along a wall its back, e.g. the headboard, goes against the wall), "placement": one of
      "along_walls" (inside the walls, corners excluded; "sides": ["north",...]; "spacing": tiles between
        candidate slots), "corners" ("corners": ["nw","ne","se","sw"]), "center", "grid" (rows and
        columns "spacing" apart), "scatter" (random free tiles; needs count), "at" ("tiles": [[x,y],...]),
      "count"?: int (default: every free slot, spread evenly when limited),
      "footprint"?: [w,h] whole tiles at rotation 0 (default: measured from the art),
      "inset"?: tiles in from the walls,
      "rotation"?: degrees (counter-clockwise) | "face_in" (default along walls and in corners: back to
        the wall) | "face_out" | "random",
      "rotation_offset"?: degrees added after, for art whose back is not drawn to the north (e.g. -90
        for art with its back to the west, like "TC_... Torch Mounted"),
      "scale"?: float}.
    Props are measured first (see measure_objects), so footprints match the art and wall props sit
    flush against the wall; a 90/270 rotation swaps the footprint.
    doors: same shape as build_room's doors; the 2 tiles in front of each (plus one each side) stay clear.
    keep_clear: extra [x,y] tiles to leave empty. seed makes scatter/random repeatable.
    wall_gap: tiles (fractions allowed) between the wall line and props set against a wall. Wall art
    is drawn over props and reaches a little into the room (more for thick walls, and under another
    storey that storey's walls draw over the room too), so a thin prop flush with the wall can
    vanish; an item's own "wall_gap" overrides this.
    dry_run returns the plan without placing. undo_placement removes the whole batch."""
    items = [dict(it) for it in items]
    for it in items:
        if it.get("placement") == "scatter" and it.get("count") is None:
            raise ValueError("scatter needs a count")
        if not it.get("asset_id") and not it.get("group"):
            raise ValueError("each item needs an asset_id or a group")
    ids = []
    for it in items:
        ids += group_assets(it["group"]) if it.get("group") else [it["asset_id"]]
    sizes = measure_sizes(ids)
    for it in items:
        if it.get("group"):
            it["members"], it["size"] = prepare_group(it["group"], sizes)
            continue
        sz = sizes.get(it["asset_id"], {})
        if "w" in sz:
            k = float(it["scale"]) / sz["default_scale"] if it.get("scale") else 1.0
            it["size"] = [sz["w"] * k, sz["h"] * k]
    plan = plan_furnishing(x1, y1, x2, y2, items, doors, keep_clear, seed, wall_gap)
    centre_to_pivot(plan["objects"])
    if dry_run or not plan["objects"]:
        return dumps(plan)
    res = json.loads(place_objects(plan["objects"], floor_id=floor_id))
    return dumps({"placed": res.get("placed"), "skipped": plan["skipped"], "floorid": res.get("floorid")})


# ---------------------------------------------------------------- lighting by intent
LIGHT_STYLE_WORDS = {
    "wall": ["sconce", "wall lamp", "torch", "candles mounted", "lamp"],
    "ceiling": ["chandelier", "hanging", "lantern", "lamp"],
    "floor": ["brazier", "candelabra", "candlestick", "lamp", "lantern"],
}


def pick_light_asset(style: str, items: list[dict]) -> dict | None:
    """The best library light for a style: wall lights have a Wall Attachment; others must not."""
    lights = [i for i in items if "Light" in (i.get("components") or []) and "Wield" not in (i.get("components") or [])
              and (i.get("name") or "").strip()]
    if style == "wall":
        lights = [i for i in lights if "Wall Attachment" in i["components"]] or lights
    else:
        lights = [i for i in lights if "Wall Attachment" not in i["components"]]
    words = LIGHT_STYLE_WORDS[style]

    def rank(i):
        name = i["name"].lower()
        hits = [n for n, w in enumerate(words) if w in name]
        return (hits[0] if hits else len(words), name)

    lights.sort(key=rank)
    if not lights or rank(lights[0])[0] == len(words) and style != "wall":
        return None
    return lights[0]


def plan_lights(x1: int, y1: int, x2: int, y2: int, style: str, radius: float,
                spacing: float | None = None, inset: int = 1) -> dict:
    """Light positions for a room. Returns {"items": furnish items (wall style) or None,
    "points": [[x, y], ...] (ceiling / floor styles), "spacing": used}."""
    x1, x2 = sorted((int(x1), int(x2)))
    y1, y2 = sorted((int(y1), int(y2)))
    w, h = x2 - x1, y2 - y1
    if style == "wall":
        step = spacing or max(2.0, radius * 1.5)
        items = []
        for side in ("north", "south", "east", "west"):
            length = w if side in ("north", "south") else h
            n = max(1, round((length - 2) / step))
            if length < 3:
                continue
            items.append({"placement": "along_walls", "sides": [side], "count": n})
        return {"items": items, "points": None, "spacing": step}
    step = spacing or max(2.0, radius * 1.4)
    m = inset if style == "floor" else 0
    iw, ih = w - 2 * m, h - 2 * m
    if iw <= 0 or ih <= 0:
        return {"items": None, "points": [[x1 + w / 2, y1 + h / 2]], "spacing": step}
    nx, ny = max(1, round(iw / step)), max(1, round(ih / step))
    if style == "floor" and nx * ny == 1 and max(w, h) > radius * 1.6 and min(w, h) >= 4:
        nx, ny = 2, 2  # a big room with one brazier in the middle reads badly: the corners
    pts = []
    for j in range(ny):
        for i in range(nx):
            px = x1 + m + iw * (i + 0.5) / nx
            py = y1 + m + ih * (j + 0.5) / ny
            pts.append([math.floor(px) + 0.5, math.floor(py) + 0.5])
    return {"items": None, "points": pts, "spacing": step}


@mcp.tool(structured_output=False)
def light_room(
    x1: int, y1: int, x2: int, y2: int,
    style: Literal["wall", "ceiling", "floor"] = "wall",
    asset_id: str | None = None,
    spacing: float | None = None,
    elevation: float | None = None,
    radius: float | None = None,
    doors: list[dict] | None = None,
    keep_clear: list[list[int]] | None = None,
    rotation_offset: float | None = None,
    scale: float | None = None,
    dry_run: bool = False,
    floor_id: str | None = None,
) -> str:
    """Light a rectangular room (x1,y1)-(x2,y2) (grid lines) by intent.
    style: 'wall' (sconces/torches along the walls, backs to the wall, spread evenly per wall),
    'ceiling' (hanging lights in an even grid, raised by elevation, default 3 tiles) or 'floor'
    (braziers/candelabras one tile in from the walls: the corners of a big room, else a grid).
    asset_id: the light prop (default: picked from the library by style; the pick is reported).
    Spacing comes from the light's radius (its Light component) unless given; radius overrides the
    light radius on these instances. doors/keep_clear as for furnish_room (wall lights stay off
    doorways); props already in the room are avoided, so furnish first. rotation_offset: for wall art
    whose mount is not drawn to the north (default: worked out from where the art's pivot is, which
    for wall lights is the mount). dry_run returns the plan. undo_placement removes the lights."""
    picked = None
    if asset_id is None:
        found = BRIDGE.call("list_assets", {"kind": "objects", "query": "light", "limit": 500})
        picked = pick_light_asset(style, (found or {}).get("items", []))
        if picked is None:
            raise ValueError(f"no {style} light found in the library: pass asset_id "
                             "(list_assets kind='objects' query='light')")
        asset_id = picked["id"]
    asset = BRIDGE.call("asset_get", {"kind": "object", "id": asset_id})
    light = next((c["properties"] for c in (asset.get("components") or {}).values() if c.get("name") == "Light"), None)
    light_radius = radius or float((light or {}).get("radius") or 4)
    rx1, rx2 = sorted((int(x1), int(x2)))
    ry1, ry2 = sorted((int(y1), int(y2)))
    plan = plan_lights(rx1, ry1, rx2, ry2, style, light_radius, spacing)
    sz = measure_sizes([asset_id]).get(asset_id, {})
    k = float(scale) / sz["default_scale"] if scale and "w" in sz else 1.0
    if rotation_offset is None:
        rotation_offset = back_offset(sz) if style == "wall" and "w" in sz else 0
    # Keep clear of props already in the room (furniture placed first).
    found = json.loads(list_map_objects(rx1, ry1, rx2, ry2, limit=1000, floor_id=floor_id))
    occupied = set()
    for o in found.get("items", []):
        occupied |= _object_tiles(o)
    info = {"asset_id": asset_id, "asset_name": (asset.get("properties") or {}).get("description"),
            "light_radius": light_radius, "spacing": round(plan["spacing"], 2),
            "rotation_offset": rotation_offset, "has_light": light is not None}
    if plan["items"] is not None:
        items = [{**it, "asset_id": asset_id, "rotation_offset": rotation_offset,
                  **({"scale": scale} if scale else {}),
                  **({"size": [sz["w"] * k, sz["h"] * k]} if "w" in sz else {})} for it in plan["items"]]
        fp = plan_furnishing(rx1, ry1, rx2, ry2, items, doors, list(occupied) + [list(t) for t in keep_clear or []])
        objs = fp["objects"]
        info["skipped"] = fp["skipped"]
    else:
        blocked = _door_tiles(rx1, ry1, rx2, ry2, doors or [], 2) if style == "floor" else set()
        blocked |= {(int(t[0]), int(t[1])) for t in keep_clear or []}
        if style == "floor":
            blocked |= occupied
        objs = []
        m = 1 if style == "floor" else 0
        for px, py in plan["points"]:
            tile = (math.floor(px), math.floor(py))
            if tile in blocked:
                # Nearest free tile within two tiles, still inside the room.
                ring = sorted(((tile[0] + dx, tile[1] + dy) for dx in range(-2, 3) for dy in range(-2, 3)),
                              key=lambda t: (t[0] - tile[0]) ** 2 + (t[1] - tile[1]) ** 2)
                tile = next((t for t in ring if t not in blocked and rx1 + m <= t[0] < rx2 - m
                             and ry1 + m <= t[1] < ry2 - m), None)
                if tile is None:
                    continue
            blocked.add(tile)
            o = {"asset_id": asset_id, "x": tile[0] + 0.5, "y": tile[1] + 0.5, "rotation": 0}
            if scale:
                o["scale"] = scale
            if style == "ceiling":
                o["elevation"] = 3 if elevation is None else elevation
            objs.append(o)
    if radius:
        for o in objs:
            o["components"] = {"Light": {"radius": radius}}
    if elevation is not None and style != "ceiling":
        for o in objs:
            o["elevation"] = elevation
    centre_to_pivot(objs)
    if dry_run or not objs:
        return dumps({**info, "objects": objs})
    res = json.loads(place_objects(objs, floor_id=floor_id))
    return dumps({**info, "placed": len(res.get("placed") or []), "floorid": res.get("floorid"),
                  "objects": [{k2: o[k2] for k2 in ("x", "y", "rotation") if k2 in o} for o in objs]})


# ---------------------------------------------------------------- furnishing groups
def _rotate(dx: float, dy: float, rot: float) -> tuple[float, float]:
    """Rotate an offset counter-clockwise by rot degrees (y grows north)."""
    r = math.radians(rot)
    return dx * math.cos(r) - dy * math.sin(r), dx * math.sin(r) + dy * math.cos(r)


def _rotated_size(w: float, h: float, rot: float) -> tuple[float, float]:
    return (h, w) if round(rot / 90) % 2 == 1 else (w, h)


def _seats_along(length: float, chair_w: float) -> int:
    return max(1, int((length + 0.15) // max(chair_w, 0.75)))


def group_members(group: dict, sizes: dict) -> list[dict]:
    """Members of a furnishing group, offsets relative to the group's origin at rotation 0 (back of
    the group to the north). sizes: asset_id -> [w, h] in tiles at the member's scale.
    Presets build the members from the measured sizes:
      table_chairs: {"table", "chair", "seats"?: {"north": n, "south": n, "east": n, "west": n}
        (default: as many as fit on each side), "ends"?: bool (default true: chairs on the short ends)}
      bed: {"bed", "nightstand"?, "nightstands"?: "both"|"left"|"right" (default both), "chest"?}
      desk: {"desk", "chair"}
    Any other group is {"members": [{"asset_id", "dx", "dy", "rotation"?, "scale"?}]}."""
    preset = group.get("preset")
    scale_of = {k: group.get(f"{k}_scale") for k in ("table", "chair", "bed", "nightstand", "chest", "desk")}

    def m(role: str, dx: float, dy: float, rot: float) -> dict:
        out = {"asset_id": group[role], "dx": dx, "dy": dy, "rotation": rot % 360}
        if scale_of.get(role) is not None:
            out["scale"] = scale_of[role]
        return out

    def size(role: str) -> tuple[float, float]:
        s = sizes.get(group[role])
        if not s:
            raise ValueError(f"no size for the group's {role} ({group[role]}); measure it first")
        return float(s[0]), float(s[1])

    if preset == "table_chairs":
        tw, th = size("table")
        cw, ch = size("chair")
        tuck = ch * 0.25
        seats = group.get("seats")
        if seats is None:
            ends = group.get("ends", True)
            long_x = tw >= th
            seats = {
                "north": _seats_along(tw, cw) if long_x or ends else 0,
                "south": _seats_along(tw, cw) if long_x or ends else 0,
                "east": _seats_along(th, cw) if not long_x or ends else 0,
                "west": _seats_along(th, cw) if not long_x or ends else 0,
            }
        out = [m("table", 0, 0, 0)]
        for side, n in seats.items():
            n = int(n)
            along = tw if side in ("north", "south") else th
            for i in range(n):
                t = -along / 2 + along * (i + 0.5) / n
                if side == "north":
                    out.append(m("chair", t, th / 2 + ch / 2 - tuck, 0))
                elif side == "south":
                    out.append(m("chair", t, -th / 2 - ch / 2 + tuck, 180))
                elif side == "west":
                    out.append(m("chair", -tw / 2 - ch / 2 + tuck, t, 90))
                elif side == "east":
                    out.append(m("chair", tw / 2 + ch / 2 - tuck, t, 270))
                else:
                    raise ValueError(f"bad seat side {side!r}")
        return out
    if preset == "bed":
        bw, bh = size("bed")
        out = [m("bed", 0, 0, 0)]
        if group.get("nightstand"):
            nw, nh = size("nightstand")
            which = group.get("nightstands", "both")
            xs = {"both": [-1, 1], "left": [-1], "right": [1]}.get(which)
            if xs is None:
                raise ValueError("nightstands: 'both', 'left' or 'right'")
            for sgn in xs:
                out.append(m("nightstand", sgn * (bw / 2 + nw / 2 + 0.05), bh / 2 - nh / 2, 0))
        if group.get("chest"):
            cw, chh = size("chest")
            out.append(m("chest", 0, -bh / 2 - chh / 2 - 0.05, 0))
        return out
    if preset == "desk":
        dw, dh = size("desk")
        cw, ch = size("chair")
        return [m("desk", 0, 0, 0), m("chair", 0, -dh / 2 - ch / 2 + ch * 0.25, 180)]
    if preset is not None:
        raise ValueError(f"unknown group preset {preset!r} (table_chairs, bed, desk)")
    members = group.get("members")
    if not members:
        raise ValueError("a group needs a preset or members")
    return [{"asset_id": x["asset_id"], "dx": float(x.get("dx", 0)), "dy": float(x.get("dy", 0)),
             "rotation": float(x.get("rotation", 0)) % 360,
             **({"scale": x["scale"]} if x.get("scale") is not None else {})} for x in members]


def centre_group(members: list[dict]) -> tuple[list[dict], list[float]]:
    """Shift member offsets (each member has "size": [w, h] at rotation 0) so the group's bounding box
    is centred on its origin; returns the members and the box size [w, h] at rotation 0."""
    x1 = y1 = math.inf
    x2 = y2 = -math.inf
    for mem in members:
        w, h = _rotated_size(mem["size"][0], mem["size"][1], mem["rotation"])
        x1, x2 = min(x1, mem["dx"] - w / 2), max(x2, mem["dx"] + w / 2)
        y1, y2 = min(y1, mem["dy"] - h / 2), max(y2, mem["dy"] + h / 2)
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    return [{**mem, "dx": mem["dx"] - cx, "dy": mem["dy"] - cy} for mem in members], [x2 - x1, y2 - y1]


def expand_members(members: list[dict], cx: float, cy: float, rot: float) -> list[dict]:
    """Place a group's members around (cx, cy), the whole group turned by rot degrees."""
    objs = []
    for mem in members:
        dx, dy = _rotate(mem["dx"], mem["dy"], rot)
        obj = {"asset_id": mem["asset_id"], "x": round(cx + dx, 3), "y": round(cy + dy, 3),
               "rotation": round((mem["rotation"] + rot) % 360, 3)}
        if mem.get("scale") is not None:
            obj["scale"] = mem["scale"]
        objs.append(obj)
    return objs


GROUP_ROLES = ("table", "chair", "bed", "nightstand", "chest", "desk")


def group_assets(group: dict) -> list[str]:
    return [group[r] for r in GROUP_ROLES if group.get(r)] + [x["asset_id"] for x in group.get("members") or []]


def _scaled(sz: dict, scale: float | None, aid: str) -> list[float]:
    """A measured size ({w, h, default_scale}) at another scale."""
    if "w" not in sz:
        raise ValueError(f"could not measure {aid}: {sz}")
    k = float(scale) / sz["default_scale"] if scale else 1.0
    return [sz["w"] * k, sz["h"] * k]


def prepare_group(group: dict, meas: dict | None = None) -> tuple[list[dict], list[float]]:
    """Members of a group centred on its bounding box, and the box size. meas: measure_sizes output
    for the group's assets (measured here when omitted)."""
    meas = meas if meas is not None else measure_sizes(group_assets(group))
    role_sizes = {group[r]: _scaled(meas.get(group[r], {}), group.get(f"{r}_scale"), group[r])
                  for r in GROUP_ROLES if group.get(r)}
    members = group_members(group, role_sizes)
    for mem in members:
        mem["size"] = _scaled(meas.get(mem["asset_id"], {}), mem.get("scale"), mem["asset_id"])
    return centre_group(members)


@mcp.tool(structured_output=False)
def place_group(
    x: float, y: float,
    group: dict,
    rotation: float = 0,
    dry_run: bool = False,
    floor_id: str | None = None,
) -> str:
    """Place a furnishing group (pieces that belong together) centred on (x, y), turned as one unit by
    rotation degrees (counter-clockwise; at 0 the group's back is to the north).
    group: {"preset": "table_chairs", "table": id, "chair": id, "seats"?: {"north": 2, "south": 2,
        "east": 1, "west": 1} (default: as many as fit), "ends"?: false (no chairs at the short ends)}
      | {"preset": "bed", "bed": id, "nightstand"?: id, "nightstands"?: "both"|"left"|"right",
        "chest"?: id (at the foot)}
      | {"preset": "desk", "desk": id, "chair": id}
      | {"members": [{"asset_id", "dx", "dy", "rotation"?, "scale"?}]} (offsets in tiles).
    Presets may add "<role>_scale" (e.g. "chair_scale": 0.5). Sizes are measured, so chairs tuck
    under the table edge and nightstands sit beside the headboard. Art is assumed drawn with its
    back to the north (chairs, beds with the headboard up). To put groups in a room by rule use
    furnish_room with {"group": ...} items. undo_placement removes the group."""
    members, box = prepare_group(group)
    objs = centre_to_pivot(expand_members(members, x, y, rotation))
    if dry_run:
        return dumps({"objects": objs, "size": [round(v, 3) for v in _rotated_size(*box, rotation)]})
    res = json.loads(place_objects(objs, floor_id=floor_id))
    return dumps({"placed": res.get("placed"), "size": [round(v, 3) for v in _rotated_size(*box, rotation)],
                  "floorid": res.get("floorid")})


def plan_connection(a: dict, b: dict, w: int) -> dict:
    """Plan a corridor between rooms a and b (dicts with x1,y1,x2,y2 on integers).

    Returns {"candidates": [plan, ...]}, each plan being
    {"doors": [(room_key, side, offset)], "floors": [rect], "walls": [polyline]}.
    Straight corridor when the rooms overlap enough on one axis, else an L:
    leave a through its east/west side, turn, and enter b through its
    south/north side.
    """
    doors, floors, walls = [], [], []
    ox1, ox2 = max(a["x1"], b["x1"]), min(a["x2"], b["x2"])
    oy1, oy2 = max(a["y1"], b["y1"]), min(a["y2"], b["y2"])
    if ox2 - ox1 >= w + 2 and (a["y2"] <= b["y1"] or b["y2"] <= a["y1"]):
        cx = math.floor((ox1 + ox2) / 2 - w / 2)
        lo, hi = (a, b) if a["y2"] <= b["y1"] else (b, a)
        doors += [(lo["key"], "north", cx - lo["x1"]), (hi["key"], "south", cx - hi["x1"])]
        if hi["y1"] > lo["y2"]:
            floors.append((cx, lo["y2"], cx + w, hi["y1"]))
            walls += [[[cx, lo["y2"]], [cx, hi["y1"]]], [[cx + w, lo["y2"]], [cx + w, hi["y1"]]]]
        return {"candidates": [{"doors": doors, "floors": floors, "walls": walls}]}
    if oy2 - oy1 >= w + 2 and (a["x2"] <= b["x1"] or b["x2"] <= a["x1"]):
        cy = math.floor((oy1 + oy2) / 2 - w / 2)
        lf, rt = (a, b) if a["x2"] <= b["x1"] else (b, a)
        doors += [(lf["key"], "east", cy - lf["y1"]), (rt["key"], "west", cy - rt["y1"])]
        if rt["x1"] > lf["x2"]:
            floors.append((lf["x2"], cy, rt["x1"], cy + w))
            walls += [[[lf["x2"], cy], [rt["x1"], cy]], [[lf["x2"], cy + w], [rt["x1"], cy + w]]]
        return {"candidates": [{"doors": doors, "floors": floors, "walls": walls}]}
    if _overlaps((a["x1"] - 1, a["y1"] - 1, a["x2"] + 1, a["y2"] + 1), (b["x1"], b["y1"], b["x2"], b["y2"])):
        raise ValueError(f"rooms {a['key']} and {b['key']} overlap or touch without room for a "
                         f"{w}-wide door; move them apart")
    if ox2 > ox1 or oy2 > oy1:
        # Side by side but offset too far for a straight corridor: no L fits either; route a dogleg.
        return {"candidates": []}
    for r in (a, b):
        if min(r["x2"] - r["x1"], r["y2"] - r["y1"]) < w + 2:
            raise ValueError(f"room {r['key']} is too small for a {w}-wide corridor door")
    # Two ways to bend: leave a sideways then turn into b, or the mirror image
    # (leave b sideways and turn into a, i.e. leave a vertically).
    return {"candidates": [plan_l(a, b, w), plan_l(b, a, w)]}


def plan_l(a: dict, b: dict, w: int) -> dict:
    """L corridor: out of a's east/west side, turn, into b's south/north side."""
    east = b["x1"] >= a["x2"]
    north = b["y1"] >= a["y2"]
    cy = _clamp(math.floor((a["y1"] + a["y2"]) / 2 - w / 2), a["y1"] + 1, a["y2"] - 1 - w)
    bx = _clamp(math.floor((b["x1"] + b["x2"]) / 2 - w / 2), b["x1"] + 1, b["x2"] - 1 - w)
    sx = a["x2"] if east else a["x1"]
    ey = b["y1"] if north else b["y2"]
    x_far, x_in = (bx + w, bx) if east else (bx, bx + w)
    y_out, y_in = (cy, cy + w) if north else (cy + w, cy)
    walls = [[[sx, y_out], [x_far, y_out], [x_far, ey]], [[sx, y_in], [x_in, y_in], [x_in, ey]]]
    floors = [(min(sx, bx), cy, max(sx, bx + w), cy + w), (bx, min(cy, ey), bx + w, max(cy + w, ey))]
    doors = [(a["key"], "east" if east else "west", cy - a["y1"]),
             (b["key"], "south" if north else "north", bx - b["x1"])]
    return {"doors": doors, "floors": floors, "walls": walls}


def _door_blocks(r: dict, w: int) -> list[tuple]:
    """The w-by-w corridor squares just outside room r, one per possible doorway: (x, y, side, offset)."""
    out = []
    for x in range(r["x1"] + 1, r["x2"] - w):
        out.append((x, r["y1"] - w, "south", x - r["x1"]))
        out.append((x, r["y2"], "north", x - r["x1"]))
    for y in range(r["y1"] + 1, r["y2"] - w):
        out.append((r["x1"] - w, y, "west", y - r["y1"]))
        out.append((r["x2"], y, "east", y - r["y1"]))
    return out


def plan_routed(a: dict, b: dict, w: int, obstacles: list[tuple], margin: int = 1) -> dict | None:
    """Route a w-wide corridor from room a to room b around obstacles (rects (x1,y1,x2,y2): other
    rooms and corridors), keeping `margin` tiles clear of them, with as few turns as it can (A*).
    Returns a plan like plan_connection's, or None when no route exists."""
    import heapq
    blocked = [(o[0] - margin, o[1] - margin, o[2] + margin, o[3] + margin) for o in obstacles]
    near = {k: (r["x1"] - margin, r["y1"] - margin, r["x2"] + margin, r["y2"] + margin) for k, r in (("a", a), ("b", b))}
    allr = obstacles + [(a["x1"], a["y1"], a["x2"], a["y2"]), (b["x1"], b["y1"], b["x2"], b["y2"])]
    bx1 = min(r[0] for r in allr) - w - 4
    by1 = min(r[1] for r in allr) - w - 4
    bx2 = max(r[2] for r in allr) + w + 4
    by2 = max(r[3] for r in allr) + w + 4
    starts = {(x, y): (side, off) for x, y, side, off in _door_blocks(a, w)}
    goals = {(x, y): (side, off) for x, y, side, off in _door_blocks(b, w)}

    def free(x, y, endpoint):
        sq = (x, y, x + w, y + w)
        if not (bx1 <= x and x + w <= bx2 and by1 <= y and y + w <= by2):
            return False
        if any(_overlaps(sq, o) for o in blocked):
            return False
        if _overlaps(sq, (a["x1"], a["y1"], a["x2"], a["y2"])) or _overlaps(sq, (b["x1"], b["y1"], b["x2"], b["y2"])):
            return False
        # Hugging a or b is only allowed at the doorway squares themselves.
        return endpoint or not (_overlaps(sq, near["a"]) or _overlaps(sq, near["b"]))

    gx = [g[0] for g in goals]
    gy = [g[1] for g in goals]
    if not goals or not starts:
        return None

    def h(x, y):
        dx = max(0, min(gx) - x, x - max(gx))
        dy = max(0, min(gy) - y, y - max(gy))
        return dx + dy

    # The first step leaves the room straight out (no turn cost for it).
    out_dir = {"south": (0, -1), "north": (0, 1), "west": (-1, 0), "east": (1, 0)}
    heap, best, prev = [], {}, {}
    for (x, y), (side, _) in starts.items():
        if free(x, y, True):
            st = (x, y, out_dir[side])
            best[st] = 0
            heapq.heappush(heap, (h(x, y), 0, st))
    end = None
    while heap:
        f, g, st = heapq.heappop(heap)
        if g > best.get(st, math.inf):
            continue
        x, y, d = st
        if (x, y) in goals:
            into = {"south": (0, 1), "north": (0, -1), "west": (1, 0), "east": (-1, 0)}[goals[(x, y)][0]]
            if d == into or (x, y) in starts:
                end = st
                break
        for nd in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            if nd == (-d[0], -d[1]):
                continue
            nx, ny = x + nd[0], y + nd[1]
            if not free(nx, ny, (nx, ny) in goals):
                continue
            ng = g + 1 + (3 if nd != d else 0)
            ns = (nx, ny, nd)
            if ng < best.get(ns, math.inf):
                best[ns] = ng
                prev[ns] = st
                heapq.heappush(heap, (ng + h(nx, ny), ng, ns))
    if end is None:
        return None
    path = [end]
    while path[-1] in prev:
        path.append(prev[path[-1]])
    path.reverse()
    cells = [(p[0], p[1]) for p in path]
    # Floors: one rectangle per straight run.
    floors = []
    run = [cells[0]]
    for c in cells[1:]:
        if len(run) >= 2 and (c[0] - run[-1][0], c[1] - run[-1][1]) != (run[1][0] - run[0][0], run[1][1] - run[0][1]):
            floors.append(run)
            run = [run[-1]]
        run.append(c)
    floors.append(run)
    rects = []
    for run in floors:
        xs = [c[0] for c in run]
        ys = [c[1] for c in run]
        rects.append((min(xs), min(ys), max(xs) + w, max(ys) + w))
    tiles = {(cx + i, cy + j) for cx, cy in cells for i in range(w) for j in range(w)}
    edges = set()
    for (x, y) in tiles:
        if (x, y - 1) not in tiles:
            edges.add(((x, y), (x + 1, y)))
        if (x, y + 1) not in tiles:
            edges.add(((x, y + 1), (x + 1, y + 1)))
        if (x - 1, y) not in tiles:
            edges.add(((x, y), (x, y + 1)))
        if (x + 1, y) not in tiles:
            edges.add(((x + 1, y), (x + 1, y + 1)))
    sa, ea = starts[cells[0]], goals[cells[-1]]

    def door_edges(cell, side):
        x, y = cell
        if side == "south":   # block below the room: its top edge
            return _unit_edges([[x, y + w], [x + w, y + w]])
        if side == "north":
            return _unit_edges([[x, y], [x + w, y]])
        if side == "west":
            return _unit_edges([[x + w, y], [x + w, y + w]])
        return _unit_edges([[x, y], [x, y + w]])

    edges -= door_edges(cells[0], sa[0])
    edges -= door_edges(cells[-1], ea[0])
    return {"doors": [(a["key"], sa[0], sa[1]), (b["key"], ea[0], ea[1])],
            "floors": rects, "walls": _chain_edges(edges), "routed": True}


def _overlaps(r1: tuple, r2: tuple) -> bool:
    return r1[0] < r2[2] and r2[0] < r1[2] and r1[1] < r2[3] and r2[1] < r1[3]


@mcp.tool(structured_output=False)
def build_dungeon(
    rooms: list[dict],
    connections: list[dict],
    floor_tile_id: str,
    wall_id: str,
    door_wall_id: str | None = None,
    corridor_floor_tile_id: str | None = None,
    corridor_width: int = 2,
    floor_id: str | None = None,
) -> str:
    """Build several rooms and the corridors between them in one call.
    rooms: [{"name": str, "x1", "y1", "x2", "y2" (integers, grid lines), "floor_tile_id"?: str}].
    connections: [{"from": name, "to": name, "width"?: int}]. Rooms that overlap enough on one axis get a
    straight corridor; otherwise an L-shaped one (out of 'from' east/west, into 'to' south/north).
    When neither fits or it would cross another room or corridor, the corridor is routed around
    them (doglegs and detours, one tile clear of other rooms, fewest turns). Adjacent rooms (sharing
    a wall line) just get a doorway. Door gaps are cut into the room walls and,
    with door_wall_id, doors are placed in them. Plan rooms with a few tiles of space between them."""
    by_name = {}
    for r in rooms:
        key = r["name"]
        by_name[key] = {"key": key, **{k: int(round(r[k])) for k in ("x1", "y1", "x2", "y2")},
                        "tile": r.get("floor_tile_id") or floor_tile_id}
        rr = by_name[key]
        rr["x1"], rr["x2"] = sorted((rr["x1"], rr["x2"]))
        rr["y1"], rr["y2"] = sorted((rr["y1"], rr["y2"]))
    plans = []
    warnings = []
    corridor_rects: list[tuple] = []
    for c in connections:
        a, b = by_name[c["from"]], by_name[c["to"]]
        cands = plan_connection(a, b, int(c.get("width", corridor_width)))["candidates"]
        others = [(r["x1"], r["y1"], r["x2"], r["y2"]) for k, r in by_name.items() if k not in (a["key"], b["key"])]

        def clashes(plan: dict) -> int:
            return sum(1 for f in plan["floors"] for o in others + corridor_rects if _overlaps(f, o))

        best = min(cands, key=clashes) if cands else None
        if best is None or clashes(best):
            width = int(c.get("width", corridor_width))
            routed = plan_routed(a, b, width, others + corridor_rects)
            if routed is not None:
                best = routed
            elif best is None:
                raise ValueError(f"no corridor route from {c['from']} to {c['to']}; move the rooms apart")
            else:
                warnings.append(f"corridor {c['from']} -> {c['to']} crosses another room or corridor; "
                                "move rooms apart or reorder connections")
        corridor_rects.extend(best["floors"])
        plans.append((c, best))
    room_doors: dict[str, list[dict]] = {k: [] for k in by_name}
    for c, plan in plans:
        width = int(c.get("width", corridor_width))
        for key, side, offset in plan["doors"]:
            room_doors[key].append({"side": side, "offset": offset, "width": width})
    # Adjacent rooms share a wall line: cut the gap in both, but place one door.
    built = []
    placed_door_segments: set = set()
    for key, r in by_name.items():
        res = json.loads(build_room(r["x1"], r["y1"], r["x2"], r["y2"], floor_tile_id=r["tile"],
                                    wall_id=wall_id, doors=room_doors[key], door_wall_id=None,
                                    floor_id=floor_id))
        for seg in res.get("door_segments", []):
            k = (tuple(seg["from"]), tuple(seg["to"]))
            if door_wall_id and k not in placed_door_segments:
                placed_door_segments.add(k)
                add_door(seg["from"], seg["to"], door_wall_id, floor_id=floor_id)
        built.append({"room": key, "doors": res.get("door_segments", [])})
    corridors = []
    for c, plan in plans:
        for (x1, y1, x2, y2) in plan["floors"]:
            paint_floor([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], corridor_floor_tile_id or floor_tile_id,
                        floor_id=floor_id)
        for path in plan["walls"]:
            draw_walls(path, wall_id, floor_id=floor_id)
        corridors.append({"from": c["from"], "to": c["to"], "floors": plan["floors"], "walls": plan["walls"]})
    return dumps({"rooms": built, "corridors": corridors, "warnings": warnings})


AssetKind = Literal["object", "wall", "tilesheet"]


@mcp.tool(structured_output=False)
def get_asset(kind: AssetKind, asset_id: str) -> str:
    """Read a library asset's editable properties. kind: object (props), wall, tilesheet (floors and
    terrain). Objects also return their components with full property JSON (e.g. Light: radius,
    intensity, color, flicker; CORE: pivot, height, hasShadow)."""
    return dumps(BRIDGE.call("asset_get", {"kind": kind, "id": asset_id}))


DOOR_FIELDS = ("openSound", "closeSound")


def _with_door_defaults(kind: str, props: dict | None) -> dict | None:
    """A wall made openable without open/close sounds makes Codex throw (a null dictionary key in
    TerrainLayerInfo.ApplyFloorOperation) every time the door is toggled. Copy the sounds from an
    existing door wall type unless they were given."""
    if kind != "wall" or not props or not props.get("openable"):
        return props
    if all(props.get(k) for k in DOOR_FIELDS):
        return props
    res = BRIDGE.call("list_assets", {"kind": "walls", "query": None, "limit": 500, "visibleOnly": False})
    for item in (res or {}).get("items", []):
        if not item.get("door"):
            continue
        src = (BRIDGE.call("asset_get", {"kind": "wall", "id": item["id"]}) or {}).get("properties", {})
        if all(src.get(k) for k in DOOR_FIELDS):
            props = dict(props)
            for k in DOOR_FIELDS:
                if not props.get(k):
                    props[k] = src[k]
            props.setdefault("rubbleKeyword", "")
            props.setdefault("rubbleTerrainId", "")
            return props
    raise ToolError("no door wall type with open/close sounds to copy from; pass openSound and closeSound "
                    "(audio asset ids) in properties")


@mcp.tool(structured_output=False)
def update_asset(
    kind: AssetKind,
    asset_id: str,
    properties: dict | None = None,
    components: dict | None = None,
    add_components: list[str] | None = None,
    remove_components: list[str] | None = None,
) -> str:
    """Edit a library asset in place and upload it (this changes it for every map in the game; prefer
    duplicate_asset for variants). properties: asset fields from get_asset (e.g. description, scale;
    walls: tint {r,g,b} recolours them, plus invisible, openable, blocksMovement, occludesVision, cover,
    wallHeight...; tilesheets: hueshift, saturation and brightness as offsets from 0, scale,
    randomOrientation...). Colors are {r,g,b,a} in 0-1.
    Objects only: components = {"<component key or name>": {prop: value}} e.g. {"Light": {"radius": 8}};
    add_components by component name; remove_components by key."""
    properties = _with_door_defaults(kind, properties)
    return dumps(BRIDGE.call("asset_update", {
        "kind": kind, "id": asset_id, "properties": properties, "components": components,
        "addComponents": add_components, "removeComponents": remove_components,
    }))


@mcp.tool(structured_output=False)
def duplicate_asset(
    kind: AssetKind,
    asset_id: str,
    name: str | None = None,
    properties: dict | None = None,
    components: dict | None = None,
    folder: str | None = None,
) -> str:
    """Copy a library asset (object, wall or tilesheet) and optionally edit the copy in the same call
    (same fields as update_asset). name defaults to '<original> (copy)'. folder: object folder id.
    Returns the new asset's id and properties."""
    props = dict(properties or {})
    if name:
        props["description"] = name
    return dumps(BRIDGE.call("asset_duplicate", {
        "kind": kind, "id": asset_id, "properties": props, "components": components, "folder": folder,
    }, timeout=60))


@mcp.tool(structured_output=False)
def create_asset(
    kind: AssetKind,
    image_path: str,
    name: str,
    floor: bool = True,
    properties: dict | None = None,
    components: dict | None = None,
    folder: str | None = None,
) -> str:
    """Create a new library asset from a local image file (PNG/JPEG/WebP) and upload it.
    kind='object': a prop (use transparency around it). kind='wall': a wall strip, width a multiple of
    128px and height a multiple of 64px. kind='tilesheet': a seamless texture; floor=True for a
    building floor (sides multiples of 128px), floor=False for terrain (square, multiple of 128px).
    properties/components are applied after creation (same fields as update_asset)."""
    p = Path(image_path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"no such image: {p}")
    with PILImage.open(p) as im:
        w, h = im.size
    if kind == "wall" and (w % 128 or h % 64):
        raise ValueError(f"wall image is {w}x{h}; width must be a multiple of 128 and height of 64")
    if kind == "tilesheet" and (w % 128 or h % 128 or (not floor and w != h)):
        raise ValueError(f"tilesheet image is {w}x{h}; sides must be multiples of 128"
                         + ("" if floor else " and square for terrain"))
    props = dict(properties or {})
    props["description"] = name
    props = _with_door_defaults(kind, props)
    return dumps(BRIDGE.call("asset_create", {
        "kind": kind, "path": linux_to_win(p), "floor": floor, "properties": props,
        "components": components, "folder": folder,
    }, timeout=180))


@mcp.tool(structured_output=False)
def delete_asset(kind: AssetKind, asset_id: str) -> str:
    """Delete (hide) a library asset. Codex keeps hidden assets restorable, but maps that use it lose it:
    only delete assets you created."""
    return dumps(BRIDGE.call("asset_delete", {"kind": kind, "id": asset_id}))


@mcp.tool(structured_output=False)
def list_object_folders(query: str | None = None) -> str:
    """List object library folders (id, name, parent) for organising created props."""
    return dumps(BRIDGE.call("list_object_folders", {"query": query}))


@mcp.tool(structured_output=False)
def create_object_folder(name: str, parent_folder: str | None = None) -> str:
    """Create an object library folder; returns its id."""
    def folder_ids() -> set[str]:
        res = BRIDGE.call("list_object_folders", {"query": None}) or []
        return {f.get("id") for f in res if isinstance(f, dict)}
    before = folder_ids()
    res = BRIDGE.call("create_object_folder", {"name": name, "parentFolder": parent_folder})
    if isinstance(res, dict) and res.get("id"):
        return dumps(res)
    # UploadNewObjectFolder does not return the id: find the new folder by diffing the list.
    for _ in range(10):
        new = folder_ids() - before
        if new:
            return dumps({"id": sorted(new)[0], "name": name})
        time.sleep(0.5)
    return dumps({"error": "folder created but its id was not found; see list_object_folders"})


@mcp.tool(structured_output=False)
def undo(count: int = 1) -> str:
    """Undo the last editing action(s) in Codex (the same stack as Ctrl+Z). Reliable for geometry
    (floors, walls, doors, erases) and elevation. Object placement is NOT undoable this way: remove
    placed props with delete_objects using the ids place_objects returned."""
    return dumps(BRIDGE.call("undo", {"count": count}))


@mcp.tool(structured_output=False)
def redo(count: int = 1) -> str:
    """Redo undone editing action(s)."""
    return dumps(BRIDGE.call("redo", {"count": count}))


@mcp.tool(structured_output=False)
def run_lua(code: str, timeout: float = 30) -> str:
    """Run a Lua chunk inside Codex and return its result (use `return ...`). Escape hatch for anything the
    other tools don't cover. Globals: game, dmhub, assets, core, editor, net. Reading an undefined global
    throws (strict sandbox); `load` exists, `loadstring` does not. Use lua_docs to look up the API."""
    return dumps(BRIDGE.call("eval", {"code": code}, timeout=timeout))


@mcp.tool(structured_output=False)
def lua_docs(query: str, read: bool = False, max_results: int = 20) -> str:
    """Search Codex's bundled Lua API docs. read=False: list matching lines (file: line) for the query
    (case-insensitive regex). read=True: query is a doc name (e.g. 'MapFloorLua') and its full text is returned."""
    if not DOCS_DIR.is_dir():
        return f"docs folder not found: {DOCS_DIR}"
    if read:
        p = DOCS_DIR / (query if query.endswith(".md") else query + ".md")
        if not p.exists():
            names = [f.stem for f in DOCS_DIR.glob("*.md") if query.lower() in f.stem.lower()]
            return f"no doc named {query!r}. Similar: {names[:20]}"
        return p.read_text(errors="replace")
    rx = re.compile(query, re.IGNORECASE)
    hits = []
    for f in sorted(DOCS_DIR.glob("*.md")):
        for line in f.read_text(errors="replace").splitlines():
            if rx.search(line):
                hits.append(f"{f.stem}: {line.strip()[:300]}")
                if len(hits) >= max_results:
                    return "\n".join(hits)
    return "\n".join(hits) or "no matches"


def main() -> None:
    start_bridge()
    mcp.run("stdio")


if __name__ == "__main__":
    main()
