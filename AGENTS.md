# Notes for agents building maps with Mapwright

This file is a retrospective of building the first real map with Mapwright: a fairy court with a
throne room, courtroom, antechamber, offices and a round study. It was played in a live game, not
a test game. Read it before building a map. The rules at the top come from mistakes that reached
the user.

## Hard rules

1. **No op with `floor=true` and no `tileid`, ever.** `floor` and `closed` default to true in
   `ExecutePolygonOperation`. Codex sends every such op through its floor code, which calls
   `polygons.ContainsKey(op.tileid)`. A null `tileid` throws `ArgumentNullException` on every later
   floor rebuild, and every door toggle causes a rebuild. **Ops cannot be deleted from Lua**, so one
   bad op poisons the floor for good, and the only fix is to rebuild the floor or the map. The
   server now guards `draw_geometry` (walls-only ops get `floor=false`, floor erases get a real
   `tileid`). Raw `run_lua` calls to `ExecutePolygonOperation` bypass that guard: pass `floor=false`
   yourself on anything that isn't a floor fill.
2. **Build in one clean pass, and don't erase to fix things.** Every erase stays in the map's
   history forever. It also cuts the walls it touches: a 0.5-wide erase rectangle across a doorway
   took 0.25 tiles off the walls meeting the door, and players could see through the gaps. Plan the
   whole floor (walls, door gaps, doors), check it offline, then draw it. If it comes out wrong on a
   new map, delete the floor and draw it again; don't patch it with erases.
3. **Test doors by toggling them, then read the log.** A clean screenshot proves nothing about
   doors. Toggle every door with `MapFloorLua:SetDoorState{opid=..., open=true, silent=true}`,
   close them again, then grep `Player.log` (in `AppData/LocalLow/MCDM/Codex`) for
   `UpdateGameDetails threw` or `ApplyFloorOperation`. Look at enough of the log: once I checked
   only the last 400 lines and wrongly decided a toggle was clean.
4. **In the user's real game, ask before anything destructive.** Deleting a floor that has player
   tokens on it counts. Offering "build it as a new map, you delete the old one" worked well. Also,
   game-wide settings (ambient light, time of day) are shared by every map, so leave them alone.

## Doors

- Doors are 1 tile wide unless the user wants grand doors (the main entrance here was 2+2 tiles).
  I first made 2- and 3-tile doors everywhere, and the user corrected that.
- The library's stock "Door" wall is invisible. For a visible door, make a wall asset from door
  art with `openable: true`. 128 px of wall image covers 1 tile, so a 1-tile door is 128×64 and a
  2-tile door is 256×128. It also needs `openSound`/`closeSound` (copy them from the stock Door;
  `create_asset`/`update_asset` now do this automatically).
- Door art is drawn in a fixed orientation whatever the path direction: the image's left end lands
  at the lower x (or y) end. For double doors, create a mirrored copy of the art and use it on the
  leaf at the higher coordinate, so the handles meet in the middle.
- Door ends must land exactly on wall ends. `plan_floorplan`/`build_floorplan` cut door gaps out
  of the outline, so the walls meet them. Doors in curved walls: leave an open gap in the straight
  wall (`"door": false`), then draw the curve's own short stubs up to the door.

## Props

- **Measure, don't guess.** Library props from the big packs come in at about twice Dungeondraft
  scale (128 px per tile), so they usually want `scale ≈ 0.5`. Art imported with `create_asset`
  comes in at Dungeondraft scale. Names like `_2x1` are often wrong. `measure_objects` works in
  batches of 4 (the server now splits larger requests).
- Rotation is counter-clockwise, and most furniture art has its back to the north. Check every
  piece that faces something (chairs at desks, thrones, sofas, a reception desk facing the door,
  a piano keyboard facing the room) in a zoomed `screenshot`. I got the concierge desk and the
  piano wrong at first.
- A small prop placed on a table can end up hidden under it whatever the `zorder`. Combine the two
  into one image instead: the buffet table with its dishes became a single asset.
