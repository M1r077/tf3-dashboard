-- Dashboard button and window: a button in the game bar at the bottom, next to Layer Control (rev 33), and a window
-- in the look of Layer Control with the state of the export, switches to pause the costly parts of the export for
-- this game (not saved: the next load starts from the mod settings), "Refresh now", and the settings chosen at load.
--
-- Nothing here runs per frame. The button is rendered once and re-rendered when the export script fires
-- "TF3DashboardStatus" (only when the state changes). The window reads the script state once when it opens
-- (api.gui.fireGuiScriptEvent -> guiHandleEvent) and again on each status change.

local react = ug_require "::/gui/main/react.lua"
local builtin = ug_require "::/gui/main/builtin.lua"
local gameGlobals = ug_require "::/gui/main/game_react_globals.tl"
local styleutil = ug_require "::/gui/main/styleutil.tl"

local UI_ID = "TF3_DASHBOARD_EXPORT"
local STATUS_EVENT = "TF3DashboardStatus"
local ICON = "tf3_dashboard_export::/dashboard_export/icons/dashboard.tga"  -- two screens (rev 26); the game picks @2x on high-DPI screens
-- the settings in the order of mod.json; labels and value labels reuse the mod.json strings
local SETTINGS = {
	{ key = "interval_fast", name = "param_interval_fast_name", tooltip = "param_interval_fast_tooltip", labels = { "1 s", "2 s", "5 s", "10 s" } },
	{ key = "interval_slow", name = "param_interval_slow_name", tooltip = "param_interval_slow_tooltip", labels = { "10 s", "30 s", "60 s", "120 s" } },
	{ key = "export_vehicles", name = "param_export_vehicles_name", tooltip = "param_export_vehicles_tooltip", labels = { "param_on", "param_off" } },
	{ key = "accept_commands", name = "param_accept_commands_name", tooltip = "param_accept_commands_tooltip", labels = { "param_off", "param_on" } },
	{ key = "debug_log", name = "param_debug_log_name", tooltip = "param_debug_log_tooltip", labels = { "param_off", "param_on" } },
	{ key = "feat_geo", name = "param_feat_geo_name", tooltip = "param_feat_geo_tooltip", labels = { "param_on", "param_off" } },
	{ key = "feat_heightmap", name = "param_feat_heightmap_name", tooltip = "param_feat_heightmap_tooltip", labels = { "param_on", "param_off" } },
	{ key = "feat_line_paths", name = "param_feat_line_paths_name", tooltip = "param_feat_line_paths_tooltip", labels = { "param_on", "param_off" } },
	{ key = "feat_catalogue", name = "param_feat_catalogue_name", tooltip = "param_feat_catalogue_tooltip", labels = { "param_on", "param_off" } },
	{ key = "feat_journal", name = "param_feat_journal_name", tooltip = "param_feat_journal_tooltip", labels = { "param_on", "param_off" } },
	{ key = "feat_overlength", name = "param_feat_overlength_name", tooltip = "param_feat_overlength_tooltip", labels = { "param_on", "param_off" } },
}
local COLORS = {
	ok = { 0.30, 0.75, 0.40, 1 },
	error = { 0.85, 0.30, 0.25, 1 },
	starting = { 0.55, 0.55, 0.55, 1 },
	paused = { 0.96, 0.73, 0.18, 1 },
}
local WIDTH = 420
local WRAP = 52  -- characters per line for the small texts (TextViews do not wrap by themselves; 420 px, body font)

local function tr(key) return _(key) end

local function style(def)
	local result = styleutil.makeStyle(def)
	if def.padding then
		local p = def.padding
		result.padding = api.type.Vec4f.new(p[1], p[2], p[3], p[4])
	end
	return result
end

