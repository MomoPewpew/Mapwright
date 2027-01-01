# Mapwright

An [MCP](https://modelcontextprotocol.io) server that lets an AI agent (e.g. Claude) **build maps in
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
| Terrain | `set_elevation`, `sample_altitude`, `fill_terrain` |
| Props | `place_objects`, `list_map_objects`, `update_objects`, `delete_objects` |
| Asset library | `get_asset`, `update_asset`, `duplicate_asset`, `create_asset` (from an image), `delete_asset`, `list_object_folders`, `create_object_folder` |
| Seeing | `screenshot`, `frame_view` |
| Other | `undo`, `redo`, `run_lua` (escape hatch), `lua_docs` |

Coordinates are map tiles; **x grows east, y grows north** (up on screen).

### Screenshots

- `mode="map"`: a clean render of the map (lit, no UI or tokens) from `MapExport:CapturePreview`,
  cropped to any tile rectangle, optionally with a labelled tile grid so the agent can read
  coordinates off the image.
- `mode="view"`: the live Codex frame as the user sees it (UI, grid, tokens, door icons) from
  `dmhub.RecordScreenFrames`. This works even when the window is covered, but **only in tabletop
  mode**.

## Findings and gotchas

- The Lua sandbox has strict globals: reading an unset global throws. `load` exists, `loadstring`
  does not.
- Many wall types are *invisible* markup walls (rules only, no art). Use
  `list_assets kind=walls visible_only=true` for walls that draw.
- The preview image covers the map bounds shifted by -0.5 tile (`PREVIEW_OFFSET`).
- Placed props need a moment to load before a map render includes them (the mod waits 0.75 s).
- Engine undo covers geometry and elevation, not object placement. Remove props with
  `delete_objects`. Undo also has to wait ~0.3 s after an edit, or it hits the previous entry.
- Prop art sits ~0.5 tile north of its x,y, and higher on raised ground.
- `MapFloorLua`'s id field is `floorid`.
- Asset editing: `ObjectNodeLua:Duplicate()` returns no id, so Mapwright copies objects with
  `assets:UploadNewObject` instead. An object's scale lives in its CORE component. Walls are
  recoloured with `tint` (it multiplies); their `hueshift` has no visible effect. Tilesheets respond
  to `hueshift`. Image rules: walls need multiples of 128×64 px, floors multiples of 128 px,
  terrain square multiples of 128 px. Objects are imported through `dmhub.CreateObjectImporter`.

## TODO

- [x] **Asset editing**: create (from an image file), duplicate, edit and delete library assets:
      objects (including components such as Light), walls and floor/terrain tilesheets.
- [ ] Higher-level generation: a dungeon from a room list, corridor routing between doors,
      furnishing rooms (props along walls, tables with chairs).
- [ ] Lighting and time of day: ambient light and darkness, placing light sources by intent.
- [ ] Draw Steel markup zones: difficult terrain, water, concealment (`MapFloorLua:SetMarkupZone`).
- [ ] Multi-floor tools: create, rename and delete floors, roofs and ceilings, and stairs between floors.
- [ ] A tile-grid overlay for `view` screenshots (map camera bounds onto the captured frame).
- [ ] Undo for prop placement (a Mapwright-side journal of placed ids).

## Debugging

- While the server runs: `curl -s -X POST 127.0.0.1:47800/call -d '{"cmd":"eval","args":{"code":"return game.currentMapId"}}'`
- `tools/mcp_call.py OUTDIR '[["get_state", {}]]'` drives the server as an MCP client and saves
  images.
- Codex's log (`.../LocalLow/MCDM/Codex/Player.log`) shows the mod as `LUA: [Mapwright] ...`.

## License

MIT
