#!/usr/bin/env python3
"""Mapwright: an MCP server for building maps in Draw Steel Codex.

Codex runs a Lua mod (mod/Main.lua) that long-polls this process over HTTP on
127.0.0.1:47800, runs each command inside the game and posts the result back.
This process is both the MCP server (stdio) and that HTTP bridge.

Coordinates are map tiles: x grows east, y grows NORTH (up on screen).
"""
from __future__ import annotations

import io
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
PREVIEW_OFFSET = -0.5  # tiles; see screenshot()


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
        out.extend([float(p[0]), float(p[1])])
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

Coordinates are map TILES. x grows east (right), y grows NORTH (up on screen).
Tile (0,0) is near the map centre; get_state shows the map bounds.

Workflow:
1. get_state to see the current map/floors (or create_map for a new one).
2. list_assets to find asset ids: 'floors' (floor tiles), 'walls' (use
   visible walls for art; 'invisible' walls are rules-only barriers; 'door'
   walls are openable), 'objects' (props; components such as Light are listed),
   'terrain' (ground fills).
3. Build with build_room / paint_floor / draw_walls / add_door / erase /
   set_elevation / place_objects. Each drawing call is one undo step (undo);
   props are removed with delete_objects instead. Prop art is anchored near
   its base and drawn higher on raised ground, so it can appear ~0.5-1 tile
   north of its x,y: check placement with a screenshot.
4. Check your work with screenshot: mode='map' renders the map itself (lit, no
   UI, no tokens) cropped to a region, with grid=True overlaying tile
   coordinates (x labels in yellow along the top, y labels in cyan on the
   left); mode='view' grabs the live Codex screen (UI, grid, tokens) after
   framing the camera.
5. Asset library: get_asset / update_asset / duplicate_asset / create_asset
   (from an image file) / delete_asset for objects, walls and tilesheets.
   Prefer duplicate_asset over editing shared assets in place.
run_lua is an escape hatch; lua_docs searches the engine's Lua API docs.
"""

mcp = MCPServer("mapwright", instructions=INSTRUCTIONS)

Point = list[float]


@mcp.tool(structured_output=False)
def get_state() -> str:
    """Current map (id, name, tile bounds, floors with ids), current floor, camera, and whether Codex is connected."""
    return dumps(BRIDGE.call("get_state"))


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
    return dumps(BRIDGE.call("draw_geometry", args))


@mcp.tool(structured_output=False)
def draw_geometry_raw(options: dict, floor_id: str | None = None) -> str:
    """Full-control pass-through to MapFloorLua:ExecutePolygonOperation. options keys: points (list of
    interleaved [x1,y1,x2,y2,...] paths), tileid, wallid, wallheight, erase, eraseInvisibleOnly, walls,
    floor, solid, closed, terrain, layer, fade, doorOpen, doorLocked, doorSecret."""
    return dumps(BRIDGE.call("draw_geometry", {**options, "floorid": floor_id}))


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
        "p1": {"x": p1[0], "y": p1[1]} if p1 else None,
        "p2": {"x": p2[0], "y": p2[1]} if p2 else None,
        "center": {"x": center[0], "y": center[1]} if center else None,
        "radius": radius, "points": points, "floorid": floor_id,
    }))


@mcp.tool(structured_output=False)
def sample_altitude(points: list[Point], floor_id: str | None = None) -> str:
    """Read the ground altitude at each [x, y] tile point."""
    return dumps(BRIDGE.call("sample_altitude", {"points": points, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def fill_terrain(terrain_id: str | None) -> str:
    """Set the map's background terrain fill (a terrain tilesheet id from list_assets kind='terrain'); null clears it."""
    return dumps(BRIDGE.call("fill_terrain", {"terrainid": terrain_id}))


@mcp.tool(structured_output=False)
def place_objects(objects: list[dict], floor_id: str | None = None) -> str:
    """Place props. objects: list of {"asset_id": str, "x": float, "y": float, "rotation"?: degrees,
    "scale"?: float, "zorder"?: int}. Returns the new instance ids."""
    specs = [{
        "assetid": o.get("asset_id") or o.get("assetid"), "x": o["x"], "y": o["y"],
        "rotation": o.get("rotation"), "scale": o.get("scale"), "zorder": o.get("zorder"),
    } for o in objects]
    return dumps(BRIDGE.call("place_objects", {"objects": specs, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def list_map_objects(
    x1: float | None = None, y1: float | None = None, x2: float | None = None, y2: float | None = None,
    query: str | None = None, limit: int = 200, floor_id: str | None = None,
) -> str:
    """List objects placed on a floor, optionally within a tile rectangle and/or matching a name query."""
    rect = {"x1": x1, "y1": y1, "x2": x2, "y2": y2} if None not in (x1, y1, x2, y2) else None
    return dumps(BRIDGE.call("list_map_objects", {"rect": rect, "query": query, "limit": limit, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def update_objects(objects: list[dict], floor_id: str | None = None) -> str:
    """Move/rotate/scale placed objects. objects: list of {"id": str, "x"?, "y"?, "rotation"?, "scale"?, "zorder"?}."""
    return dumps(BRIDGE.call("update_objects", {"objects": objects, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def delete_objects(ids: list[str], floor_id: str | None = None) -> str:
    """Delete placed objects by instance id."""
    return dumps(BRIDGE.call("delete_objects", {"ids": ids, "floorid": floor_id}))


@mcp.tool(structured_output=False)
def frame_view(
    x1: float | None = None, y1: float | None = None, x2: float | None = None, y2: float | None = None,
    x: float | None = None, y: float | None = None, margin: float | None = None,
) -> str:
    """Move the user's camera: frame a tile rectangle (x1,y1,x2,y2), centre on (x,y), or with no args frame the whole map."""
    return dumps(BRIDGE.call("frame_view", {
        "x1": x1, "y1": y1, "x2": x2, "y2": y2, "x": x, "y": y, "margin": margin,
    }))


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
    is given the camera is framed on it first. Needs Codex in tabletop mode."""
    region = None if None in (x1, y1, x2, y2) else {
        "x1": min(x1, x2), "y1": min(y1, y2), "x2": max(x1, x2), "y2": max(y1, y2)}
    if mode == "view":
        if region:
            BRIDGE.call("frame_view", {**region, "settle": 0.6})
        res = BRIDGE.call("capture_view")
        path = wait_for_image(win_to_linux(res["folder"]))
        img = PILImage.open(path)
        return [dumps({"mode": "view", "camera_bounds": res.get("bounds"), "file": str(path)}), encode(img, max_size)]

    # map mode: render big enough that a cropped region still has detail
    res = BRIDGE.call("capture_map", {"maxDimension": 4096 if region else 2048}, timeout=60)
    path = win_to_linux(res["path"])
    img = PILImage.open(path).convert("RGB")
    # The preview covers the map's tile bounds shifted by half a tile
    # (calibrated against walls drawn at known coordinates).
    b = {k: v + PREVIEW_OFFSET for k, v in res["bounds"].items()}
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


AssetKind = Literal["object", "wall", "tilesheet"]


@mcp.tool(structured_output=False)
def get_asset(kind: AssetKind, asset_id: str) -> str:
    """Read a library asset's editable properties. kind: object (props), wall, tilesheet (floors and
    terrain). Objects also return their components with full property JSON (e.g. Light: radius,
    intensity, color, flicker; CORE: pivot, height, hasShadow)."""
    return dumps(BRIDGE.call("asset_get", {"kind": kind, "id": asset_id}))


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
    return dumps(BRIDGE.call("create_object_folder", {"name": name, "parentFolder": parent_folder}))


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
