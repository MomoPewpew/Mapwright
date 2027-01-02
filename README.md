# Mapwright

An [MCP](https://modelcontextprotocol.io) server that lets an LLM agent **build maps in
Draw Steel Codex**: drawing floors, walls and doors, shaping elevation, placing props, and taking
screenshots so it can check its own work.

> Unofficial fan project. Not affiliated with or endorsed by MCDM. "Draw Steel" and "Codex" belong
> to their owners.

```
Agent ──stdio── mapwright_server.py ──HTTP 127.0.0.1:47800── Codex Lua mod (mod/Main.lua)
                (MCP server + bridge)   Codex long-polls /next, posts /result
```

Codex's Lua sandbox can only make *outbound* HTTP calls, so the mod polls the local server for
commands, runs them inside the game, and posts the results back. It was developed on Linux with
Codex running under Proton, but nothing in the protocol is Linux-specific.

## Setup

1. **Python side**
   ```sh
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
2. **Codex side**: in Codex, create a code mod (e.g. "Mapwright") and *check it out* so it loads
   from disk. Codex only loads files listed in the mod's cloud record, so keep the single
   `Main.lua` (or add new files through the in-app Code Mods editor).
3. **Deploy the mod**: `python3 deploy_mod.py` copies `mod/Main.lua` into the checked-out folder and
   Codex hot-reloads it. Set `MAPWRIGHT_MOD_DIR` to your checkout folder (the default is the
   author's Proton path). The script writes in place, because Codex's watcher misses files that
   are replaced.
4. **Register the server**: copy `.mcp.json.example` to `.mcp.json` and fill in absolute paths
   (Claude Code picks it up at project scope), or add the same command to any MCP client.
5. Be in a game as Director. The server log says `Codex connected` once the mod polls.

Only one Mapwright server can run at a time (it owns port 47800; override with `MAPWRIGHT_PORT`
on both sides).

| Env var | Default | Meaning |
|---|---|---|
| `MAPWRIGHT_PORT` | `47800` | Bridge port (the mod's `BRIDGE_URL` must match) |
| `MAPWRIGHT_PROTON_PREFIX` | `~/.steam/steam/steamapps/compatdata/2902740/pfx` | Used to turn Codex's Windows paths into Linux paths |
| `MAPWRIGHT_DOCS_DIR` | `<Codex install>/mcp-server/lua-api-docs` | Codex's bundled Lua API docs, for `lua_docs` |
| `MAPWRIGHT_MOD_DIR` | author's checkout | Where `deploy_mod.py` writes |

## Tools

| Area | Tools |
|---|---|
| State | `get_state`, `list_maps`, `create_map`, `change_map` |
| Asset search | `list_assets` (floors, walls, objects, terrain, tilesheets, biomes, brushes) |
| Geometry | `build_room`, `paint_floor`, `draw_walls`, `add_door`, `erase`, `draw_geometry_raw` |
| Generation | `build_floorplan` (a whole floor plan from overlapping rectangles: one floor and outer wall outline, interior walls, doors cut in), `build_dungeon` (rooms plus connections: straight or L corridors, and routed ones with doglegs and detours when those don't fit or would cross another room; doors cut and placed) |
| Floors and storeys | `create_floor` (new storeys go under the roof floor), `set_floor_properties` (incl. ceilings), `delete_floor`, `add_stairs` (Codex's markup stairs: tokens change floor at the top, the floor above gets a hole; optional stairs art fitted over the flight), `add_teleporter` (linked teleporters for ladders, trapdoors and portals, across floors or maps), `build_roof` (paints the building's footprint on the roof floor) |
| Lighting | `set_lighting` (time of day, ambient light, indoor/outdoor colours, underground illumination), `light_room` (wall, ceiling or floor lights for a room, spaced by their light radius, clear of doors and furniture) |
| Zones | `list_zone_types`, `add_zone`, `list_zones`, `remove_zone`, `check_tiles` (difficult terrain, water, concealment...) |
| Terrain | `set_elevation`, `sample_altitude`, `fill_terrain` |
| Props | `furnish_room` (props or furnishing groups by rule: along walls, corners, centre, grid, scatter; doorways kept clear), `place_group` (a table with chairs, a bed with nightstands and a chest, a desk with its chair, or your own group, turned as one piece), `place_objects` (with per-instance `elevation` and component settings), `measure_objects`, `list_map_objects`, `update_objects`, `delete_objects` (by id, area or name), `undo_placement` |
| NPCs | `place_npcs` (bestiary creatures as tokens, into a party such as Non-Combatants, optionally renamed), `list_bestiary`, `list_parties`, `list_tokens`, `delete_tokens` |
| Asset library | `get_asset`, `update_asset`, `duplicate_asset`, `create_asset` (from an image), `delete_asset`, `list_object_folders`, `create_object_folder` |
| Seeing | `screenshot`, `frame_view` |
| Other | `undo`, `redo`, `run_lua` (escape hatch), `lua_docs` |

Coordinates are map tiles; **x grows east, y grows north** (up on screen). Integers are **grid
lines**: tile (x, y) spans x..x+1 and y..y+1, so a room from (0,0) to (6,4) is 6×4 tiles with its
walls on the grid. (Codex itself puts tile centres on integers; the server converts by 0.5.)

### Screenshots

- `mode="map"`: a clean render of the map (lit, no UI or tokens) from `MapExport:CapturePreview`,
  cropped to any tile rectangle, optionally with a labelled tile grid so the agent can read
  coordinates off the image.
- `mode="view"`: the live Codex frame as the user sees it (UI, grid, tokens, door icons) from
  `dmhub.RecordScreenFrames`, with the same optional tile grid. This works even when the window is
  covered, but **only in tabletop mode**.

## Findings and gotchas

- The Lua sandbox has strict globals: reading an unset global throws. `load` exists, `loadstring`
  does not.
- Many wall types are *invisible* markup walls (rules only, no art). Use
  `list_assets kind=walls visible_only=true` for walls that draw.
- Codex world coordinates put tile centres on integers. The preview image runs from the centre of
  the first tile to the centre of the last, i.e. the map bounds shrunk by half a tile on every side.
- `ExecutePolygonOperation` with `erase` does nothing unless `walls` and/or `floor` is set, and the
  erase lands asynchronously: a paint sent straight after it can be swallowed (the mod waits 0.4 s).
- **Never leave an op with `floor=true` and no `tileid`.** `floor` and `closed` default to true, and
  Codex applies every such op as a floor op, which calls `polygons.ContainsKey(op.tileid)`. A null
  tileid throws `ArgumentNullException` on every later floor rebuild, and every door toggle triggers
  one. Ops can't be deleted from Lua, so a map with such an op has to be rebuilt. Mapwright now sends
  `floor=false` on ops that draw no floor, and gives floor erases a real tileid (an erase clears
  every tilesheet, its own included).
- Door art is drawn in a fixed orientation whatever the path direction: the art's left end lands at
  the lower x (or y) end. For double doors, use a mirrored copy of the art on one leaf so the handles
  meet in the middle.
- Object spawns are not in the engine undo stack; `undo_placement` removes the props from recent
  `place_objects` calls instead.
- New floors: `CreateFloor` returns nothing. Find the new floor by diffing ids, and wait until its
  `floorIndex >= 0` before renaming it, or the default name overwrites yours. Deleted floors and
  objects linger in lists with `valid == false`.
- Zones (`SetMarkupZone`) use the keywords in `dmhub.GetTable("environmentalKeywords")`; their
  stripes only show while Codex's markup overlay is on. `dmhub.IsLocDifficultTerrain` checks the rules.
- Placed props need a moment to load before a map render includes them (the mod waits 0.75 s).
- Engine undo covers geometry and elevation, not object placement. Remove props with
  `delete_objects`. Undo also has to wait ~0.3 s after an edit, or it hits the previous entry.
- Props are placed by their pivot, which is usually the art's centre but not always: wall lamps
  have it at the mount. `measure_objects` reports the offset (`cx`, `cy`) and the furnishing tools
  correct for it. Rotation is counter-clockwise; most furniture art has its back to the north,
  wall-mounted torches to the west. Some assets spawn turned (their CORE rotation), so measuring
  sets rotation 0 first.
- `LuaObjectInstance.area` is a prop's rendered bounds (unrotated). Names like `_2x1` are often
  wrong, so `measure_objects` spawns a local, never-uploaded copy and reads it, with two catches:
  a spawn whose art wasn't cached yet never gets an area (measure twice), and spawns grow in over
  about a second (wait for the area to settle).
- Tool errors: the MCP SDK only shows the message of a `ToolError`; anything else becomes
  "Error executing tool X". Mapwright wraps every tool so Codex's Lua errors reach the agent.
- `MapFloorLua`'s id field is `floorid`.
- Asset editing: `ObjectNodeLua:Duplicate()` returns no id, so Mapwright copies objects with
  `assets:UploadNewObject` instead. An object's scale lives in its CORE component. Walls are
  recoloured with `tint` (it multiplies); their `hueshift` has no visible effect. Tilesheets respond
  to `hueshift`. Image rules: walls need multiples of 128×64 px, floors multiples of 128 px,
  terrain square multiples of 128 px. Objects are imported through `dmhub.CreateObjectImporter`.
- Tilesheets: without `oneLargeTile=true` Codex picks random cells of the image per tile, which
  looks patchy for large textures; `randomOrientation=false` stops cells being rotated. `scale`
  works in powers of two (each step doubles or halves the texture's size on the map).
- Openable doors can be made from door art: pad it to a wall strip (e.g. 256×128 px for a
  2-tile door) and create it as a wall with `openable: true`. It also needs `openSound` and
  `closeSound`: without them Codex throws a null-key exception on every toggle, so Mapwright copies
  them from an existing door wall type when they're missing.
- `measure_objects` spawns at most 4 props at a time; larger batches starve the art loader and
  every measurement times out.
- `UploadNewObjectFolder` returns no id; `create_object_folder` finds the new folder by diffing
  the folder list.
- Library object components are keyed by class name or by GUID; match them by their `name`
  ("Light", "Teleporter", "Wall Attachment").
- Per-instance component edits (elevation, a teleporter's link name, a light's radius) are lost if
  made right after a spawn, because the spawn's own upload wins. The mod waits a second, then calls
  `SetAndUploadProperties` on the placed object.
- Markup stairs are not objects: they're a `markupZones` record on the lower floor,
  `{category="stairs", width, points, cutHole, ord, upFloor}`, with `points` the centerline from
  bottom to top in world coordinates. The engine derives the ramp, the top edge and the hole.
  `dmhub.DebugStairways(loc)` describes them.
- Floors are reordered by assigning a reordered list to `map.floors`, as the floors panel does. The
  list must leave out deleted floors (`valid == false`), or the assignment is silently ignored.
- Wall art draws over props and reaches a little into the room, so a thin prop flush with a thick
  wall can vanish under it (`furnish_room(wall_gap=...)`).
- Map renders draw a storey that lies under another one with parallax: its props and walls appear
  shifted (about 0.45 tiles north in the lab), and the upper storey's walls draw over it. Judge
  positions there from `list_map_objects` or from a render of the upper floor, not from the
  lower floor's picture.
- NPC tokens come from the bestiary with `game.SpawnBestiaryOnMap`; setting `token.partyId` puts
  one in a party (Codex then reports `ownerId = "PARTY"`). Parties are `dmhub.GetTable("parties")`.
  A spawn on a taken tile goes to the nearest free one.
- Top-down stairs art doesn't show reliably which end is the top, so `add_stairs` takes `art_up`
  (the art's climbing direction at rotation 0). Stairs props with their own Stairway component get
  it disabled, so only the markup stairs move tokens.

## TODO

- [x] **Asset editing**: create (from an image file), duplicate, edit and delete library assets:
      objects (including components such as Light), walls and floor/terrain tilesheets.
- [x] A dungeon from a room list with corridor routing (`build_dungeon`).
- [x] Furnishing helpers: props along walls, in corners, centred, grids, scatter (`furnish_room`).
- [x] Furnishing groups: a table with chairs around it, beds with chests, as one unit (`place_group`, group items in `furnish_room`).
- [x] Lighting and time of day (`set_lighting`).
- [x] Place light sources by intent (`light_room`).
- [x] Draw Steel markup zones: difficult terrain, water, concealment.
- [x] Create, rename and delete floors.
- [x] Roofs and ceilings, stairs and links between floors (`build_roof`, `add_stairs`, `add_teleporter`).
- [x] A tile-grid overlay for `view` screenshots.
- [x] Undo for prop placement (`undo_placement`, a journal of placed ids).
- [x] Smarter corridors: doglegs and routing around rooms when neither L shape is free.
- [x] Stairs art: `add_stairs(art_asset_id=...)` fits a stairs prop over the flight.
- [x] A fractional wall gap for wall-side props (`wall_gap` in `furnish_room`).
- [x] NPC tokens from the bestiary, placed into parties (`place_npcs`).

## Debugging

- While the server runs: `curl -s -X POST 127.0.0.1:47800/call -d '{"cmd":"eval","args":{"code":"return game.currentMapId"}}'`
- `tools/mcp_call.py OUTDIR '[["get_state", {}]]'` drives the server as an MCP client and saves
  images.
- Codex's log (`.../LocalLow/MCDM/Codex/Player.log`) shows the mod as `LUA: [Mapwright] ...`.

## License

MIT