- Hanging things (chandeliers) need elevation. That's the instance's CORE component:
  `obj.components.CORE:SetAndUploadProperties{elevation = "elevation", elevationAmount = 3}`.
  `o:ComponentToJson("CORE")` reads it back; `o.components.CORE.properties` returns nil.
- Keep the fighting space clear when a scene needs it: the courtroom centre stayed empty for a
  duel.

## Storeys, stairs and lights

- Furnish first, then `light_room`: it keeps lights off the furniture already in the room.
  Ceiling lights get elevation 3; wall lights go by their mount, which `light_room` finds from the
  art's pivot.
- Furnishing groups (`place_group`, or `{"group": ...}` items in `furnish_room`) keep chairs
  around tables and nightstands beside beds when the room is rearranged. Library tables are about
  twice Dungeondraft scale, so give the group `table_scale`/`chair_scale` or it won't fit.
- `create_floor` puts a new storey under the roof floor. `add_stairs` then connects it; pass
  `art_asset_id` for the look and check in a screenshot that the art climbs the right way (flip
  `art_up` if not). Check a flight with `dmhub.DebugStairways(core.Loc{x=..., y=...})` through
  `run_lua`: map renders don't show the hole.
- A storey under another one renders with parallax (shifted, the upper walls drawn over it). Don't
  "fix" positions there from the picture: I once mistook that shift for a placement bug.
- For ladders, trapdoors and portals, use `add_teleporter` with one shared link name at each end.

## NPCs

- `place_npcs` puts bestiary creatures on the map; bystanders go in the "Non-Combatants" party,
  foes in "Enemies" (`list_parties` shows the game's own names). Check the returned positions: a
  taken tile moves the token. In the user's real game, never delete tokens you didn't place.

## Floors and textures

- For tilesheets made from big seamless textures, set `oneLargeTile=true` (otherwise Codex
  samples random cells and it looks patchy), `randomOrientation=false`, and pick `scale` in powers
  of two so one stone or plank course lines up with the grid.
- A raised dais: `set_elevation` plus a different floor texture, so the height also shows in a
  flat render.
- Go easy on an accent colour when asked ("likes mint, don't overdo it"): one runner carpet, some
  banners, upholstery and a tablecloth were enough.
- Map bounds: `m:MarkUndo(); m.dimensions = {x1=..., y1=..., x2=..., y2=...}; m:Upload("...")`.
  Use the named table; a positional `{a,b,c,d}` silently gives you a 2×2 map.

## Art you may not publish

Art from licensed packs on the user's machine may be imported into their own games with
`create_asset`, but it must never be committed to this repository or published anywhere. Keep
working files in the session scratchpad.

## Workflow that worked

1. Read the brief and any campaign notes; note which scenes will happen there (RP, a duel).
2. Write the layout as data (rectangles, interior walls, doors) and run `plan_floorplan` offline.
   Check the wall polylines and door gaps before touching the game.
3. Create textures and wall/door assets first, then draw the whole layout in one pass.
4. Screenshot the overview, then each room zoomed in with the grid on.
5. Snapshot the props to a file (asset, position, rotation, scale, zorder, CORE JSON) before any
   risky operation, so they can be recreated exactly.
6. Toggle-test every door and check the log (rule 3).
7. Report with an overview image, and list what you couldn't fix or chose not to.

## Mistakes in order, and what they cost

| Mistake | Symptom | Cost |
|---|---|---|
| Whole-map erase ops without `tileid` | A null-key exception on every door toggle | A full rebuild as a new map |
| Doors replaced with narrow erase rectangles | Cracks next to doors; stale invisible door ops | Part of the rebuild |
| Door wall without sounds | Suspected cause of the errors; it wasn't | A wrong fix shipped first |
| Checking only the log tail | Reported a door as clean when it wasn't | Lost the user's trust on that point |
| Door widths guessed at 2–3 tiles | User correction | Rebuild |
| Handle orientation not checked | Double doors with handles on the outside | Mirrored door assets |
| Props stacked on a table | Plate invisible | A combined table asset |
| Chandeliers at floor height | User fixed them by hand | Elevation now part of the checklist |

The common thread: I verified what a screenshot shows and not how the map behaves in play. Before
calling a map done, check doors, vision through walls and hanging props.
