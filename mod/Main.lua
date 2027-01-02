local mod = dmhub.GetModLoading()

--------------------------------------------------------------------------------
-- Mapwright Bridge
-- Polls the Mapwright MCP server (127.0.0.1:47800) for commands and posts
-- results back. Codex Lua can only make outbound HTTP calls, so we long-poll
-- /next. Every handler runs inside pcall and replies exactly once.
--
-- Canonical source: CodexMCP/mod/Main.lua. Deploy with `python deploy_mod.py`
-- (Codex hot-reloads only on in-place writes).
--------------------------------------------------------------------------------

local BRIDGE_URL = "http://127.0.0.1:47800"
local VERSION = "0.7.0"

local function Log(msg)
	print("[Mapwright] " .. tostring(msg))
end

-- Each (re)load gets a new generation; older poll loops notice and stop,
-- so a hot reload doesn't leave two loops polling at once.
-- The sandbox errors on reading an unset global, hence the pcall.
local _, prevGeneration = pcall(function() return MapwrightBridgeGeneration end)
MapwrightBridgeGeneration = (tonumber(prevGeneration) or 0) + 1
local myGeneration = MapwrightBridgeGeneration
-- Unique per load (survives Codex restarts resetting the counter).
local myLoadId = tostring(myGeneration) .. "-" .. tostring(math.floor((dmhub.Time() or 0) * 1000))

local function SafeGet(fn)
	local ok, val = pcall(fn)
	if ok then return val end
	return nil
end

--------------------------------------------------------------------------------
-- Helpers
--------------------------------------------------------------------------------

-- JSON can't carry userdata: turn {r,g,b[,a]} tables into colors.
local function ToEngineValue(v)
	if type(v) == "table" and v.r ~= nil and v.g ~= nil and v.b ~= nil then
		return core.Color { r = v.r, g = v.g, b = v.b, a = v.a or 1 }
	end
	return v
end

local function V4ToRect(v)
	if v == nil then return nil end
	return { x1 = v.x, y1 = v.y, x2 = v.z, y2 = v.w }
end

local function ResolveFloor(args)
	if args.floorid ~= nil then
		local f = game.GetFloor(args.floorid)
		if f == nil then error("no floor with id " .. tostring(args.floorid)) end
		return f
	end
	local f = game.currentFloor
	if f == nil then error("no current floor (not in a game / no map loaded?)") end
	return f
end

local function FloorInfo(f)
	return {
		id = SafeGet(function() return f.floorid end),
		description = SafeGet(function() return f.description end),
		floorIndex = SafeGet(function() return f.floorIndex end),
		isPrimaryLayer = SafeGet(function() return f.isPrimaryLayerOnFloor end),
		parentFloor = SafeGet(function() return f.parentFloor end),
		layerDescription = SafeGet(function() return f.layerDescription end),
		invisible = SafeGet(function() return f.invisible end),
		locked = SafeGet(function() return f.locked end),
		opacity = SafeGet(function() return f.opacity end),
		hasCeiling = SafeGet(function() return f.hasCeiling end),
		roof = SafeGet(function() return f.roof end),
		ceiling = SafeGet(function() return f.ceiling end),
		floorHeightInTiles = SafeGet(function() return f.floorHeightInTiles end),
	}
end

