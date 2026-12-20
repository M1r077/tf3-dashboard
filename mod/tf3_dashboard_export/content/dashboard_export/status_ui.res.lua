-- Puts the Dashboard button of the mod in the game bar at the bottom, next to Layer Control (rev 33,
-- GameBarInfoDisplayExtension, gui/game_bar/game_bar_widgets.tl; up to rev 32 it sat in the mod button area at the top).
function data()
	return {
		type = "react-plugin ::GameBarInfoDisplayExtension",
		data = {
			filePath = "tf3_dashboard_export::/dashboard_export/status_ui.script@MainButton",
			priority = 51,
		},
	}
end
