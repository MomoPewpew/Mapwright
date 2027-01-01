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
local VERSION = "0.1.2"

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
			floors[#floors + 1] = FloorInfo(f)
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
				for k, _ in pairs(SafeGet(function() return o.components end) or {}) do
					if type(k) == "string" and k ~= "CORE" and string.sub(k, 1, 15) == "ObjectComponent" then
						comps[#comps + 1] = string.sub(k, 16)
					end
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
	reply(true, { floorid = f.floorid, result = result })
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

Handlers.place_objects = function(args, reply)
	local f = ResolveFloor(args)
	local placed = {}
	for i, spec in ipairs(args.objects or {}) do
		local inst = f:SpawnObjectLocal(spec.assetid, { posx = spec.x, posy = spec.y })
		if inst == nil then
			placed[#placed + 1] = { index = i, error = "spawn failed for asset " .. tostring(spec.assetid) }
		else
			if spec.scale ~= nil then inst.scale = spec.scale end
			if spec.rotation ~= nil then inst.rotation = spec.rotation end
			if spec.zorder ~= nil then inst.zorder = spec.zorder end
			inst:Upload()
			placed[#placed + 1] = ObjectInfo(inst)
		end
	end
	reply(true, { floorid = f.floorid, placed = placed })
end

Handlers.list_map_objects = function(args, reply)
	local f = ResolveFloor(args)
	local r = args.rect
	local out, total = {}, 0
	local limit = args.limit or 200
	for _, o in pairs(f.objects or {}) do
		local x, y = SafeGet(function() return o.x end), SafeGet(function() return o.y end)
		local inRect = r == nil or (x ~= nil and x >= r.x1 and x <= r.x2 and y >= r.y1 and y <= r.y2)
		if inRect and Matches(SafeGet(function() return o.description end), args.query) then
			total = total + 1
			if #out < limit then out[#out + 1] = ObjectInfo(o) end
		end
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
			out[#out + 1] = ObjectInfo(o)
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
