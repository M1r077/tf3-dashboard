local ssu = require "::/gui/main/stylesheetutil.lua"

-- rev 33: the button sits in the game bar at the bottom next to Layer Control, and the window takes Layer Control's
-- look (layer_control.css.lua): night blue background, cards, gold small titles in capitals, gold chips when on.
local W = 470
local FLAT = { fileName = "::/gui/menu/design/allwhite_main.tga" }
local ROUND = { fileName = "::/gui/builtin/button/compact_surface.tga", horizontal = { 0, 5, 7, 12 }, vertical = { 0, 5, 7, 12 } }
local WHITE = { 0.96, 0.96, 0.97, 1 }
local INK2 = { 0.74, 0.77, 0.82, 1 }
local GOLD = { 0.96, 0.73, 0.18, 1 }
local NIGHT = { 0.055, 0.075, 0.115, 1 }
local CARD = { 0.09, 0.115, 0.165, 1 }
local SOFT = { 0.14, 0.17, 0.23, 1 }
local DARK_TEXT = { 0.07, 0.08, 0.11, 1 }
local NONE = { 0, 0, 0, 0 }

function data()
	local result = {}
	local a = ssu.makeAdder(result)

	-- game bar button: the same rules as Layer Control's (layer_control.css.lua, "R::Tf3LayerControlButton"), its
	-- neighbour; the icon is drawn the same way too (mod/make_icon.py)
	local B = "R::TF3DashboardStatusButton "
	a(B .. "ImageView!tf3-dashboard-status-icon", { size = { 32, 32 }, minSize = { 32, 32 }, color = { 1, 1, 1, 1 } })
	-- the game darkens the image of a checked toggle
	a(B .. "ToggleButton!tf3-dashboard-status-button!checked ImageView!tf3-dashboard-status-icon", { color = { 1, 1, 1, 1 } })
	a(B .. "ToggleButton!tf3-dashboard-status-button!checked", { backgroundColor1 = { 0.96, 0.73, 0.18, 0.35 } })
	a(B .. "ToggleButton!tf3-dashboard-status-button", { padding = { 2, 2, 2, 2 } })
	-- paused: the open highlight, blinking (status_ui.script.lua); export error: the same highlight in red
	a(B .. "ToggleButton!tf3-dashboard-status-button!dw-blink", { backgroundColor1 = { 0.96, 0.73, 0.18, 0.35 } })
	a(B .. "ToggleButton!tf3-dashboard-status-button!dw-err", { backgroundColor1 = { 0.85, 0.30, 0.25, 0.55 } })
	a(B .. "ToggleButton!tf3-dashboard-status-button!dw-err!checked", { backgroundColor1 = { 0.85, 0.30, 0.25, 0.55 } })

	a("Window#tf3-dashboard-status-window", { size = { W, -1 }, minSize = { W, -1 } })
	a("Window#tf3-dashboard-status-window Window::Content", { padding = { 0, 0, 0, 0 } })

	local R = "R::TF3DashboardPanel "
	a(R .. "R::Component!dw-root", { backgroundImage1 = FLAT, backgroundColor1 = NIGHT, size = { W - 4, -1 }, minSize = { W - 4, 0 } })
	a(R .. "R::Component!dw-root > BoxLayout", { outerSpacing = { 14, 12 }, innerSpacing = { 0, 10 } })
	a(R .. "R::Component!dw-card", { backgroundImage1 = ROUND, backgroundColor1 = CARD, size = { W - 32, -1 }, minSize = { W - 32, 0 } })
	a(R .. "R::Component!dw-card > BoxLayout", { outerSpacing = { 12, 10 }, innerSpacing = { 0, 8 } })

	a(R .. "TextView", { color = WHITE, fontSize = 14 })
	a(R .. "TextView!dw-label", { color = GOLD, fontSize = 13, fontWeight = "Bold" })
	a(R .. "TextView!dw-text", { color = WHITE, fontSize = 14 })
	a(R .. "TextView!dw-sub", { color = INK2, fontSize = 12 })

	a(R .. "BoxLayout!dw-row", { innerSpacing = { 8, 0 } })
	a(R .. "BoxLayout!dw-row > *", { gravity = { 0, 0.5 } })
	a(R .. "BoxLayout!dw-fill", { gravity = { -1, 0.5 }, minSize = { 0, 0 } })

	-- state dot
	a(R .. "R::Component!dw-dot", { backgroundImage1 = ROUND, size = { 12, 12 }, minSize = { 12, 12 } })
	a(R .. "R::Component!dw-dot-ok", { backgroundColor1 = { 0.30, 0.75, 0.40, 1 } })
	a(R .. "R::Component!dw-dot-error", { backgroundColor1 = { 0.85, 0.30, 0.25, 1 } })
	a(R .. "R::Component!dw-dot-starting", { backgroundColor1 = { 0.55, 0.55, 0.55, 1 } })

	-- pause chips: gold = running
	a(R .. "Button!dw-chip", { backgroundImage1 = ROUND, backgroundColor1 = SOFT, borderColor = NONE, padding = { 5, 12, 5, 12 },
		size = { 96, -1 }, minSize = { 96, 0 } })
	a(R .. "Button!dw-chip:hover", { backgroundColor1 = { 0.19, 0.22, 0.29, 1 } })
	a(R .. "Button!dw-chip!dw-on", { backgroundColor1 = GOLD })
	a(R .. "Button!dw-chip TextView", { color = INK2, fontSize = 13, fontWeight = "Medium" })
	a(R .. "Button!dw-chip!dw-on TextView", { color = DARK_TEXT, fontWeight = "Bold" })

	-- rev 35: interval choices, four on one row
	a(R .. "Button!dw-iv", { backgroundImage1 = ROUND, backgroundColor1 = SOFT, borderColor = NONE, padding = { 3, 6, 3, 6 },
		minSize = { 40, 0 } })
	a(R .. "Button!dw-iv:hover", { backgroundColor1 = { 0.19, 0.22, 0.29, 1 } })
	a(R .. "Button!dw-iv!dw-on", { backgroundColor1 = GOLD })
	a(R .. "Button!dw-iv TextView", { color = INK2, fontSize = 12 })
	a(R .. "Button!dw-iv!dw-on TextView", { color = DARK_TEXT, fontWeight = "Bold" })

	a(R .. "Button!dw-btn", { backgroundImage1 = ROUND, backgroundColor1 = SOFT, borderColor = NONE, padding = { 4, 10, 4, 10 } })
	a(R .. "Button!dw-btn:hover", { backgroundColor1 = { 0.19, 0.22, 0.29, 1 } })
	a(R .. "Button!dw-btn TextView", { color = WHITE, fontSize = 12 })
	return result
end