local function MapInfo(m, withFloors)
	local info = {
		id = m.id,
		name = SafeGet(function() return m.description end),
		bounds = V4ToRect(SafeGet(function() return m.dimensions end)),
		defaultFloorId = SafeGet(function() return m.defaultFloorId end),
		groundLevel = SafeGet(function() return m.groundLevel end),
		current = (m.id == SafeGet(function() return game.currentMapId end)),
	}
	if withFloors then
		local floors = {}
		for _, f in ipairs(SafeGet(function() return m.floors end) or {}) do
			-- deleted floors linger in the list as invalid entries
			if SafeGet(function() return f.valid end) ~= false then
				floors[#floors + 1] = FloorInfo(f)
			end
		end
		info.floors = floors
	end
	return info
end

local function Matches(text, query)
	if query == nil or query == "" then return true end
	text = string.lower(tostring(text or ""))
	for word in string.gmatch(string.lower(query), "%S+") do
		if not string.find(text, word, 1, true) then return false end
	end
	return true
end

local function KeywordsText(kw)
	if type(kw) ~= "table" then return tostring(kw or "") end
	local parts = {}
	for k, v in pairs(kw) do
		if type(k) == "string" then parts[#parts + 1] = k end
		if type(v) == "string" then parts[#parts + 1] = v end
	end
	return table.concat(parts, " ")
end

-- Rendered size in tiles ({w, h}, before rotation, after scale), or nil while the art is loading.
local function AreaSize(o)
	local a = SafeGet(function() return o.area end)
	if a == nil then return nil end
	-- cx, cy: where the art's centre sits relative to the pivot (props with a pivot at an edge, such
	-- as wall lamps, are not centred on their position).
	local x, y = SafeGet(function() return o.x end) or 0, SafeGet(function() return o.y end) or 0
	return { w = a.x2 - a.x1, h = a.y2 - a.y1, cx = (a.x1 + a.x2) / 2 - x, cy = (a.y1 + a.y2) / 2 - y }
end

local function ObjectInfo(o)
	return {
		id = o.id,
		assetid = SafeGet(function() return o.assetid end),
		description = SafeGet(function() return o.description end),
		x = SafeGet(function() return o.x end),
		y = SafeGet(function() return o.y end),
		rotation = SafeGet(function() return o.rotation end),
		scale = SafeGet(function() return o.scale end),
		zorder = SafeGet(function() return o.zorder end),
		locked = SafeGet(function() return o.locked end),
		size = AreaSize(o),
	}
end

--------------------------------------------------------------------------------
-- Command handlers.
-- handler(args, reply): call reply(ok, resultOrError) exactly once,
-- synchronously or later (for async engine calls). Throwing = error reply.
--------------------------------------------------------------------------------
local Handlers = {}

Handlers.ping = function(args, reply)
	reply(true, { version = VERSION, generation = myGeneration })
end

Handlers.get_state = function(args, reply)
	local cam = SafeGet(function() return dmhub.cameraPosition end)
	local m = SafeGet(function() return game.currentMap end)
	reply(true, {
		version = VERSION,
		isDM = SafeGet(function() return dmhub.isDM end),
		tabletopMode = SafeGet(function() return dmhub.tabletopMode end),
		currentMap = m and MapInfo(m, true) or nil,
		currentFloorId = SafeGet(function() return game.currentFloorId end),
		currentFloorIndex = SafeGet(function() return game.currentFloorIndex end),
		terrainFill = SafeGet(function() return dmhub.currentTerrainFill end),
		camera = cam and {
			x = cam.x, y = cam.y,
			zoom = SafeGet(function() return dmhub.cameraZoom end),
			bounds = SafeGet(function() return dmhub.cameraBounds end),
		} or nil,
	})
end

Handlers.list_maps = function(args, reply)
	local out = {}
	for _, m in pairs(game.maps or {}) do
		if SafeGet(function() return m.valid end) ~= false then
			out[#out + 1] = MapInfo(m, false)
		end
	end
	table.sort(out, function(a, b) return tostring(a.name) < tostring(b.name) end)
	reply(true, out)
end

Handlers.create_map = function(args, reply)
	local id = game.CreateMap({ description = args.name or "New Map" })
	if id == nil then error("game.CreateMap returned nil") end
	if args.switch ~= false then
		-- The manifest may take a moment to appear locally.
		dmhub.ScheduleWhen(function() return game.GetMap(id) ~= nil end, function()
			local m = game.GetMap(id)
			game.ChangeMap(m)
			dmhub.Schedule(0.5, function()
				reply(true, MapInfo(m, true))
			end)
		end)
	else
		reply(true, { id = id })
	end
end

Handlers.change_map = function(args, reply)
	local m = game.GetMap(args.mapid)
	if m == nil then error("no map with id " .. tostring(args.mapid)) end
	local floor = args.floorid and game.GetFloor(args.floorid) or nil
	game.ChangeMap(m, floor)
	dmhub.Schedule(0.5, function()
		reply(true, MapInfo(m, true))
	end)
end

-- CreateFloor returns nothing, so find the new floor by diffing ids.
Handlers.create_floor = function(args, reply)
	local m = game.currentMap
	if m == nil then error("no current map") end
	local before = {}
	for _, f in ipairs(m.floors) do before[f.floorid] = true end
	if args.parentFloor then
		m:CreateFloor { parentFloor = args.parentFloor }
	else
		m:CreateFloor()
	end
	-- Wait until the new floor is laid out (floorIndex >= 0): names set
	-- earlier are overwritten by the default "Floor N".
	local tries = 0
	dmhub.ScheduleWhen(function()
		tries = tries + 1
		for _, f in ipairs(game.currentMap.floors) do
			if not before[f.floorid] and (SafeGet(function() return f.floorIndex end) or -1) >= 0 then return true end
		end
		return tries > 600
	end, function()
		for _, f in ipairs(game.currentMap.floors) do
			if not before[f.floorid] then
				if args.name then f.description = args.name end
				for k, v in pairs(args.properties or {}) do f[k] = v end
				if args.belowFloor and not args.parentFloor then
					-- New floors land on top; move it under the given floor (e.g. the roof), as the
					-- floors panel does when a floor is dragged: reassign the reordered list.
					-- (The list keeps deleted floors, valid == false; the setter ignores a list with them.)
					local floors = {}
					for _, g in ipairs(game.currentMap.floors) do
						if g.valid and g.floorid ~= f.floorid then floors[#floors + 1] = g end
					end
					local to
					for i, g in ipairs(floors) do
						if g.floorid == args.belowFloor then to = i end
					end
					if to == nil then error("no floor " .. tostring(args.belowFloor) .. " to go below") end
					table.insert(floors, to, f)
					game.currentMap.floors = floors
				end
				reply(true, FloorInfo(f))
				return
			end
		end
		reply(false, "the new floor did not appear")
	end)
end

Handlers.delete_floor = function(args, reply)
	if args.floorid == nil then error("floorid is required") end
	if args.floorid == SafeGet(function() return game.currentFloorId end) then
		error("switch to another floor before deleting the current one")
	end
	game.DeleteFloor(args.floorid)
	reply(true, { deleted = args.floorid })
end

Handlers.set_floor_properties = function(args, reply)
	local f = ResolveFloor(args)
	for k, v in pairs(args.properties or {}) do
		f[k] = v
	end
	reply(true, FloorInfo(f))
end

Handlers.list_assets = function(args, reply)
	local kind = args.kind or "objects"
	local limit = args.limit or 50
	local q = args.query
	local out = {}
	local total = 0
	local function add(entry, searchText)
		if not Matches(searchText, q) then return end
		total = total + 1
		if #out < limit then out[#out + 1] = entry end
	end

	if kind == "floors" then
		for id, t in pairs(assets.floors) do
			add({ id = id, name = t.description }, t.description)
		end
	elseif kind == "tilesheets" or kind == "terrain" then
		for id, t in pairs(assets.tilesheets) do
			local isFloor = assets.floors[id] ~= nil
			if kind == "tilesheets" or not isFloor then
				add({ id = id, name = t.description, buildingFloor = isFloor }, t.description)
			end
		end
	elseif kind == "walls" then
		for id, w in pairs(assets.walls) do
			local invisible = SafeGet(function() return w.invisible end) == true
			local openable = SafeGet(function() return w.openable end) == true
			if not (args.visibleOnly and invisible) then
				add({ id = id, name = w.description, invisible = invisible, door = openable,
					wallHeight = SafeGet(function() return w.wallHeight end) },
					w.description .. (openable and " door" or "") .. (invisible and " invisible" or " visible"))
			end
		end
	elseif kind == "objects" then
		for id, o in pairs(assets.allObjects) do
			if not SafeGet(function() return o.isfolder end) then
				local comps = {}
				-- Component keys are class names or GUIDs; the display name ("Light") is what matters.
				for k, c in pairs(SafeGet(function() return o.components end) or {}) do
					local name = SafeGet(function() return c.name end)
					if k ~= "CORE" and type(name) == "string" then comps[#comps + 1] = name end
				end
				local kw = KeywordsText(SafeGet(function() return o.keywords end))
				add({ id = id, name = o.description, components = comps, keywords = kw },
					tostring(o.description) .. " " .. kw .. " " .. table.concat(comps, " "))
			end
		end
	elseif kind == "biomes" then
		for id, b in pairs(assets.biomes) do
			add({ id = id, name = SafeGet(function() return b.description end) }, SafeGet(function() return b.description end))
		end
	elseif kind == "brushes" then
		for id, b in pairs(assets.brushes) do
			add({ id = id, name = SafeGet(function() return b.description end) }, SafeGet(function() return b.description end))
		end
	else
		error("unknown asset kind " .. tostring(kind))
	end
	table.sort(out, function(a, b) return tostring(a.name) < tostring(b.name) end)
	reply(true, { kind = kind, total = total, returned = #out, items = out })
end

-- Thin pass-through to MapFloorLua:ExecutePolygonOperation.
Handlers.draw_geometry = function(args, reply)
	local f = ResolveFloor(args)
	local op = {}
	for _, k in ipairs({ "points", "tileid", "wallid", "wallheight", "erase", "eraseInvisibleOnly",
		"walls", "floor", "solid", "closed", "terrain", "layer", "fade",
		"doorOpen", "doorLocked", "doorSecret" }) do
		if args[k] ~= nil then op[k] = args[k] end
	end
	if op.points == nil or #op.points == 0 then error("points is required") end
	local result = f:ExecutePolygonOperation(op)
	if op.erase then
		-- Erases apply asynchronously: a paint sent straight after can be swallowed.
		dmhub.Schedule(0.4, function() reply(true, { floorid = f.floorid, result = result }) end)
	else
		reply(true, { floorid = f.floorid, result = result })
	end
end

Handlers.change_elevation = function(args, reply)
	local f = ResolveFloor(args)
	local op = {
		type = args.type or "rectangle",
		opacity = args.opacity or 1,
		height = args.height,
		add = args.add == true,
		blend = args.blend,
		recalculateTokenElevation = args.recalculateTokenElevation ~= false,
	}
	if args.p1 then op.p1 = core.Vector2(args.p1.x, args.p1.y) end
	if args.p2 then op.p2 = core.Vector2(args.p2.x, args.p2.y) end
	if args.center then op.center = core.Vector2(args.center.x, args.center.y) end
	if args.radius then
		if type(args.radius) == "table" then
			op.radius = core.Vector2(args.radius.x, args.radius.y)
		else
			op.radius = args.radius
		end
	end
	if args.points then
		local pts = {}
		for _, p in ipairs(args.points) do pts[#pts + 1] = core.Vector2(p[1], p[2]) end
		op.points = pts
	end
	f:ChangeElevation(op)
	reply(true, { floorid = f.floorid })
end

Handlers.sample_altitude = function(args, reply)
	local f = ResolveFloor(args)
	local out = {}
	for _, p in ipairs(args.points or {}) do
		local alt = SafeGet(function() return f:GetAltitudeAtLoc(core.Loc { x = p[1], y = p[2] }) end)
		out[#out + 1] = { x = p[1], y = p[2], altitude = alt }
	end
	reply(true, out)
end

Handlers.fill_terrain = function(args, reply)
	dmhub.FillTerrain(args.terrainid)
	reply(true, { terrainFill = SafeGet(function() return dmhub.currentTerrainFill end) })
end

-- Per-instance component edits: {componentName or key = {prop = value}}; "CORE" takes elevation.
local function ApplyInstanceComponents(o, edits)
	local errors = {}
	for key, props in pairs(edits) do
		local c = SafeGet(function() return o.components[key] end)
		if c == nil then
			for _, c2 in pairs(SafeGet(function() return o.components end) or {}) do
				if SafeGet(function() return c2.name end) == key then c = c2 end
			end
		end
		if c == nil then
			errors[#errors + 1] = "no component " .. tostring(key)
		else
			local vals = {}
			for pk, pv in pairs(props) do vals[pk] = ToEngineValue(pv) end
			local ok, err = pcall(function() c:SetAndUploadProperties(vals) end)
			if not ok then errors[#errors + 1] = tostring(key) .. ": " .. tostring(err) end
		end
	end
	return errors
end

local function InstanceEdits(spec)
	local edits = nil
	for key, props in pairs(spec.components or {}) do
		edits = edits or {}
		edits[key] = props
	end
	if spec.elevation ~= nil then
		edits = edits or {}
		edits.CORE = edits.CORE or {}
		edits.CORE.elevation = "elevation"
		edits.CORE.elevationAmount = spec.elevation
	end
	return edits
end

Handlers.place_objects = function(args, reply)
	local f = ResolveFloor(args)
	local placed = {}
	local later = {}
	for i, spec in ipairs(args.objects or {}) do
		local inst = f:SpawnObjectLocal(spec.assetid, { posx = spec.x, posy = spec.y })
		if inst == nil then
			placed[#placed + 1] = { index = i, error = "spawn failed for asset " .. tostring(spec.assetid) }
		else
			if spec.scale ~= nil then inst.scale = spec.scale end
			if spec.rotation ~= nil then inst.rotation = spec.rotation end
			if spec.zorder ~= nil then inst.zorder = spec.zorder end
			inst:Upload()
			local info = ObjectInfo(inst)
			placed[#placed + 1] = info
			local edits = InstanceEdits(spec)
			if edits then later[#later + 1] = { id = inst.id, edits = edits, info = info } end
		end
	end
	if #later == 0 then
		reply(true, { floorid = f.floorid, placed = placed })
		return
	end
	-- Component edits made right after a spawn are lost (the spawn's own upload wins): wait.
	dmhub.Schedule(1.0, function()
		for _, l in ipairs(later) do
			local o = f:GetObject(l.id)
			if o == nil then
				l.info.error = "placed, but not found again to set its components"
			else
				local errors = ApplyInstanceComponents(o, l.edits)
				if #errors > 0 then l.info.componentErrors = errors end
			end
		end
		reply(true, { floorid = f.floorid, placed = placed })
	end)
end

Handlers.list_map_objects = function(args, reply)
	local f = ResolveFloor(args)
	local r = args.rect
	local out, total = {}, 0
	local limit = args.limit or 200
	for _, o in pairs(f.objects or {}) do
		if SafeGet(function() return o.valid end) == false then goto continue end -- deleted, still listed
		local x, y = SafeGet(function() return o.x end), SafeGet(function() return o.y end)
		local inRect = r == nil or (x ~= nil and x >= r.x1 and x <= r.x2 and y >= r.y1 and y <= r.y2)
		if inRect and Matches(SafeGet(function() return o.description end), args.query) then
			total = total + 1
			if #out < limit then out[#out + 1] = ObjectInfo(o) end
		end
		::continue::
	end
	reply(true, { floorid = f.floorid, total = total, items = out })
end

Handlers.update_objects = function(args, reply)
	local f = ResolveFloor(args)
	local out = {}
	for _, spec in ipairs(args.objects or {}) do
		local o = f:GetObject(spec.id)
		if o == nil then
			out[#out + 1] = { id = spec.id, error = "not found on this floor" }
		else
			for _, k in ipairs({ "x", "y", "rotation", "scale", "zorder" }) do
				if spec[k] ~= nil then o[k] = spec[k] end
			end
			o:Upload()
			local info = ObjectInfo(o)
			local edits = InstanceEdits(spec)
			if edits then
				local errors = ApplyInstanceComponents(o, edits)
				if #errors > 0 then info.componentErrors = errors end
			end
			out[#out + 1] = info
		end
	end
	reply(true, out)
end

Handlers.delete_objects = function(args, reply)
	local f = ResolveFloor(args)
	local out = {}
	for _, id in ipairs(args.ids or {}) do
		local o = f:GetObject(id)
		if o == nil then
			out[#out + 1] = { id = id, deleted = false, error = "not found on this floor" }
		else
			o:Destroy()
			out[#out + 1] = { id = id, deleted = true }
		end
	end
	reply(true, out)
end

-- Measure library objects: spawn each locally (never uploaded), wait until its art has loaded and
-- its spawn grow-in animation has settled (`area` stops changing), read the size at the asset's
-- default spawn scale, destroy it.
Handlers.measure_objects = function(args, reply)
	local f = ResolveFloor(args)
	local pending, out = {}, {}
	for _, id in ipairs(args.ids or {}) do
		local o = f:SpawnObjectLocal(id, { posx = args.x or 0, posy = args.y or 0 })
		if o == nil then
			out[id] = { error = "spawn failed" }
		else
			-- Some assets spawn turned (their CORE rotation); measure them unturned, as documented.
			pcall(function() o.rotation = 0 end)
			pending[#pending + 1] = { id = id, obj = o, scale = SafeGet(function() return o.scale end) }
		end
	end
	local start = dmhub.Time()
	local timeout = args.timeout or 8
	local function settled()
		local now = dmhub.Time()
		if now - start > timeout then return true end
		local all = true
		for _, p in ipairs(pending) do
			local sz = AreaSize(p.obj)
			if sz == nil then
				all = false
			elseif p.last == nil or math.abs(sz.w - p.last.w) > 0.001 or math.abs(sz.h - p.last.h) > 0.001 then
				p.last, p.since = sz, now
				all = false
			elseif now - p.since < 0.4 then
				all = false
			end
		end
		return all
	end
	dmhub.ScheduleWhen(settled, function()
		for _, p in ipairs(pending) do
			local sz = AreaSize(p.obj)
			local stable = p.since ~= nil and dmhub.Time() - p.since >= 0.4
			if sz and stable then sz.defaultScale = p.scale end
			out[p.id] = (sz and stable) and sz or { error = "art did not load or settle in time" }
			pcall(function() p.obj:Destroy() end)
		end
		reply(true, out)
	end)
end

Handlers.frame_view = function(args, reply)
	if args.x1 ~= nil then
		dmhub.FrameMapArea { x1 = args.x1, y1 = args.y1, x2 = args.x2, y2 = args.y2, margin = args.margin }
	elseif args.x ~= nil then
		dmhub.CenterOnLoc { x = args.x, y = args.y }
	else
		dmhub.FrameMapArea {}
	end
	dmhub.Schedule(args.settle or 0.4, function()
		reply(true, { bounds = SafeGet(function() return dmhub.cameraBounds end) })
	end)
end

-- The live view exactly as drawn (UI, grid, tokens). Tabletop mode only.
Handlers.capture_view = function(args, reply)
	local folder = dmhub.RecordScreenFrames(1)
	if folder == nil then
		error("RecordScreenFrames is only available in tabletop mode")
	end
	reply(true, { folder = folder, bounds = SafeGet(function() return dmhub.cameraBounds end) })
end

-- Whole-map render (lit, no tokens/grid/UI) as a JPEG.
Handlers.capture_map = function(args, reply)
	local m = game.currentMap
	local bounds = m and V4ToRect(SafeGet(function() return m.dimensions end)) or nil
	-- Give freshly placed objects a moment to load their images first.
	dmhub.Schedule(args.settle or 0.75, function()
	dmhub.MapExport:CapturePreview {
		maxDimension = args.maxDimension or 2048,
		quality = args.quality,
		complete = function(path)
			reply(true, { path = path, bounds = bounds })
		end,
		error = function(message)
			reply(false, "CapturePreview failed: " .. tostring(message))
		end,
	}
	end)
end

local function UndoDepths()
	local u = SafeGet(function() return dmhub.undoState end)
	return {
		undoDepth = u and #(u.undoStack or {}) or nil,
		redoDepth = u and #(u.redoStack or {}) or nil,
	}
end

-- Edits are recorded on the undo stack a moment after they are made, so wait
-- before undoing (an immediate Undo can hit the previous entry instead).
local function StepUndo(fn, count, reply)
	dmhub.Schedule(0.3, function()
		for _ = 1, count do fn() end
		dmhub.Schedule(0.3, function()
			local r = UndoDepths()
			r.steps = count
			reply(true, r)
		end)
	end)
end

Handlers.undo = function(args, reply)
	StepUndo(dmhub.Undo, args.count or 1, reply)
end

Handlers.redo = function(args, reply)
	StepUndo(dmhub.Redo, args.count or 1, reply)
end

--------------------------------------------------------------------------------
-- Asset library: read, edit, duplicate, create, delete
-- kinds: "object" (assets:GetObjectNode), "wall" (assets.walls),
--        "tilesheet" (assets.tilesheets: floors and terrain)
--------------------------------------------------------------------------------

local WALL_PROPS = { "description", "hidden", "imageid", "width", "height", "scale", "cornerSize",
	"shadowMask", "tint", "hueshift", "saturation", "brightness", "contrast", "invisible", "openable",
	"openSound", "closeSound", "markupColor", "visionOneWay", "visionWidth", "movementOneWay",
	"occludesVision", "occludesLight", "renderParallax", "blocksMovement", "blocksForcedMovement",
	"blocksFlying", "cover", "soundOcclusion", "wallHeight", "shadowDistortion", "taper", "parallax",
	"shadowGlowThickness", "climbable", "solidity", "breakStamina", "rubbleKeyword", "rubbleTerrainId",
	"breakSound", "replacementWallId" }
local TILE_PROPS = { "description", "hidden", "imageid", "width", "height", "oneLargeTile",
	"randomOrientation", "useAlphaThreshold", "distortion", "distortx", "distorty", "distortTime",
	"distortWave", "movement", "movex", "movey", "layer", "effectLayer", "isfloor", "iseffect",
	"isterrain", "scale", "hueshift", "saturation", "brightness", "contrast" }
local OBJECT_PROPS = { "description", "hidden", "imageId", "parentFolder", "keywords", "scale",
	"hue", "brightness", "saturation", "previewType", "artist", "ord" }

local function GetAsset(kind, id)
	local a
	if kind == "object" then
		a = assets:GetObjectNode(id)
	elseif kind == "wall" then
		a = assets.walls[id]
	elseif kind == "tilesheet" then
		a = assets.tilesheets[id]
	else
		error("unknown asset kind " .. tostring(kind) .. " (object, wall, tilesheet)")
	end
	return a
end

local function RequireAsset(kind, id)
	local a = GetAsset(kind, id)
	if a == nil then error("no " .. tostring(kind) .. " asset with id " .. tostring(id)) end
	return a
end

local function ReadProps(a, list)
	local out = {}
	for _, k in ipairs(list) do
		local v = SafeGet(function() return a[k] end)
		if type(v) == "userdata" then
			local s = SafeGet(function() return { r = v.r, g = v.g, b = v.b, a = v.a } end)
			v = (s and s.r ~= nil) and s or tostring(v)
		end
		out[k] = v
	end
	return out
end

local function DescribeAsset(kind, id, a)
	local info = { kind = kind, id = id }
	if kind == "object" then
		info.properties = ReadProps(a, OBJECT_PROPS)
		local comps = {}
		for key, c in pairs(SafeGet(function() return a.components end) or {}) do
			comps[key] = { name = SafeGet(function() return c.name end), properties = SafeGet(function() return a:ComponentToJson(key) end) }
		end
		info.components = comps
	elseif kind == "wall" then
		info.properties = ReadProps(a, WALL_PROPS)
	else
		info.properties = ReadProps(a, TILE_PROPS)
	end
	return info
end

-- Apply properties (and for objects: component edits) then upload.
local function ApplyAssetEdits(kind, a, args)
	local errors = {}
	if kind == "object" and args.properties and args.properties.scale ~= nil then
		-- An object's scale lives in its CORE component; the node field only mirrors it.
		args.components = args.components or {}
		args.components.CORE = args.components.CORE or {}
		if args.components.CORE.scale == nil then args.components.CORE.scale = args.properties.scale end
		args.properties.scale = nil
	end
	for k, v in pairs(args.properties or {}) do
		local ok, err = pcall(function() a[k] = ToEngineValue(v) end)
		if not ok then errors[#errors + 1] = k .. ": " .. tostring(err) end
	end
	if kind == "object" then
		for _, name in ipairs(args.addComponents or {}) do
			local ok, err = pcall(function() a:AddComponent(name) end)
			if not ok then errors[#errors + 1] = "add " .. name .. ": " .. tostring(err) end
		end
		for _, key in ipairs(args.removeComponents or {}) do
			local ok, err = pcall(function() a:RemoveComponent(key) end)
			if not ok then errors[#errors + 1] = "remove " .. key .. ": " .. tostring(err) end
		end
		for key, props in pairs(args.components or {}) do
			local c = a.components[key]
			if c == nil then
				-- allow addressing a component by its display name ("Light")
				for k2, c2 in pairs(a.components) do
					if SafeGet(function() return c2.name end) == key then c = c2 end
				end
			end
			if c == nil then
				errors[#errors + 1] = "no component " .. key
			else
				for pk, pv in pairs(props) do
					local ok, err = pcall(function() c:SetProperty(pk, ToEngineValue(pv)) end)
					if not ok then errors[#errors + 1] = key .. "." .. pk .. ": " .. tostring(err) end
				end
			end
		end
	end
	a:Upload()
	if kind == "object" then
		pcall(function() a:UpdateObjectInstances() end)
	end
	return errors
end

Handlers.asset_get = function(args, reply)
	reply(true, DescribeAsset(args.kind, args.id, RequireAsset(args.kind, args.id)))
end

Handlers.asset_update = function(args, reply)
	local a = RequireAsset(args.kind, args.id)
	local errors = ApplyAssetEdits(args.kind, a, args)
	local info = DescribeAsset(args.kind, args.id, a)
	info.errors = errors
	reply(true, info)
end

-- Reply once the new asset is visible locally, then apply edits.
local function FinishNewAsset(kind, id, args, reply)
	if id == nil then error("the engine did not return an id for the new " .. kind) end
	local tries = 0
	dmhub.ScheduleWhen(function()
		tries = tries + 1
		return GetAsset(kind, id) ~= nil or tries > 600
	end, function()
		local a = GetAsset(kind, id)
		if a == nil then
			reply(false, "new " .. kind .. " " .. id .. " did not appear")
			return
		end
		local errors = ApplyAssetEdits(kind, a, args)
		local info = DescribeAsset(kind, id, a)
		info.errors = errors
		reply(true, info)
	end)
end

Handlers.asset_duplicate = function(args, reply)
	local kind = args.kind
	local src = RequireAsset(kind, args.id)
	local newId
	if kind == "object" then
		-- ObjectNodeLua:Duplicate() returns no id, so copy it ourselves.
		local comps = {}
		for key, _ in pairs(src.components or {}) do
			comps[key] = src:ComponentToJson(key)
		end
		newId = assets:UploadNewObject {
			description = (args.properties and args.properties.description) or (tostring(src.description) .. " (copy)"),
			imageId = src.imageId,
			parentFolder = args.folder or src.parentFolder,
			components = comps,
		}
	elseif kind == "wall" then
		newId = assets:DuplicateWall(args.id)
	else
		newId = assets:DuplicateTilesheet(args.id)
	end
	if args.properties == nil then args.properties = {} end
	if args.properties.description == nil then
		args.properties.description = tostring(src.description) .. " (copy)"
	end
	FinishNewAsset(kind, newId, args, reply)
end

-- Create from a local image file (a path Codex can read, e.g. Z:\...).
Handlers.asset_create = function(args, reply)
	local kind = args.kind
	local path = args.path
	if path == nil then error("path is required") end
	if args.properties == nil then args.properties = {} end
	local failed = false
	local function onError(msg)
		if failed then return end
		failed = true
		reply(false, "create " .. kind .. " failed: " .. tostring(msg))
	end

	if kind == "tilesheet" then
		local newId
		newId = assets:CreateTilesheetFromFile {
			floor = args.floor ~= false,
			path = path,
			error = onError,
			upload = function(id)
				if not failed then FinishNewAsset(kind, newId or id, args, reply) end
			end,
		}
		if newId == nil and not failed then onError("engine returned nil (check dimensions: floors multiples of 128px, terrain square multiples of 128px)") end
	elseif kind == "wall" then
		local newId
		newId = assets:CreateWallAssetFromFile {
			path = path,
			error = onError,
			upload = function(id)
				if not failed then FinishNewAsset(kind, newId or id, args, reply) end
			end,
		}
		if newId == nil and not failed then onError("engine returned nil (wall textures must be multiples of 128px wide and 64px high)") end
	elseif kind == "object" then
		dmhub.Coroutine(function()
			local importer = dmhub.CreateObjectImporter { paths = { path }, threshold = 0, breakup = false }
			local waited = 0
			while importer.percentComplete < 1 do
				coroutine.yield(0.1)
				waited = waited + 0.1
				if waited > 60 then onError("import timed out") return end
			end
			local _ = importer.sizeInfo -- forces texture calculation, as the engine's importer does
			importer:Upload {
				folder = args.folder,
				progress = function() end,
				complete = function(guids)
					if guids == nil or #guids == 0 then onError("importer returned no objects") return end
					FinishNewAsset(kind, guids[1], args, reply)
				end,
				error = function(msg) onError(msg or "importer error") end,
			}
		end)
	else
		error("unknown asset kind " .. tostring(kind))
	end
end

Handlers.asset_delete = function(args, reply)
	local a = RequireAsset(args.kind, args.id)
	a:Delete()
	reply(true, { kind = args.kind, id = args.id, deleted = true })
end

Handlers.list_object_folders = function(args, reply)
	local out = {}
	for id, o in pairs(assets.allObjects) do
		if SafeGet(function() return o.isfolder end) and Matches(o.description, args.query) then
			out[#out + 1] = { id = id, name = o.description, parentFolder = SafeGet(function() return o.parentFolder end) }
		end
	end
	table.sort(out, function(a, b) return tostring(a.name) < tostring(b.name) end)
	reply(true, out)
end

Handlers.create_object_folder = function(args, reply)
	local id = assets:UploadNewObjectFolder { description = args.name or "New Folder", parentFolder = args.parentFolder }
	reply(true, { id = id })
end

--------------------------------------------------------------------------------
-- Lighting. gametime = days (integer part) + time of day (fraction, 0.5 = noon).
-- ambientlight / undergroundillumination are game-wide; indoor/outdoor
-- lighting colours are stored per map.
--------------------------------------------------------------------------------

local function ColorToTable(c)
	if c == nil then return nil end
	return SafeGet(function() return { r = c.r, g = c.g, b = c.b } end)
end

local function LightingState()
	local gt = tonumber(SafeGet(function() return dmhub.GetSettingValue("gametime") end)) or 0
	return {
		gametime = gt,
		timeOfDayHours = (gt - math.floor(gt)) * 24,
		ambientLight = SafeGet(function() return dmhub.GetSettingValue("ambientlight") end),
		undergroundIllumination = SafeGet(function() return dmhub.GetSettingValue("undergroundillumination") end),
		indoorColor = ColorToTable(SafeGet(function() return dmhub.GetSettingValue("indoorlighting") end)),
		outdoorColor = ColorToTable(SafeGet(function() return dmhub.GetSettingValue("outdoorlighting") end)),
	}
end

Handlers.lighting = function(args, reply)
	if args.timeOfDayHours ~= nil then
		local gt = tonumber(SafeGet(function() return dmhub.GetSettingValue("gametime") end)) or 0
		dmhub.SetSettingValue("gametime", math.floor(gt) + (args.timeOfDayHours % 24) / 24)
		dmhub.SetSettingValue("gametimebasis", dmhub.serverTime)
	end
	if args.ambientLight ~= nil then dmhub.SetSettingValue("ambientlight", args.ambientLight) end
	if args.undergroundIllumination ~= nil then
		dmhub.SetSettingValue("undergroundillumination", args.undergroundIllumination)
	end
	if args.indoorColor ~= nil then dmhub.SetSettingValue("indoorlighting", ToEngineValue(args.indoorColor)) end
	if args.outdoorColor ~= nil then dmhub.SetSettingValue("outdoorlighting", ToEngineValue(args.outdoorColor)) end
	dmhub.Schedule(0.3, function() reply(true, LightingState()) end)
end

--------------------------------------------------------------------------------
-- Markup zones (Draw Steel terrain rules: difficult terrain, water, ...)
-- Records follow the engine's Map Markup panel (MapMarkupZoneStorage).
--------------------------------------------------------------------------------

local function ZoneTypes()
	return dmhub.GetTable("environmentalKeywords") or {}
end

local function KwField(k, f)
	local ok, v = pcall(function() return k[f] end)
	if ok then return v end
	return nil
end

local function ResolveZoneType(idOrName)
	local t = ZoneTypes()
	if t[idOrName] ~= nil then return idOrName, t[idOrName] end
	local lower = string.lower(tostring(idOrName))
	for id, k in pairs(t) do
		if string.lower(tostring(KwField(k, "name"))) == lower then return id, k end
	end
	error("unknown zone type " .. tostring(idOrName) .. " (see list_zone_types)")
end

Handlers.list_zone_types = function(args, reply)
	local out = {}
	for id, k in pairs(ZoneTypes()) do
		out[#out + 1] = {
			id = id,
			name = KwField(k, "name"),
			description = KwField(k, "description"),
			difficultTerrain = KwField(k, "difficultTerrain") == true,
			water = KwField(k, "water") == true,
			concealment = KwField(k, "concealment") == true,
		}
	end
	table.sort(out, function(a, b) return tostring(a.name) < tostring(b.name) end)
	reply(true, out)
end

Handlers.list_zones = function(args, reply)
	local f = ResolveFloor(args)
	local out = {}
	for id, rec in pairs(SafeGet(function() return f.markupZones end) or {}) do
		if type(rec) == "table" and rec.category == "stairs" then
			out[#out + 1] = { id = id, category = "stairs", width = rec.width, points = rec.points,
				cutHole = rec.cutHole ~= false, upFloor = rec.upFloor }
		else
			out[#out + 1] = {
				id = id, name = rec.name, keyword = rec.keyword, keywordName = rec.keywordName,
				tiles = rec.locs and #rec.locs or 0, playerVisible = rec.playerVisible, height = rec.height,
				locs = args.withTiles and rec.locs or nil,
			}
		end
	end
	reply(true, { floorid = f.floorid, zones = out })
end

Handlers.set_zone = function(args, reply)
	local f = ResolveFloor(args)
	if SafeGet(function() return f.supportsMarkupZones end) ~= true then
		error("this engine build has no markup zone storage")
	end
	local kwid, kw = ResolveZoneType(args.zoneType)
	local locs = {}
	for _, l in ipairs(args.locs or {}) do locs[#locs + 1] = { x = l[1], y = l[2] } end
	local kwName = KwField(kw, "name") or "Zone"
	local record = {
		name = args.name or kwName,
		keyword = kwid,
		keywordName = kwName,
		locs = locs,
		altitude = args.altitude or 0,
		playerVisible = args.playerVisible ~= false,
		pattern = { color = args.color or "#4aa3ff", angle = args.angle or 45 },
		ord = args.ord or 0,
		height = args.height,
	}
	local zoneid = args.zoneid or dmhub.GenerateGuid()
	f:SetMarkupZone(zoneid, record)
	reply(true, { floorid = f.floorid, zoneid = zoneid, zoneType = kwName, tiles = #locs })
end

-- Markup stairs (the engine's MarkupStairs): a markupZones record on the floor the stairs start on,
-- {category="stairs", width, points = centerline bottom->top in world coords, cutHole, ord, upFloor}.
-- The engine derives the ramp, the top edge that moves tokens up a floor and the hole above.
local function FloorRecord(f)
	local parent = SafeGet(function() return f.parentFloor end)
	if parent ~= nil and parent ~= "" then return game.GetFloor(parent) end
	return f
end

local function FloorRecordAbove(f)
	local floors = game.currentMap.floors
	local index
	for i, g in ipairs(floors) do
		if g.floorid == f.floorid then index = i end
	end
	for i = (index or #floors) + 1, #floors do
		local g = floors[i]
		if g.parentFloor == nil or g.parentFloor == "" then return g end
	end
	return nil
end

Handlers.add_stairs = function(args, reply)
	local f = FloorRecord(ResolveFloor(args))
	local above = FloorRecordAbove(f)
	if args.upFloor == nil and above == nil then
		error("there is no floor above " .. tostring(f.description) .. ": stairs would lead nowhere (create_floor first)")
	end
	local ord = 0
	for _, rec in pairs(SafeGet(function() return f.markupZones end) or {}) do
		if type(rec) == "table" and rec.category == "stairs" then ord = math.max(ord, tonumber(rec.ord) or 0) end
	end
	local pts = {}
	for i, v in ipairs(args.points) do pts[i] = v end
	local id = args.id or dmhub.GenerateGuid()
	f:SetMarkupZone(id, {
		category = "stairs", width = args.width or 2, points = pts, cutHole = args.cutHole ~= false,
		ord = ord + 1, upFloor = args.upFloor,
	})
	reply(true, { floorid = f.floorid, stairsid = id,
		leadsTo = args.upFloor or (above and above.floorid), leadsToName = above and above.description })
end

-- ------------------------------------------------------------------ NPC tokens
local function MonsterName(m)
	return SafeGet(function() return m.description end) or SafeGet(function() return m.name end)
end

local function ResolveMonster(key)
	if assets.monsters[key] ~= nil then return key end
	local want = string.lower(tostring(key))
	local exact, partial = {}, {}
	for id, m in pairs(assets.monsters) do
		local nm = string.lower(tostring(MonsterName(m) or ""))
		if nm == want then exact[#exact + 1] = id
		elseif string.find(nm, want, 1, true) then partial[#partial + 1] = id end
	end
	if #exact >= 1 then return exact[1] end
	if #partial == 1 then return partial[1] end
	if #partial == 0 then error("no bestiary entry named " .. tostring(key)) end
	local names = {}
	for i = 1, math.min(#partial, 8) do names[#names + 1] = tostring(MonsterName(assets.monsters[partial[i]])) end
	error("bestiary name " .. tostring(key) .. " is ambiguous: " .. table.concat(names, ", "))
end

local function Parties()
	local ok, t = pcall(function() return dmhub.GetTable("parties") end)
	return (ok and t) or {}
end

local function ResolveParty(key)
	if key == nil then return nil end
	local parties = Parties()
	if parties[key] ~= nil then return key end
	local want = string.lower(tostring(key))
	for id, p in pairs(parties) do
		if string.lower(tostring(SafeGet(function() return p.name end))) == want then return id end
	end
	error("no party named " .. tostring(key))
end

Handlers.list_bestiary = function(args, reply)
	local out, total = {}, 0
	for id, m in pairs(assets.monsters) do
		local nm = MonsterName(m)
		if nm and Matches(nm, args.query) then
			total = total + 1
			if #out < (args.limit or 40) then out[#out + 1] = { id = id, name = nm } end
		end
	end
	table.sort(out, function(a, b) return tostring(a.name) < tostring(b.name) end)
	reply(true, { total = total, items = out })
end

Handlers.list_parties = function(args, reply)
	local out = {}
	for id, p in pairs(Parties()) do
		out[#out + 1] = { id = id, name = SafeGet(function() return p.name end),
			members = #(SafeGet(function() return dmhub.GetCharacterIdsInParty(id) end) or {}) }
	end
	table.sort(out, function(a, b) return tostring(a.name) < tostring(b.name) end)
	reply(true, out)
end

local function TokenInfo(tok)
	local loc = SafeGet(function() return tok.loc end)
	local partyId = SafeGet(function() return tok.partyId end)
	local party = partyId and Parties()[partyId]
	return {
		id = SafeGet(function() return tok.charid end) or SafeGet(function() return tok.id end),
		name = SafeGet(function() return tok.name end),
		x = loc and loc.x, y = loc and loc.y, floor = loc and SafeGet(function() return loc.floor end),
		partyId = partyId, party = party and SafeGet(function() return party.name end),
		ownerId = SafeGet(function() return tok.ownerId end),
	}
end

-- args.spawns: {{monster, x, y (world), party?, name?}}, args.floor (index), args.mapid
Handlers.spawn_tokens = function(args, reply)
	local mapid = args.mapid or game.currentMapId
	local floor = args.floor or game.currentFloorIndex
	local made = {}
	for i, sp in ipairs(args.spawns or {}) do
		local monster = ResolveMonster(sp.monster)
		local party = ResolveParty(sp.party)
		local ids = game.SpawnBestiaryOnMap({ monster }, mapid, sp.x, sp.y, floor) or {}
		for _, cid in ipairs(ids) do made[#made + 1] = { id = cid, party = party, name = sp.name, index = i } end
	end
	local tries = 0
	dmhub.ScheduleWhen(function()
		tries = tries + 1
		for _, m in ipairs(made) do
			if dmhub.GetCharacterById(m.id) == nil then return tries > 300 end
		end
		return true
	end, function()
		for _, m in ipairs(made) do
			local tok = dmhub.GetCharacterById(m.id)
			if tok ~= nil then
				if m.party then tok.partyId = m.party end
				if m.name then
					pcall(function() tok:ModifyProperties { description = "Rename", execute = function() tok.name = m.name end } end)
					if tok.name ~= m.name then pcall(function() tok.name = m.name end) end
				end
			end
		end
		dmhub.Schedule(0.5, function()
			local out = {}
			for _, m in ipairs(made) do
				local tok = dmhub.GetCharacterById(m.id)
				out[#out + 1] = tok and TokenInfo(tok) or { id = m.id, error = "token did not appear" }
			end
			reply(true, { mapid = mapid, floor = floor, tokens = out })
		end)
	end)
end

Handlers.list_tokens = function(args, reply)
	local mapid = args.mapid or game.currentMapId
	local out = {}
	for _, t in ipairs(dmhub.GetMapTokens(mapid) or {}) do
		local tok = dmhub.GetCharacterById(t.charid)
		local info = tok and TokenInfo(tok) or { id = t.charid }
		info.x, info.y, info.floor = t.x, t.y, t.floor
		info.playerControlled = t.playerControlled
		if Matches(tostring(info.name or "") .. " " .. tostring(info.party or ""), args.query) then out[#out + 1] = info end
	end
	reply(true, { mapid = mapid, tokens = out })
end

Handlers.delete_tokens = function(args, reply)
	game.DeleteCharacters(args.ids or {})
	reply(true, { deleted = args.ids })
end

Handlers.remove_zone = function(args, reply)
	local f = ResolveFloor(args)
	f:RemoveMarkupZone(args.zoneid)
	reply(true, { removed = args.zoneid })
end

Handlers.tile_rules = function(args, reply)
	local out = {}
	for _, p in ipairs(args.points or {}) do
		local loc = core.Loc { x = p[1], y = p[2] }
		out[#out + 1] = {
			x = p[1], y = p[2],
			difficult = SafeGet(function() return dmhub.IsLocDifficultTerrain(loc) end),
			rules = SafeGet(function() return dmhub.GetTileRulesAtLoc(loc) end),
		}
	end
	reply(true, out)
end

-- Escape hatch: run a Lua chunk and return its result.
Handlers.eval = function(args, reply)
	local compile = SafeGet(function() return load end)
	if compile == nil then
		error("load not available in this sandbox")
	end
	local chunk, err = compile(args.code or "", "mapwright-eval")
	if chunk == nil then
		error("compile error: " .. tostring(err))
	end
	local ok, result = pcall(chunk)
	if not ok then
		error("runtime error: " .. tostring(result))
	end
	reply(true, { value = result })
end

--------------------------------------------------------------------------------
-- Poll loop
--------------------------------------------------------------------------------
local PollOnce -- forward declaration

local function SendResult(id, ok, payload)
	local data = { id = id, ok = ok }
	if ok then
		data.result = payload
	else
		data.error = tostring(payload)
	end
	net.Post {
		url = BRIDGE_URL .. "/result",
		data = data,
		quiet = true,
		error = function(message, status)
			Log("failed to post result: " .. tostring(message) .. " (" .. tostring(status) .. ")")
		end,
	}
end

local function Dispatch(cmd)
	local handler = Handlers[cmd.cmd]
	if handler == nil then
		SendResult(cmd.id, false, "unknown command: " .. tostring(cmd.cmd))
		return
	end
	local replied = false
	local function reply(ok, payload)
		if replied then return end
		replied = true
		SendResult(cmd.id, ok, payload)
	end
	local ok, err = pcall(handler, cmd.args or {}, reply)
	if not ok then
		reply(false, tostring(err))
	end
end

local failures = 0

PollOnce = function()
	if myGeneration ~= MapwrightBridgeGeneration then
		Log("generation " .. myGeneration .. " superseded; stopping poll loop")
		return
	end
	net.Get {
		url = BRIDGE_URL .. "/next?gen=" .. myLoadId,
		quiet = true,
		success = function(response)
			if failures > 0 then
				Log("bridge reconnected")
			end
			failures = 0
			if response ~= nil and response.stop then
				Log("server says generation " .. myGeneration .. " is stale; stopping poll loop")
				return
			end
			if response ~= nil and response.id ~= nil then
				Dispatch(response)
			end
			dmhub.Schedule(0.01, PollOnce)
		end,
		error = function(message, status)
			failures = failures + 1
			if failures == 1 or failures % 30 == 0 then
				Log("bridge unreachable (" .. tostring(message) .. ", status " .. tostring(status) .. "); retrying")
			end
			-- Back off to at most one attempt every 5s while the server is down.
			dmhub.Schedule(math.min(5, failures), PollOnce)
		end,
	}
end

Log("loaded " .. VERSION .. " (generation " .. myGeneration .. "), polling " .. BRIDGE_URL)
dmhub.Schedule(1, PollOnce)