local function text(value, class, extra, clipTip)
	local meta = { class = class or "font-scale-body" }
	if extra then for k, v in pairs(extra) do meta[k] = v end end
	-- tooltipWhenClipped is a TextView parameter, not a meta entry (a meta entry breaks the window's state update)
	return builtin.TextView { text = value, meta = meta, tooltipWhenClipped = clipTip }
end
-- TextViews do not wrap: long texts are broken into lines here (the game does the same in its context help).
-- One sentence per line; a sentence longer than `width` characters is broken at word boundaries.
local function wrap(value, width)
	local lines = {}
	for sentence in (tostring(value) .. " "):gmatch("(.-[%.!?])%s+") do
		local cur = ""
		for word in sentence:gmatch("%S+") do
			if cur == "" then cur = word
			elseif #cur + 1 + #word > width then lines[#lines + 1] = cur; cur = word
			else cur = cur .. " " .. word end
		end
		if cur ~= "" then lines[#lines + 1] = cur end
	end
	if #lines == 0 then return tostring(value) end
	return table.concat(lines, "\n")
end

-- a path is broken at its separators
local function wrapPath(value, width)
	local lines, cur = {}, ""
	for part in tostring(value):gmatch("[^/\\]+[/\\]?") do
		if cur ~= "" and #cur + #part > width then lines[#lines + 1] = cur; cur = "" end
		cur = cur .. part
	end
	if cur ~= "" then lines[#lines + 1] = cur end
	return table.concat(lines, "\n")
end
local function row(children) return builtin.BoxLayout { orientation = builtin.type.Orientation.Horizontal, children = children } end
local function column(children) return builtin.BoxLayout { orientation = builtin.type.Orientation.Vertical, children = children } end

local readFailures = 0
local function readState()
	local ok, res = pcall(api.gui.fireGuiScriptEvent, UI_ID, "read", {})
	if ok and type(res) == "table" then return res end
	readFailures = readFailures + 1
	if readFailures <= 3 then print("[dashboard_export] status read failed: " .. tostring(ok and type(res) or res)) end
	return nil
end

local function ago(now, t)
	if type(t) ~= "number" or type(now) ~= "number" then return nil end
	local d = now - t
	if d < 0 then d = 0 end
	if d < 60 then return string.format(tr("status_ago_s"), d) end
	if d < 3600 then return string.format(tr("status_ago_m"), math.floor(d / 60)) end
	return string.format(tr("status_ago_h"), math.floor(d / 3600))
end

local function stateLine(st)
	if st == nil then return tr("status_unknown"), "dw-dot-starting" end
	if st.state == "ok" then
		local a = ago(st.now, st.last_ok)
		return tr("status_ok") .. (a and (" (" .. a .. ")") or ""), "dw-dot-ok"
	elseif st.state == "error" then
		return tr("status_error"), "dw-dot-error"
	end
	return tr("status_starting"), "dw-dot-starting"
end

-- rev 33: what can be paused, in the order of the window. Each switch names the parts of the cost gauge it saves.
local PAUSES = {
	{ key = "feat_vehicles", parts = { "fast_build", "fast_write" } },
	{ key = "feat_slow", parts = { "slow_collect", "slow_write" } },
	{ key = "feat_geo", parts = { "geo", "geo_check" } },
	{ key = "feat_heightmap", parts = { "heightmap" } },
	{ key = "feat_line_paths", parts = { "line_paths" } },
	{ key = "feat_journal", parts = { "journal" } },
	{ key = "feat_catalogue", parts = { "catalogue" } },
	{ key = "feat_overlength", parts = {} },
}

-- ms per frame of the given parts over the last measured minute; nil without a measure yet
local function partsCost(cost, parts)
	if type(cost) ~= "table" or type(cost.parts) ~= "table" or not cost.frames or cost.frames <= 0 or #parts == 0 then return nil end
	local ms = 0
	for _, p in ipairs(cost.parts) do
		for _, n in ipairs(parts) do if p.name == n then ms = ms + (p.ms or 0) end end
	end
	return ms / cost.frames
end
local function fmtMs(ms)
	if ms == nil then return "" end
	return string.format(ms < 0.1 and "%.2f ms" or "%.1f ms", ms)
end

local function send(name, param)
	local ok, res = pcall(api.gui.fireGuiScriptEvent, UI_ID, name, param or {})
	if ok and type(res) == "table" then return res end
	print("[dashboard_export] " .. name .. " failed: " .. tostring(ok and type(res) or res))
	return nil
end

local StatusWindow
local windowOpen, openState = false, nil  -- the button is a ToggleButton: pressed while the window is open
local function closeWindow()
	if not windowOpen then return end  -- removing the window calls onClose again
	windowOpen = false
	local windows = gameGlobals.getDefaultWindowApi()
	if windows then windows.removeAllWindows(StatusWindow) end
	if openState then pcall(function() openState:set(false) end) end
end

-- the classes below are styled by status_ui.css.lua, in the look of Layer Control (night blue, gold)
local function block(class, layout) return builtin.Component { meta = { class = class }, layout = layout } end
local function hrow(c) return builtin.BoxLayout { orientation = builtin.type.Orientation.Horizontal, children = c, meta = { class = "dw-row" } } end
local function fill() return builtin.BoxLayout { orientation = builtin.type.Orientation.Horizontal, children = {}, meta = { class = "dw-fill" } } end
local function label(s) return text(s, "dw-label") end
local function sub(s) return text(wrap(s, WRAP), "dw-sub") end

local Panel = react.RegisterRecipe("TF3DashboardPanel", function()
	local data = react.useState(nil)
	-- a failed read (nil) keeps what is shown. Note: react.onStepTimer is not an option for the refresh, inside a
	-- deferred step api.gui.fireGuiScriptEvent answers "API is currently restricted" (build 40420); the export script
	-- fires STATUS_EVENT every 2 s instead, and onEvent is an allowed context.
	local function refresh()
		local d = readState()
		if d ~= nil then data:set(d) end
	end
	react.onMount(refresh)
	react.onEvent(STATUS_EVENT, refresh)

	local d = data:old()
	local st = d and d.status or nil
	local line, dot = stateLine(st)

	-- card 1: state of the export
	local s1 = { label(tr("dw_section_state")) }
	s1[#s1 + 1] = hrow({ block("dw-dot, " .. dot, hrow({})), text(line, "dw-text") })
	if st and st.state == "error" then
		if st.last_error then s1[#s1 + 1] = sub(st.last_error) end
		s1[#s1 + 1] = sub(tr("status_error_help"))
	end
	if st then
		local a = ago(st.now, st.companion_seen)
		s1[#s1 + 1] = text(a and (tr("status_companion_seen") .. " " .. a) or tr("status_companion_never"), "dw-sub")
	end
	if st and st.folder then
		s1[#s1 + 1] = text(tr("status_folder"), "dw-sub")
		s1[#s1 + 1] = text(wrapPath(st.folder, WRAP), "dw-sub")
	end

	-- card 2: what the mod collects; a chip per costly part, gold = running
	local f = d and d.features or nil
	local s2 = { label(tr("dw_section_pause")), sub(tr("dw_pause_help")) }
	if f and f.on then
		for _, p in ipairs(PAUSES) do
			local key = p.key
			if f.on[key] ~= nil then
				local on = f.on[key] ~= false
				local ms = partsCost(d.cost, p.parts)
				s2[#s2 + 1] = hrow({
					builtin.Button {
						meta = { class = on and "dw-chip, dw-on" or "dw-chip", tooltip = tr("dw_tip_" .. key) },
						content = text(tr(on and "dw_running" or "dw_paused")),
						onClick = function()
							local res = send("set_feature", { feature = key, on = not on })
							if res ~= nil then data:set(res) end
						end,
					},
					text(tr("dw_name_" .. key), "dw-text"),
					fill(),
					text(on and fmtMs(ms) or "", "dw-sub"),
				})
			end
		end
	else
		s2[#s2 + 1] = sub(tr("status_unknown"))
	end
	-- rev 35: export intervals for this game, the choices of the mod settings
	if f and f.iv then
		for _, s in ipairs(SETTINGS) do
			local cur = f.iv[s.key]
			if cur ~= nil then
				local row = { text(tr(s.name), "dw-text", { tooltip = tr(s.tooltip) }), fill() }
				for _, lab in ipairs(s.labels) do
					local v = tonumber(lab:match("^(%d+)"))
					row[#row + 1] = builtin.Button {
						meta = { class = v == cur and "dw-iv, dw-on" or "dw-iv" },
						content = text(lab),
						onClick = function()
							local res = send("set_feature", { feature = s.key, on = v })
							if res ~= nil then data:set(res) end
						end,
					}
				end
				s2[#s2 + 1] = hrow(row)
			end
			if s.key == "interval_slow" then break end
		end
	end
	s2[#s2 + 1] = hrow({
		builtin.Button {
			meta = { class = "dw-btn", tooltip = tr("dw_refresh_tip") },
			content = text(tr(d and d.refreshing and "dw_refreshing" or "dw_refresh")),
			onClick = function()
				local res = send("refresh", {})
				if res ~= nil then data:set(res) end
			end,
		},
		fill(),
	})
	s2[#s2 + 1] = sub(tr("dw_pause_note"))

	-- card 3: settings chosen at load (read-only, as before)
	local s3 = { label(tr("status_settings")), sub(tr("status_settings_help")) }
	for _, s in ipairs(SETTINGS) do
		local current = d and d.current and d.current[s.key] or nil
		local lab = current and s.labels[current] or nil
		local shown = lab and (lab:match("^param_") and tr(lab) or lab) or "-"
		-- rev 35: what this game uses now, when switched in the window or the dashboard: "load -> now"
		local f = d and d.features or nil
		local now
		if f and f.iv and f.iv[s.key] ~= nil then now = tostring(f.iv[s.key]) .. " s"
		elseif f and f.on then
			local fk = s.key == "export_vehicles" and "feat_vehicles" or s.key
			if f.on[fk] ~= nil then now = tr(f.on[fk] ~= false and "param_on" or "param_off") end
		end
		if now and now ~= shown then shown = shown .. " -> " .. now end
		s3[#s3 + 1] = hrow({ text(tr(s.name), "dw-text", { tooltip = tr(s.tooltip) }), fill(), text(shown, "dw-sub") })
	end

	-- a recipe must return a layout ("Recipe child must be a layout" for a bare Component)
	return hrow({ block("dw-root", column({ block("dw-card", column(s1)), block("dw-card", column(s2)), block("dw-card", column(s3)) })) })
end)

StatusWindow = react.RegisterWrapperRecipe("TF3DashboardStatusWindow", builtin.Window, function()
	return builtin.Window {
		id = "tf3-dashboard-status-window",
		title = tr("status_title"),
		closable = true, movable = true, pinnable = false,
		-- docked top right on opening, like Layer Control and the game's entity windows
		onClose = closeWindow, initialX = 1, initialY = 0,
		content = Panel({}),
	}
end)

-- the button in the game bar at the bottom, next to Layer Control (GameBarInfoDisplayExtension, rev 33; up to rev 32
-- it sat in the mod button area at the top)
local function plugin(extModule, extField, name, fn)
	local ok, m = pcall(ug_require, extModule)
	local ep = ok and type(m) == "table" and m[extField] or nil
	if ep then
		local okR, r = pcall(react.RegisterPluginRecipe, ep, name, fn)
		if okR then return r end
		print("[dashboard_export] " .. name .. ": RegisterPluginRecipe failed: " .. tostring(r))
	end
	return react.RegisterRecipe(name, fn)
end

local MainButton = plugin("::/gui/game_bar/game_bar_widgets.tl", "GameBarInfoDisplayExtension", "TF3DashboardStatusButton", function()
	local state = react.useState("starting")
	local paused = react.useState(0)  -- 0 none, 1 some parts, 2 all (STATUS.paused in the export script)
	local phase = react.useState(false)
	local open = react.useState(windowOpen)
	openState = open
	react.onMount(function()
		local d = readState()
		if d and d.status then state:set(d.status.state) end
	end)
	react.onEvent(STATUS_EVENT, function(_, param)
		if type(param) == "table" then
			if param.state then state:set(param.state) end
			paused:set(type(param.paused) == "number" and param.paused or 0)
		end
	end)
	-- blink while paused: the open highlight on and off, every 1.2 s for some parts, every 0.4 s when all are paused.
	-- The timer only sets local state (no fireGuiScriptEvent in a deferred step, see the window above).
	local ticks = react.useState(0)
	react.onStepTimer(function()
		local p = paused:old()
		if p == 0 then
			if phase:old() then phase:set(false) end
			return
		end
		local n = ticks:old() + 1
		ticks:set(n)
		if n % (p == 2 and 2 or 6) == 0 then phase:set(not phase:old()) end
	end, 0.2)
	-- same look as Layer Control's button; red highlight when the export fails, the open highlight blinking while paused
	local class = "tf3-dashboard-status-button"
	if state:old() == "error" then class = class .. ", dw-err"
	elseif paused:old() > 0 and phase:old() and not open:old() then class = class .. ", dw-blink" end
	local meta = { class = class, tooltip = tr("status_button_tip") }
	return row({ builtin.ToggleButton {
		meta = meta,
		value = open:old() and 1 or 0,
		onValueChange = function(value)
			local windows = gameGlobals.getDefaultWindowApi()
			if value == 1 and not windowOpen and windows then
				windows.addSingletonWindow(StatusWindow, {}); windowOpen = true; open:set(true)
			elseif value == 0 and windowOpen then
				closeWindow()
			else
				open:set(windowOpen)
			end
		end,
		content = builtin.ImageView { path = ICON, scaling = builtin.type.ImageViewScaling.AutoFit,
			meta = { class = "tf3-dashboard-status-icon" } },
	} })
end)

-- .script.lua resources expose their exports through data(), not a return value
function data()
	return { MainButton = MainButton, StatusWindow = StatusWindow }
end
