# TF3 Dashboard — technical details

Short version: [../README.md](../README.md). Repository: https://github.com/M1r077/tf3-dashboard
Other mods (what we may read, what needs permission): [INTEGRATIONS.md](INTEGRATIONS.md).

Quick start (game running, mod "[Second Screen Dashboard](https://mod.io/g/transportfever3/m/second-screen-dashboard)" enabled in the savegame):
- Windows: `run_dashboard.cmd` -> opens a Windows Terminal window (2 panes: collector | server; the "TF3 Dashboard"
  profile is used if it exists, otherwise the default profile). Closing the window stops everything. Without Windows
  Terminal: both in one console, lines prefixed `[collector]` / `[server]`.
- Linux: `run_dashboard.sh` -> both in the current terminal, lines prefixed; Ctrl+C or closing the terminal stops
  everything. `--install-desktop` writes `~/.local/share/applications/tf3-dashboard.desktop`.

Then http://127.0.0.1:8765/ opens in the browser; on a second monitor: full screen (F11).
All the logic is in `launch.py` (shared): first-start icon extraction (when `dashboard/static/icons/_manifest.json`
is missing), port check (waits while the port is taken, so an old instance never keeps serving stale code), restart
of a stopped collector / server (2, 5, 10, then every 30 s; back to 2 s after a minute of normal running), browser
once the server answers, clean stop on Ctrl+C / SIGTERM / SIGHUP. Children also stop if the launcher itself is
killed (window closed): Linux `PR_SET_PDEATHSIG`, Windows a job object with kill-on-close - without it the server
survived the closed pane and kept the port. A collector that exits 2 (another one holds the database lock,
`db/tf3_dashboard.db.lock`) is not a crash: the launcher says so once and retries every 5 s until the other window
is closed. `launch.py --only collector|server` runs one part without prefixes (the Windows Terminal panes,
`_collector.cmd` / `_server.cmd [--port N] [--db PATH] [--no-cmd] [--no-browser]`).
Python: Windows: `python_embedded\python.exe` from the release zip if present, otherwise `py -3` / `python`
(`_python.cmd`); Linux: `python3` / `python` (`_python.sh`). 3.10+, stdlib only, nothing to install.
Developer demo without the game (repository only, not in the release): `run_dashboard_demo.cmd` / `.sh` regenerates
`test/fake.db` with simulated data and serves it on port 8766 with commands disabled.

Three independent parts:

1. **Mod `tf3_dashboard_export`** (`mod/tf3_dashboard_export`, published on mod.io as *[Second Screen Dashboard](https://mod.io/g/transportfever3/m/second-screen-dashboard)*): a game
   script that writes `<Steam>\userdata\<id>\3493540\local\heightmaps\tf3dash_live.lua` and
`tf3dash_slow_<section>.lua` via
   `app.saveUserdata` (folder auto-detected by `collector/tf3paths.py`: Steam registry and libraries,
   `%APPDATA%\Transport Fever 3` for Epic/GOG, on Linux the same folder inside every Wine/Proton prefix found
   (Heroic `GamesConfig`, Steam `compatdata`, Lutris, Bottles, `$WINEPREFIX`, `~/.wine`) and
   `~/.local/share/Transport Fever 3` for the native build, or `config.json`; most recent live file wins, then most
   recent `crash_dump/stdout.txt`. The game log's "User data folder" (a `C:\…` path under Wine) is translated
   through the prefix's `dosdevices` for the cross-check).
   - **why `heightmaps` (rev 27)**: of the three allowed folders it is the only one where no game list shows a
  `.lua` file. Probe of 19 Oct 2026 (a temporary mod writing `tf3probe_*` everywhere): the map editor's heightmap
  list comes from `app.getAllHeightmaps` (`.png` / `.tga` only, our file absent), its town/industry import lists
  every file of `towns_industries` (`app.getAllUserdata`, map_editor.tl:1853) and the mod preset window every file
  of `mod_presets` with a Load button (mod_selector_page.tl:124, 627-660; seen in game). Subfolders are refused in
  every form: `dir/sub` and `dir\sub` give "The directory you trying to access is not available or invalid",
  `sub/name` gives "Forbidden file name". Clean-up: the mod removes its `tf3dash_*` files from `towns_industries`
  at start and the height bands numbered past the current map; the collector deletes the height bands once the
  picture is in `db/`, and the files older revisions left (`tf3paths.cleanup_old_exports`).
   - **why `towns_industries` and a `tf3dash_` prefix (revs 9-26)**: game build 40420 (stability update, 8 Oct 2026)
  restricted `app.saveUserdata` to three userdata folders: `heightmaps`, `mod_presets`, `towns_industries` (any
  other: `The directory you trying to access is not available or invalid`; the list sits next to that message in
  `TransportFever3.exe`). Up to rev 8 the export had its own `dashboard_export` folder, which stopped working that
  day for everybody. `towns_industries` is the least visible of the three (only the map editor lists it, and the
  prefix keeps our files apart from the player's town/industry exports). The companion reads both layouts
  (`tf3paths.prefix_for`): the folder whose live file is the most recent wins, and the collector follows a move
  while it runs (old mod still writing to `dashboard_export`, then the player updates to rev 9).
- fast sections (default 2 s, `tf3dash_live.lua`): `time`, `finance`, `alerts`, `vehicles` (moving fields only: state,
     line, stop, position, speed, load, maintenance)
   - slow sections (default 30 s, one file each: `slow_company.lua`, `slow_cargo_types.lua`, `slow_lines.lua`,
     `slow_stations.lua`, `slow_towns.lua`, `slow_industries.lua`, `slow_depots.lua`, `slow_vehicles.lua` = static
     vehicle fields: name, consist, model, capacity, icon, costs)
   - **why separate files (rev 6, schema 4)**: `app.saveUserdata` serialises and writes the whole table in the calling
     frame. Up to rev 5 everything went into `live.lua`: ~300 KB rewritten every 1-2 s on a 35-line map, of which 90 %
     only changes every slow cycle. Measured 4-5 ms build + 15-19 ms write per snapshot on a fast PC, which we did not
     feel; on a slower PC (disk, antivirus rescanning the file) it was a stutter every second. The author's machine
     hid the problem, a tester's machine showed it. Now `live.lua` is ~30 KB, and after a slow cycle completes its
     files are written **one per frame** (largest: `slow_lines.lua`, ~130-180 KB, once per cycle), then `live.lua`
     starts referring to the new `slow_seq`. The collector waits until every `slow_*.lua` carries the `slow_seq`
     announced by `live.lua` before ingesting (it keeps the two latest cycles per file), then merges everything back
     into one snapshot so the database layer did not change. Mod rev 6 needs companion >= 0.2.0; an older companion
     would see snapshots without lines/towns and log "waiting for the mod's slow_*.lua files".
   - the slow cycle is **time-sliced** (rev 5): it is a job that collects one entity (line, station, town...) per step
     and `guiUpdate` only runs steps for `SLOW_BUDGET` (2 ms) per frame, then resumes on the next frame. A cycle
     therefore spreads over a few dozen frames instead of stalling one frame for several hundred ms. The result replaces
     the previous slow data atomically when the job is complete (`slow_seq` semantics unchanged); only the very first
     cycle after loading runs unthrottled so that the first snapshot is complete. Shared lookups (`getTown2BuildingMap`,
     station/town maps) are fetched once per cycle instead of once per entity. The transport network (`getTpNetData`)
     is never kept across frames (rev 30, GitHub #188): a copy taken at the start of the lines section and used seconds
     later, after a station was rebuilt, pointed at nodes that no longer existed and `getNodeData` crashed the game. It
     is read only in the frame that uses it (line detail, `line_set_terminals`). A town is split
     further into one step per API call, and `getCargoSupplyAndLimit` (~55 ms per town, it walks every building) is
     called for `CACHE.SUPPLY_TOWNS` (2) towns per cycle in rotation, the others keep their last figures. Rev 30 keeps
     more in the mod's `CACHE` table instead of asking again every cycle: town reachability (only shown in the town
     panel) for the town opened on the dashboard (activity hint `town`) and `CACHE.REACH_TOWNS` (2) towns per cycle;
     station catchables (see below); model name and top speed per model id for the session; the entity of
     `industry_workers.gs`. With
     *Debug log* on, the game console prints the duration of each cycle and its slowest steps (measured on a 10-town
     map: 0.7 s per cycle, worst step 40 ms for the longest line).
   - every section runs inside a `pcall`; a failing section shows up in `errors` without blocking the rest (in the
     time-sliced sections a failing entity is reported individually and the others are still exported)
   - mod parameters (Mods menu of the savegame): fast / slow export, vehicles on/off,
     **Permit game control** on/off (off by default), debug log, and (rev 25) six feature switches, all on by default:
     map roads/tracks (`feat_geo`), terrain relief (`feat_heightmap`), line routes (`feat_line_paths`), vehicle
     catalogue (`feat_catalogue`), finance journal (`feat_journal`), too-long vehicle check (`feat_overlength`). The
     dashboard can flip them for the running game (`set_feature` command, so only with Permit game control; held in
     `COST.live`, not saved: the next load starts from the mod params). Rev 33 adds `feat_slow` (the slow cycle; no
     mod param, the first cycle always runs) and `feat_vehicles` (its mod param is `export_vehicles`), and two more
     ways to flip them: the Dashboard window in the game (`guiHandleEvent` "set_feature" / "refresh") and the
     `features` / `refresh` fields of activity.lua (timing only, so no Permit game control; companion 0.23.0+).
     "Refresh now" (`COST.refresh`) runs one slow cycle and one fast export with the vehicles, paused parts
     included. The "Status button" param (rev 26-32) is gone: the button is how the mod is controlled. live.lua carries `features = {on, param}`, the
     collector stores it in `snapshot.features` on change and every 5 minutes, `/api/cost` returns the newest. Names are kept short on purpose: the game's settings
     panel puts the widget to the right of the name on a fixed width, long names push the buttons out of view.
   - **publishing / updating on mod.io** (author only): edit `mod/tf3_dashboard_export` in this repo (bump
     `revision` in `mod.json`, update `_metadata/description.html` and the gallery images `1.png`, `2.png`...), then
     mirror it to the game's staging area: `robocopy mod\tf3_dashboard_export "<Steam>\userdata\<id>\3493540\local\staging_area\tf3_dashboard_export" /MIR`.
     `_metadata\mod.io_fileid.txt` (git-ignored, written by the Mod Hub at the first upload) must be present in the
     staging copy so the Mod Hub offers *Update* instead of creating a new entry. Mod Hub -> My Mods -> Update, with a
     changelog. Title and description on mod.io are overwritten by `modinfo.json` / `description.html` at every update.
     **Do not trust `stdout.txt` to tell whether the upload worked**: a successful update (rev 6) still logged
     `Uploading mod file .../.cooked_pc/` followed by `[Error][Http] Non 200-204 response received: {"error":{"code":500,...}}`,
     several `Mod with ID: <id> changed status: unknown error` and `Staging Mod ... has modified files`; the same
     `unknown error` lines appear on a plain re-subscribe. The 500 comes from a later request of the sequence, after
     the files were stored. Check on the website instead: mod page -> Admin -> Files, every update adds a pair of files
     (Win/Mac/Linux + XSX/PS5), the live pair has its *Publish* button greyed out. The site shows "Version 1.0" for every
     file (the game does not send the revision); the only reliable revision number is `revision` in the `mod.json` inside
     the zip (or `C:\Users\Public\mod.io\<game>\mods\<id>\mod.json` once the mod.io copy is updated). Every update
     creates a pair of files, Win/Mac/Linux + XSX/PS5; the Mod Hub has no setting to leave the consoles out. The
     previous pair can be deleted once the new one is live, but **the live file of a platform cannot be deleted**.
     Deleting a file is done on the website, mod page -> Admin -> Files; the file ids are listed by
     `GET https://g-10640.modapi.io/v1/games/10640/mods/<id>/files?api_key=...` (`api.mod.io` is deprecated, only the
     per-game `modapi.io` host answers, and Cloudflare rejects the default `Python-urllib` User-Agent with error 1010:
     send a browser-like `User-Agent` header).
   - **staging always wins over mod.io**: when two installed mods share the same `modId`, the game loads only one of
     them, and it is the staging copy (`stdout.txt`: `Multiple (2) mods with same id found tf3_dashboard_export, the
     one from .../staging_area/tf3_dashboard_export/ has been selected`). The two "Second Screen Dashboard" entries
     in the savegame's mod manager are therefore *not* two selectable copies: whichever is ticked, the staging code
     runs. To test what subscribers actually get, move the staging folder out of `staging_area` (e.g. to a parking
     folder next to the repo), restart the game; move it back to continue developing. The savegame is unaffected (one
     modId, settings kept). Never copy the mod into `local\mods\` as well.
   - **testing a new revision in game before publishing**: mirror the repo to the staging copy (robocopy above),
     reload the savegame; the staging code is what runs (see previous point).
   - must be enabled in the savegame (Mods menu), like any script mod
   - also exports the game language (`time.lang`), the icon type of each vehicle (icon_type: Bus, Truck,
     TrainSteam/Electric/Diesel, Tram, Aircraft, Helicopter, Ship), the localized model name (`model`), the neutral model
     key (`model_key`, e.g. `train/re_44i`) and the full consist (`parts`, e.g. `train/re_44i,waggon/ew_ii,-waggon/ew_ii`;
     `-` = reversed element) so the dashboard can show the real icons
   - cargo types are exported with their localized name AND a neutral key (`key`, name of the `.cargo` file); language
     and cargo names are re-read every slow cycle, so **changing the game language is picked up without restart** (the
     dashboard follows the game language while the selector is on "auto")
   - **return channel (dashboard -> game)**: the mod reads `heightmaps\tf3dash_cmd.lua` 4x/s (`app.loadUserdata`),
     executes the command if it is in the whitelist, deletes the file and reports `cmd_ack` in the next snapshot.
     Commands: set_speed (0 = pause, 1, 2, 4), set_calendar_speed (factor 0.25..4 = the game's "Calendar speed"
     slider; the engine stores a day length in ms, 1x = 4000 ms/day, so 0.25x = 16000 and 4x = 1000 — observed in
     the exported `millis_per_day`), pause, toggle_pause, focus_entity, focus_position, follow_entity,
     select_entity (opens the entity window in the game, like a click), open_line_manager (line/vehicle manager on a
     line), close_windows, vehicle_stop, vehicle_start, vehicle_reverse, vehicle_depart, vehicle_to_depot, ping.
     Nothing irreversible (no buying, selling, demolishing).
   - **activity hint (dashboard -> mod, rev 6)**: on every real interaction with the dashboard (click, key, wheel,
     throttled to one per 1.5 s) the server writes `heightmaps\tf3dash_activity.lua` (`POST /api/activity`). The mod
     polls it with the same folder listing as `cmd.lua`, deletes it, and for `ACTIVITY_WINDOW` (2 s) relaxes its
     timing: a slow cycle is started at once if the previous one is older than `ACTIVITY_MIN_AGE` (5 s), slow steps
     run with `ACTIVITY_BUDGET` (50 ms per frame instead of 2 ms) and all `slow_*.lua` files are flushed in the same
     frame. Rationale: the only moments when a hitch in the game is invisible are the moments when the player is
     looking at the second screen — and those are exactly the moments when fresh data is wanted. It is not a
     command: it works whatever *Permit game control* says and never changes the game state, only when the mod works.
     The hint may name a line (`line`, rev 30): the mod then collects that line's **line detail** (`LD.collect`) in one
     frame and writes `tf3dash_line_detail.lua` (`item = {line, stops = [{stop_index, terminals, waiting}]}`): the full
     terminals (type / class / length / speed_mod / compatible / overlength) and the waiting cargo of every stop, read with
     `getTpNetData()` in that same frame as the game's line window does (line_util.tl). The dashboard sends it when the
     line panel or its stop editor opens, then every 10 s while the panel stays open on the Lines tab with `quiet = true`:
     a quiet hint collects the detail only (no relaxed budget, no slow cycle restart). Same line at most every 3 s
     (`LD.MIN_AGAIN`). The collector merges it into `line_stop` (`Store.ingest_line_detail`) and keeps it across later
     cycles as long as the stop's station group is the same. The hint may also name a town (`town`): its reachability
     is refreshed in the next cycle.
     **Line management**: line_set_stop (load mode, min/max stop time, extra wait, cargos not loaded, forced unload
     at a stop; the mod copies the Line component, changes the given fields and sends makeLineUpdateCmd, exactly like
     the game's filter window; the route is never touched), line_set_all_stops, line_stop_all / line_start_all /
     line_all_to_depot (one command per vehicle), rename_entity, line_set_terminals (preferred + alternative terminals
     of a stop; the station does not change, the game recomputes the path and may refuse if there is none, as in its
     own window; from rev 30 a terminal the line's vehicles cannot use is refused, checked on the network of that frame,
     and unknown, e.g. a line without vehicles or with a dead stop, is let through).
     The mod exports the configuration of every stop (stop_list: load_mode, min_wait, max_wait, max_add_wait,
     waypoints, force_unload, no_load, max_load, terminals = the numbering of the station group's terminals (n, station,
     terminal; up to rev 29 also type / class / length / speed_mod / compatible / overlength, from rev 30 in the line
     detail above), alternatives = alternative terminals) + custom_filters / reservation_priority.
     Depots export `pos` (streetConnectorSystem.getConstructionEntityForDepot -> CONSTRUCTION.transf), stored in depot.x/y.
     Each stop also has `waiting` = items waiting there for this line, per cargo type, with the number of unhappy
     ones (api.engine.util.cargo.getCargoQualityDataAtStop; the figure of the game's line window), shown in the stops
     table; in the continuous export up to rev 29, in the line detail from rev 30.
     Stations (mod rev 15+) carry the same per cargo for the whole station (`waiting`, getCargoQualityDataAtStation),
     asked only for the cargo types carried by the lines calling there: ~1 engine call per line stop instead of
     stations x cargo types (67 x 14 = 938 on the reference save). Stored as JSON in station_state.waiting; the
     station detail shows it as icon chips, red when some items have waited too long. calculateStationUsage keeps
     giving the single total (`used`) and the capacities.
     In TF3 only passengers wait at a station: the getCargoQualityDataAt* family is documented "persons waiting" and
     the game never calls it with another cargo type; freight-only stations have used = 0 and capacity 0 for ever (202
     cycles on the reference save). Freight sits in the piles of the industries and warehouses in the station's catchment
     area until a vehicle calls. So (mod rev 16+) each station also carries `catch` = the stock lists in reach
     (catchmentAreaSystem.getStationCatchables(station, true)), stored once on station.catch since it only changes when
     something is built. Rev 30 caches it in the mod (`CACHE.catch`): read again when the number of industries or
     warehouses changed, when the station's construction changed, and for `CACHE.CATCH_STATIONS` (5) stations per cycle
     in rotation. `entity` is no longer exported (nothing read it). Only entities with an `INDUSTRY` or (mod rev 29+) a
     `WAREHOUSE` component are kept, each with `kind` industry / warehouse: warehouses are not industries in TF3, they
     carry their own component (`stockList`, `construction`), as the game's gui/main/cargo_util.tl resolves it. Town
     buildings with a cargo demand are left out (a town-centre stop catches about a hundred). Revs 16-28 kept industries
     only, so a station next to a warehouse did not show it. From rev 29 the mod also exports the warehouses in the
     industries section (`warehouse = true`, name, position, storage piles; no level, rules or boosters); the
     collector flags them `industry.is_warehouse = 1` and the server leaves them out of the Industries tab, the map's
     industry layer and the industry cargo layer. The server joins catch to the output piles (storage piles count as
     output) (`/api/stations` catch[].stock, catch[].kind) and the dashboard shows "Can load" chips in the table and
     one row per industry or warehouse in the detail. When `used` exceeds the sum of waiting passengers the difference is shown as a grey "in transit" chip
     (boarding, or moving between platforms).
     Full catalogue of what the API allows (done / doable / risky / impossible): docs/API_CATALOGUE.md.

2. **Collector `collector\collector.py`** (Python, stdlib only): watches `live.lua`, parses it (`luatable.py`, own Lua
   table parser) and fills `db\tf3_dashboard.db` (SQLite, schema `collector\schema.sql`).
   - `run_collector.cmd` / `run_collector.sh`: starts watching (Ctrl+C to stop), arguments passed through
   - `python collector.py --once`: import the current file once
   - `python collector.py --status`: database summary
   - `python collector.py --list-games` / `--forget-game <id>`: a "game" = one player entity; the dashboard only shows
     the most recently seen game. `--forget-game` deletes everything recorded for another savegame.
   - a snapshot that crashes the import is logged to `db\collector_errors.log` (full traceback) and skipped; the
     collector keeps running. While that file was written in the last 24 h, the collector says so at start-up and the
     dashboard shows a red bar (count, last failure, path) - delete the file once the cause is fixed.
   - schema changes: a new column goes to `schema.sql` **and** to `Store.MIGRATIONS` (ALTER TABLE on existing databases).
     Two nets behind that rule, after 0.6.1 shipped a column without its migration and lost the slow history of
     pre-0.6.1 databases for three releases: `Store._sync_columns()` adds at start-up any column `schema.sql` declares
     and the database lacks (reported as "database upgraded: added ..."), and `test\migrate_check.py` (run by
     `build_release.py`, no archive if it fails) opens the old databases in `test\` with the current code, ingests the
     recorded export in `test\export\` and fails when a table stays empty, when the columns differ from a fresh
     database, or when the data only got in thanks to the safety net.
   - slow sections are only stored when they were re-collected (`slow_seq` changed)
   - retention (`Store.rollup`, every 60 s): per-snapshot detail (vehicles, alerts, finance) is kept for 2 h, then rolled
     up per minute into `agg_*_min`; beyond 2 h the slow snapshots (lines, towns, stations, industries, depots: ~20 KB
     each) are thinned to the last slow snapshot of each game day (`year, month, day` of the snapshot: pauses and game
     speed need no special case; `agg_meta.thin_until` marks the progress, each pass re-scans one day back). Slow
     history is then kept for as long as the game exists (no purge: the game never forgets its logbooks either;
     `--forget-game` is the only way out). Per-vehicle minutes are dropped after 7 days
     (`--detail-hours`, `--vehicle-days`). Size: ~20 KB per game day, ~7 MB per game year on a medium network.
   - space (`Store.compact`, 2 min after start then hourly): `wal_checkpoint(TRUNCATE)`, and `VACUUM` when the freelist
     is at least 25 % of the file (and 2500+ pages). Measured: 132 MB with 75 MB free -> 26 MB in 0.2 s. Without it the
     file never shrinks and the WAL grows while the server holds read transactions (a 0.5 GB database was reported).
     `--rollup` runs both once and exits.
   - **savegames**: one `game` row per save, key = `player:<entity>` (the game reuses the same player entity at every
     load of that save, so the history continues across sessions; two different saves get two rows and the dashboard
     shows the one with the latest snapshot). `game.label` = first town (alphabetical) + date first seen; `last_game_day`
     = the game date of the last snapshot (for the UI). A reload of an older save is detected on the simulation clock
     (see "Time axis and reloads" below): logged in `game.reloads` (JSON, last 20), the branch recorded beyond it is
     deleted, the date tile turns amber for 24 h and the tooltip says "reloaded from … to …". `--list-games`,
     `--forget-game ID`.
   - **offline (game closed)**: the pages keep showing the last recorded situation of the shown save, with an amber bar
     under the header ("Game closed - <save> as last recorded, <date> (<ago>)"). `server._live_state()`: fresh = the
     newest snapshot's `real_time` (export time, not import time) is younger than `LIVE_MAX_AGE_S` = 120 s.
     `/api/overview.live = {fresh, age_s, offline, selected, has_other}`; offline forces `commands.accepted = 0` and
     `POST /api/cmd` is refused (nothing reads the command file). While offline the user may pick another save in
     "Savegames & backups" ("View"): `POST /api/select_game {key}` sets `_selected_game` (server memory, shared by every
     browser) which `_gid()` / `_game_key()` honour; every "latest snapshot" lookup is scoped to that game. The choice
     is dropped as soon as a fresh snapshot arrives (the game decides what is shown). Tags: "current" (shown = last
     played), "shown" / "last played" when they differ.
   - **forget a save** ("Forget" in the panel): the server only reads the database, so `POST /api/forget_game {key}`
     stages `db\forget_pending.json = {keys: [...]}` (refused for the save being played), removes the save's camera
     views and travellings, and the collector's loop (`Store.apply_forget_requests`) deletes the rows within a pass
     and compacts. `/api/games` reports `forget_pending` and `db_size = {file, wal}` (bytes on disk).
   - **backups** (settings panel, "Savegames & backups"; `POST /api/backup`): `db\backups\tf3-dashboard-<label>-<stamp>.zip`
     = consistent copy of the database (SQLite backup API, taken while the collector writes) + `camera_views.json` +
     `manifest.json`. Restore (`POST /api/restore {file, what}`): `views` merges the camera views at once (only for saves
     that have none); `all` also writes `db\restore_pending.db`, which `tf3paths.apply_pending_restore` swaps in at the
     next start of the collector or the server (whichever first; the previous database is kept as
     `tf3_dashboard.before-restore-<stamp>.db`). While both run, the live file cannot be replaced on Windows: the swap
     waits for a full restart of `run_dashboard.cmd`.

3. **Dashboard `dashboard\server.py`** (stdlib, read-only on the database): JSON API (`/api/overview`, `finance`,
   `alerts`, `lines`, `line_history?id=`, `vehicles`, `fleet`, `vehicle_history?id=`, `towns`, `town_history?id=`,
   `industries`, `stations`, `depots`, `map`) + `POST /api/cmd` (`{cmd, args}` -> writes `cmd.lua` for the mod; local
   only; `--no-cmd` to disable, `--cmd-dir` to change the folder) and the page `static\index.html` (3 s refresh,
   `?tab=lines` to open a tab, `?lang=de` to force a language).
   - **Multilingual**: `static\i18n.js` (en / fr / de / pt-BR). Language = `?lang=` > selector choice (localStorage) > game
     language (exported by the mod) > browser. To add a language: copy the `en` block and translate.
   - **Game icons**: `dashboard\extract_icons.py` extracts the TGA files from `base\content\gui.zip`,
     `game_mechanics.zip` and `cargos\*.zip` as white-on-alpha PNG (recolored in CSS via mask) into `static\icons\`
     (+ `icons\cargo\` in color, named by neutral key `grain.png`...). Also extracts the **icons of every vehicle** (colored
     side view, base game + DLCs: buses, trucks, trams, locomotives, wagons, planes, helicopters, zeppelins, ships) into
     `icons\vehicles\<cat>\<model>.png` + `_manifest.json`; the dashboard shows the real model in the tables and the
     **whole consist** in the vehicle sheet (unknown model, e.g. from a mod -> generic pictogram). Stdlib only (own TGA
     decoder + PNG writer, no Pillow); run automatically by `launch.py` at first start when
     `static/icons/_manifest.json` is missing; the game is found through `game_dir` in `config.json`, the Steam
     libraries (`libraryfolders.vdf`), Epic manifests / GOG registry (Windows), Heroic's installed games and the
     usual folders inside Wine prefixes (Linux); a GOG Linux install's `game/` subfolder is accepted. The icons are
     not redistributed; `launch.py` extracts again when `extract_icons.py` is newer than the manifest (a new version
     using more of the game's icons). **Rule**: an icon means here what it
     means in the game, never something else (the camera manager's play / stop / save / pencil / bin are reused for
     the travellings for that reason). The few functions the game has no icon for (the camera movements: orbit,
     dolly, flyover, sweep, spiral, reverse) are drawn by `dashboard/own_icons.py` (Pillow, white strokes, 48 px) into
     `static/icons/own/`, which is committed.
   - **Game control**: pause / x1 / x2 / x4 bar in the header (shortcuts Space, 1, 2, 3), camera buttons on
     vehicles / lines / towns / industries / stations / depots / alerts, vehicle sheet: follow, stop / start, reverse,
     depart, send to depot; click on the map = camera on the object (Shift+click on a vehicle = follow). Greyed out when
     the mod parameter "accept commands" is off.
   - **Camera views** (Map tab panel, mod rev 7 / companion 0.3.0): the mod exports `snapshot.camera`
     (`api.gui.camera.getCameraData()` = {x, y, dist, angle, pitch} + the followed entity) in every fast snapshot;
     the collector stores it as JSON in `snapshot.camera`; the server returns it in `/api/overview` and the map draws
     it (dashed square). "Save the current view" stores those five numbers under a name in `db\camera_views.json`,
     keyed by the collector's game key (`player:<entity>`), so each savegame has its own list (9 at most). Recall =
     `set_camera` command (the mod detaches a running follow camera first, else it pulls the view back); also
     Shift+1..9 and a click on the numbered pin on the map. Update / rename / reorder / delete through
     `POST /api/views`. With a rev 6 mod the panel explains that revision 7 is needed.
   - **Map geography** (mod rev 11 / companion 0.5.0): the mod writes `tf3dash_geo.lua` once after the first slow
     cycle, then again only when the number of `BASE_EDGE` entities changed (checked once a minute, one call). Content:
     `bounds` (`api.engine.terrain.getBoundingBox()`), `tiles` + `water_level` (`TERRAIN` component of the world),
     `water` = the contours of every `WATER_MESH` entity (`riverSystem.getWaterMeshEntities` over the whole tile
     range), simplified with Douglas-Peucker at 6 m and flattened to `[x, y, x, y, ...]`, and `edges` = every street
     and track edge as `[x0, y0, x1, y1, kind]` (`BASE_EDGE.position0/1`; kind bit 0 = track, bit 1 = bridge, bit 2 =
     tunnel, bit 3 = scenery track frozen in an industry construction, per
     `streetConnectorSystem.getConstructionEntityForEdge` - drawn, but left out of the ruler's rail graph). Collected one water mesh / 40 edges per step under the slow budget (2 ms per frame, 50 ms while the
     player is on the dashboard), so the first collection takes a second or two of frames and never stalls; the game
     log line `geo written: N edges, M water contours (a -> b vertices) ...` gives the cost. The collector re-reads
     the file on mtime change into the `geo` table (one JSON row per game); `/api/geo?have=<seq>&game=<id>` answers
     `unchanged` unless a new file arrived. The map tab draws water (fill, even-odd) and the network (streets thin,
     tracks lighter, bridges lighter still, tunnels dashed) once per view into an offscreen canvas and blits it on every
     refresh; "Recentre" fits the real terrain bounds instead of the cloud of points. Lines are still drawn stop to stop.
     Two findings from build 40420: `getEntitiesWithComponent(BASE_EDGE)` fails ("Cannot loop over this component
     type"), so the edges come from `streetSystem.getNode2SegmentMap()` (every segment from both its nodes, deduped,
     7 ms for 4 800 edges); and the sea and lakes are NOT water meshes (those exist only for rivers, one per tile), so
     a 256x256 grid of `terrain.isOnWater` (run-length encoded per row) plus a 64x64 grid of `getHeightAt` give the
     land/water picture and a soft relief, the way the in-game minimap mods do it. Measured on an 11 km map with 4 813
     edges: 472 steps, 2.8 s of collection spread over frames, 28 ms to write, 205 KB file, ~140 KB JSON row.
     The collector hashes the content: the mod rewrites the file on every load, the row (and the browser cache) only
     change when the geography did. Shore refinement: the cells whose 4-neighbourhood mixes land and water are
     resampled 4x4 (`shore = [[col, row, mask16], ...]`, 1 389 cells = 22 000 extra `isOnWater` calls on the test map,
     under a second of frames); the terrain bitmap is built at that sub-cell resolution (1024x1024) and the water-mesh
     contours are no longer drawn over it (tile seams). Heights every 2 cells (128x128); the light looks use a height
     ramp (green - ochre - grey - snow above 90 % of the map's range), the dark ones a snow cap only.
   - **Map style** (gear next to the layer checkboxes, `tf3.map` in localStorage): look (dark / night / atlas /
     paper), relief, network and line strength; `?mapstyle=<look>` forces a look (screenshots). The map view (zoom /
     pan) is remembered per savegame (`tf3.mapview.<key>`) and never refitted under the player's hands; Recentre
     forgets it.
   - **Views attached to a vehicle** (mod rev 11): saving a view while the camera follows a vehicle offers to attach
     it; the view stores `follow` (entity) + `follow_name`; recalling it sends `follow_view {entity, dist, angle,
     pitch}` - the mod calls `followEntity` and re-applies the framing for ~12 frames while the follow camera
     settles. Such a view is active while that vehicle is followed; the single-view travellings are disabled for it
     (its position moves), the chain uses its saved position.
   - **Line routes** (mod rev 11 / companion 0.5.0): where a line really runs. Two sources, merged leg by leg (a leg =
     the way to stop N): (a) *real* - the mod reads each vehicle's `MOVE_PATH.path.edges` (records `{edgeId, dir}`;
     `edgeId.entity` is the BASE_EDGE segment exported in the geography) in the slow vehicles section, keeps per (line,
     leg) the longest sequence seen (a vehicle that just departed holds the whole leg), replaces it when the last edge
     differs (rerouted), and writes `tf3dash_line_paths.lua` only when something changed (2-3 ms, a few KB); the
     collector stores it in `line_path`; (b) *predicted* - the server (`predicted_routes`) runs a shortest path on the
     geography for the legs no vehicle has driven yet: Dijkstra over the street edges for bus / truck / tram lines, over
     the track edges for trains (`line.transport_modes`: 7-8 train, 10/12 ship, 9/11/13 air), A* over the water cells
     of the land/water grid for ships (no corner cutting through land, a small penalty along the shore), straight for
     aircraft; 35 lines / 89 legs in 145 ms, cached until the geography or the stops change. `/api/line_paths` returns
     per line the legs as edge ids or points, predicted ones flagged; the map draws real legs solid and predicted ones
     dashed, chaining the geo segments (each oriented to continue from the previous end). About 20 % of a real leg's
     edge ids are not BASE_EDGE segments (tracks inside stations, depots, construction lanes): the chain skips them
     (gaps under 150 m are bridged), which is good enough on the map. The line tour sends this polyline (thinned to
     60 m) with the stops marked (`args.stops`, 0-based) so the camera follows the rails; the mod adds a high
     waypoint every 2 x alt on long legs.
   - **Smooth vehicle motion** (companion 0.12.0, Settings, off by default): the mod samples positions every 1-2 s
     and the page polls every 3 s, so a marker jumps 100 m or more at a time. With the option on, the map is drawn as
     two pictures - a base (geography, lines, stations, industries, cargo layers) kept in an offscreen canvas while
     nothing it depends on changes (view, toggles, theme, routes, the entities themselves - not the mere arrival of a
     sample: a 15-30 ms rebuild inside the animation would be a visible hitch every 3 s), and a frame (vehicles,
     alerts, camera, pins, ruler) drawn over a blit of it on every display frame - and each moving vehicle is advanced
     along its leg between two samples. The leg: (line_id, stop_index) from the sample, the matching piece of the
     line routes above (tagged with the stop they lead to; a leg is split where the chain of segments has a gap, the
     piece nearest the vehicle is taken; when no piece of that stop is within 60 m - a shuttle has one leg for both
     ways, a predicted leg can be missing - the nearest piece of the line is borrowed and the direction comes from the
     progress between two samples). The marker is projected on it (nearest segment, searched around the previous one
     first) and pushed forward by `pace x rate x elapsed`, clamped at the leg's end.
     *Pace*: the vehicle's speed MEASURED from its sampled positions (abscissa gained per game second between the two
     last samples, by the sample's own game clock), smoothed over 3 samples. The speed the game reports is the
     instantaneous figure at the sampling instant: 94 % of the time within 30 % of the measure, but a bus pulling out
     or a ship turning is far off, and following it made some markers surge while others crawled; it only serves for
     the first sample on a leg. The pace ramps linearly from what the marker had to the new figure over one sample
     interval (the distance being the integral of the ramp), so a change of pace is never a step; a vehicle that
     stopped ramps down to zero the same way instead of freezing where the marker was.
     *Rate*: game time per real second between the two last samples (`snap.game_time_ms` / `received_at`, now in
     `/api/map`): 0 while paused, 1, 2, 4 at the game's speeds, no separate pause logic. `received_at` has whole
     seconds, so a single measure is off by up to 30 %: the first measure snaps to the nearest whole number when within
     35 % of it, later ones only confirm; two measures in a row disagreeing by more than 40 % mean the speed changed.
     *Latency*: a sample is 0.5-3.5 s old when it arrives while the model kept going, so the model is normally a
     little ahead; while the vehicle stays on the same leg and the model leads the sample by less than three intervals
     (or lags by less than one), the model is kept, and its lead is held where it was first seen by a nudge of the
     pace of at most +-4 %. Otherwise the sample wins. A new sample never teleports the marker: the offset between
     the drawn point and the new model, both taken at the last frame drawn, fades out (smoothstep) over the time the
     marker needs to cover it at a third of its pace (600 ms at least, 15 s at most) while the marker keeps its pace.
     *Clock*: every marker of a frame is computed at the vsync timestamp `requestAnimationFrame` hands over, not at
     `performance.now()` inside the callback - the callback starts a varying number of ms after vsync, and reading
     the clock there put a jitter of several ms on every 16 ms step, which the eye reads as stutter. The loop stops by
     itself when the game is paused, the tab is not the map, the page is hidden, the vehicle layer is off, or no
     sample has arrived for 15 s (last frame on the sample positions). Hover, click and the attached camera pins use
     the drawn position.
     Measured in headless Edge against a 40 s replay of real samples (330 vehicles, 280 on a leg, game speed x2): 1.3 ms
     per frame at 60 fps; the frame-to-frame speed of a steady vehicle is constant to the metre (14 14 14 ... m/s per
     frame), the median variation of pace over 40 vehicles is 8-14 % (what remains is real: buses at stops, ships
     turning). The game, the mod and the collector are untouched. `TF3_MOTION` in the console shows the live
     figures (`.ms` per frame, `.rate`, `.by` per vehicle).
   - **Travelling** (mod rev 10): the dashboard sends `camera_path {points, duration, loop, ease}` once; the mod
     keeps the path and, on every `guiUpdate` (= every rendered frame), interpolates and calls
     `setCameraData`. Since mod rev 18 the motion follows textbook rules instead of per-leg tweaks: a Catmull-Rom
     spline with the waypoint *times* as knots (Barry-Goldman form, Yuksel-Schaefer-Keyser 2011) on the ground
     point, the distance, the unwrapped heading and the pitch, so the speed is continuous through every waypoint;
     one speed profile for the whole path with minimum-jerk quintic ramps (Flash & Hogan 1985) of at most 3 s at both
     ends and constant speed between (none on a loop); heading and pitch through a first-order filter (0.6 s) fed with
     the spline 0.6 s ahead, so a change of turning rate is rounded off without lag at constant rate. The heading
     convention (`camLook`: the camera looks along (-cos a, -sin a) in map coordinates, rev 28; revs 18-27 used
     (cos a, -sin a), mirrored east / west) is measured against a keyframe file of the game's camera tool taken at
     the same spot (free camera angle = orbit angle - pi; the eye position matches to 0.3 m) and shared with the
     dashboard's cone drawing. Ground clearance (rev 28) only raises the pitch: the eye is kept above the highest
     terrain of a 12 m cross around it (margin 1.5 m + 5 % of the distance, at most 14 m) and the line of sight above
     the terrain at 1/2 and 3/4 of the way back (margin 3 % of the distance, at most 5 m); the lift then goes through
     a low-pass + rate limit (0.35 rad/s up, 0.025 down) with a hard floor 1.5 m above that cross, held and released
     at 0.02 rad/s. The lift asked for is the highest of now and of the path 0.5, 1 and 1.5 s ahead
     (`CAM.LOOK_AHEAD`), so the camera rises before a bump instead of reacting to it.
     *Lead-in* (rev 28): `camera_path` / `camera_tour` take `lead` = seconds; the mod builds a short path from the
     current camera to the first point (`CAM.lead`: one leg, or two over a middle point at 0.6 x the distance and at
     least 0.45 rad down when the hop is longer than 1.5 x the viewing distance), eased over its whole length, then
     hands over to the travelling with the filter and lift state (no jolt at the seam). `snapshot.camera.path.lead`
     is true meanwhile and `progress` stays 0. The dashboard computes `lead` with the same formula (2.5 s + 1 s per
     600 m + turn / 0.6 + 0.8 x |log zoom ratio| + 2 x pitch change, 14 s at most, 0 when already there): the music
     is started inside the click (browsers allow audio only there) but silent, rewound and faded in at the end of the
     lead-in, or earlier when the snapshot says the lead-in is over.
     *Random travelling*: `trvRandom` in app.js picks a line tour (lines with a route are twice as likely), a
     `spot` (station 70-220 m, town 250-700 m, industry 120-320 m away, 7-20 degrees down, any heading) with one of
     the view movements, a saved view, or the chain of the views. A `spot` recipe stores its framing, so it can be
     saved like the others.
     *Export* (`POST /api/keyframes`, server.py `write_keyframes`): the dashboard samples the travelling every 0.5 s
     with a copy of the mod's spline (`pathSampler`, checked against `camPathAt` / `camPathWarp`: identical). It
     writes the free camera of the game's Camera Manager: eye = target - look x dist x cos(pitch), height = target
     ground + dist x sin(pitch), angle = atan2 of the look direction (the orbit angle - pi), pitch negative looking
     down, fovY 1.0472. The ground under and around the eye comes from the relief picture (the coarse grid without
     it). The eye is lifted where the terrain needs it (highest need within 1.5 s, smoothed). The server writes only
     numbers, in the layout of the tool's own files, to `<userdata>/keyframes/tf3dash_<ascii name>.lua` (the folder
     next to the export folder). A line tour is rebuilt from its stops along the track (`lineTourPoints`, the
     mod's `camTourBuild` without the vehicles). Revs 18-27 forced 0.25 rad and 60 m, so no low shot survived; the first rev 28 build applied the
     raw lift every frame and shook close to the ground. Cost: a few multiplications and one Vec5f per frame. It stops by
     itself at the end (or loops), on `camera_stop`, on `set_camera` / a new path, when a follow camera is active,
     or when the camera is no longer where the mod left it (the player grabbed it). `snapshot.camera.path
     {playing, progress, loop, n}` is exported while it plays; the panel shows a progress bar and the map draws the
     path (dashed when idle, solid while playing). An older mod answers "unknown command": the panel says revision
     10 is needed. Three ways to make a path, all in the dashboard except the last:
     - *Around one view* (camera button on a view's row, or pick a view and press Play): the view is the subject,
       the points are generated around it — pan (the eye stays, the heading turns onto the view), truck (sideways
       past it, heading kept), push in (slow approach along the line of sight, the default), reveal (back and up from
       the view); these four keep the view's height and pitch and end on it (after a hand-made camera-tool
       sequence: low, nearly level, one slow move per shot) — orbit (full turn), dolly (far -> view, or away), flyover (high and
       far, levelling out), sweep (back and forth +-45 degrees), spiral (turn while coming closer). Direction,
       amplitude (x0.5/1/2), duration (10/20/40/90 s), loop. The duration is a minimum: the pan speed is capped at
       0.1 rad/s (the cinematographers' rule of one frame width per 7 s with the game's ~40 degree field of view), a
       full orbit therefore takes about 63 s whatever the button says, and the row shows "-> 63 s" when it applies.
     - *Chain all views*: the saved views in order, the duration spread over the legs, same pan cap.
     - *Line tour* (button on a line's sheet, `camera_tour {line, route, closed, alt, speed, loop}`): the dashboard
       sends the stops of the line; **the mod reads the positions of the line's vehicles at that moment**, inserts
       them along the route, merges points closer than alt/2, puts an approach and an exit point around every point
       of interest (heading swinging -17 -> +17 degrees across it, so the camera pans over the subject) and a high
       waypoint every 2 x alt along long stretches, then plays it as a normal path. Distance = 8 % of the span
       of the line, 150-500 m, x amplitude; rev 28: stops at 0.6x, vehicles at 0.45x, approach/exit at 1.0x,
       stretches at 1.4x (was 0.8 / 0.7 / 1.05 / 1.15); pitch 0.25-0.38 rad (a low three-quarter shot, the horizon in the frame; was 0.9-1.0), heading
       0.6 rad off the direction of travel (`CAM.TOUR_SIDE`), swing +-0.2 rad; constant ground speed = alt/16 per second (the duration preference can only speed it up, capped at
       alt/6). It is a snapshot: a vehicle that
       moves on during the flight is not followed - a live-tracking version was tried and dropped because vehicle
       positions only change on simulation ticks and the picture jerked.
     Preferences live per browser in `localStorage tf3.travel`.
   - **Music** (companion, not the game: there is no "play this file" API): audio files dropped in `<companion>/music/`
     (mp3, ogg, m4a, wav, flac; `GET /api/music`, served under `/music/<name>`, never part of the release zip) play
     in the browser with every travelling. "Any" (default) picks a random track, or one track, or none; fade in 2 s,
     fade out over the last 3 s of the travelling unless "Let it finish" is on; a manual stop fades over 1 s; a
     track already playing is kept when another travelling starts (its end is pushed back, never cut); "Stop the
     music" appears while a track lingers. Browsers only allow audio to start inside a click, so `play()` is called
     synchronously before any fetch (the track list is prefetched), else the panel reports "music blocked".
     The game's own soundtrack is offered too (group "Game soundtrack"): `base/content/music.zip` of the install found
     by `extract_icons.find_game()` holds 24 OGG tracks; they are listed as `game:<entry>` and read out of the zip on
     request (one `zipfile.read` per play, nothing extracted or copied). "Any" prefers the player's own files and falls
     back to the game's when `music/` is empty.
   - **Travellings: three cards** in the column beside the map, in the order of use (`data-under` in the HTML stacks
     them in one column at first layout). A travelling is a *recipe*, not a baked path:
     `{kind: view|chain|line, view?, line?, views?, move, dir, amp, dur, loop, music, vol, tail}`, rebuilt from the
     current state when played (today's vehicles on the line, a view that follows its vehicle at its position now).
     **Camera views** = the subjects: recall one, or its travelling button plays around it with the draft's settings.
     **Workshop** (`#trv-workshop`) = ONE draft (subject + settings; the settings are the browser preferences
     `tf3.travel`) and the **player**: Play / Stop / progress / what is playing live here and nowhere else (the line
     sheet's button only hands the line over and plays). Save keeps the draft in the list. The pencil of a saved
     travelling **loads a copy into the workshop** (name in the head = rename; Play plays the copy; Apply writes it
     back, Cancel drops it) instead of editing in place. **Travellings** (`#travellings`) = the saved list
     (`db/travellings.json`, per savegame key, max 20, `GET/POST /api/travellings`: add / update / rename / delete /
     move): play, pencil, order, delete. A subject that no longer exists reports "no longer exists". The map's dotted
     eye-track preview follows the draft when it is a movement around a view.
     Music: "None", "Game" (a random track of the soundtrack), "Any" (a random own file; shown only when `music/` has
     files), or one own file.
   - **Industry boosters** (`industry_state.boosters`, JSON): computed by the mod like the industry window's
     `IndustryBoosters` card (`gui/main/industry_util.tl`): a cargo booster = a stock-list rule flagged `booster`,
     active while its last apply's interval still runs or when the input piles hold what it needs, factor =
     `rule.boostFactor`; the workers booster = `PERSON_CAPACITY`, active when the workers who came recently
     (`industry_workers.gs` state, `lastVisitors`) reach half the capacity, factor applied = `modifiers.productivity`,
     potential = the construction's `workersBoostFactor` when it is persisted (else unknown: the game draws a seeded
     1.5..2.5 in its own code). Industries tab: chip "+x %" (product of the active factors) or "0/n", card "Boosters"
     with one row per booster.
     `camera_cutscene {file}` is an experiment around `api.gui.mission.playCutscene` (free 6-DOF keyframe files of
     the Advanced Camera Tool); not exposed in the UI yet. Tested on build 40420: a keyframe file shipped in a mod
     plays outside a mission (`tf3_dashboard_export::/dashboard_export/keyframes/<name>.lua`, the game's camera flies
     the keyframes and `isCutscenePlaying()` answers true). A keyframe file is Lua, so `file`
     must be a resource of the game or of an active mod (`<modid>::/path.lua`, `::/path.lua` for the base game); any
     other value (absolute path, `..`, backslash) is refused by the server and by the mod. `playCutscene` only reads
     the game's resource file system anyway: an absolute path is looked up as `::/<path>` and
     fails with "File was not cached in filesystem" (plus a minidump), so a file from the userdata `keyframes` folder
     or a download cannot be played.
   - **Finance journal** (mod 13 / companion 0.6.0, `tf3dash_journal.lua`): the Finances tab shows the game's own
     accounting table, not a reconstruction. Principle: **the past does not need to be measured while playing, it is
     in the savegame**. The engine keeps the complete journal (every booking since the start of the game) and the
     Finances window is a view on it: `api.engine.util.finance.computeFinanceTable(player, ChartConfig)` returns a
     `FinanceData` {`transport` by carrier and journal key, `investment`, `other`, `loan`, `interest`, `loanBorrowing`,
     `loanRepayment`, `total`, `balance`, `header`} with one value per column. The mod exports two tables:
     - *window*: `ChartConfig.new()` untouched (interval 1 461 000 ms = 1 game year + 1 s, count 20) = **exactly the
       columns the game shows** (4 to 20 depending on the age of the game). Verified against the window line by line
       (e.g. "9/87 - 11/87", Rail: -35 579 614 / -7 126 204 / -1 486 321 / -3 612 352 / 110 315 776, total 3 119 332,
       bank 1 180 624 245, all matching the displayed `$-35,6 M` ... `$1,18 B`).
     - *history*: interval = 1 game year (1 460 000 ms), count = years since the start + 2 = every column since the
       start of the game. On a 70-year game: 43 columns from `1920` to `9/89 - 7/90`.
     What the probes taught (10 Oct 2026, all logged with *Debug log* on): `interval` and `count` only **bound the
     span**, the engine picks the columns itself - fine towards today (half-months, months, quarters), coarser further
     back (years, then 4-year blocks), the last column reaching into the future (the period has just begun). Asking for
     one column per month since 1920 is not possible (`interval = 1 month, count = 510` gave 2-month columns at the end
     and weeks in between). So the dashboard never computes a column's bounds from an index: it parses the engine's
     header (`"1920"`, `"1943 - 1946"`, `"9/87 - 11/87"`, `"4/88"`, `"1/3/90 - 16/3/90"`; two-digit years take the
     century of the game year written with the file, `server._journal_bounds`).
     Keys: the enums `JournalEntry.Type / Maintenance / Construction` are integers behind userdata without names
     (`pairs` gives nothing, `tostring` an address); `FinanceData:unfoldKey(k)` returns the three as a 1-based table.
     The mod exports them as `"type/maintenance/construction"` and the dashboard names them (`JOURNAL_LINES` in
     `app.js`), with the mapping established on the game's own figures:
     | key | line of the Finances window | key | line |
     |---|---|---|---|
     | `4/0/6` | Running costs vehicles | `5/2/6` | Income |
     | `4/3/6` | Maintenance vehicles | `7/2/6` | Other (one-off, carrier 3) |
     | `4/1/0` | Upkeep roads (carrier 0) | inv `3/2/6` | Buy vehicles |
     | `4/1/1` | Upkeep tracks (carrier 1) | inv `2/2/0` / `2/2/1` | Construction roads / tracks |
     | `4/1/6` | Upkeep buildings | inv `2/2/6` / `2/2/7` | Construction buildings / other (sales included, sign mixed) |
     | `4/1/7` | Upkeep warehouses (carrier 3) | `total` | the window's "Income" summary line (= net result) |
     Carriers: 0 road, 1 rail, 2 tram, 3 other, 4 air, 5 water (`api.type.enum.Carrier` order). The labels in
     `i18n.js` are the game's own strings (`base/strings/<lang>/LC_MESSAGES/base.mo`: "Running Costs Vehicles",
     "Maintenance Vehicles", "Upkeep Tracks", "Loan Transactions", "Bank Account"...), so the dashboard says what the
     game says in every language.
     Cost: both tables computed natively, **2-12 ms together on a 70-year game**, file 70-80 KB written in 8-9 ms,
     once per game month (the month index of `game_time_ms` changed) or when the game clock went backwards (savegame
     reloaded). The collector (`ingest_journal`) replaces the two views in `finance_journal` / `finance_journal_col`
     on every new file (33 ms for 15 000 rows); nothing is ever purged - a whole game is a few thousand rows.
     `/api/journal?view=window|history` returns `{cols: [{col, label, start, end}], lines: {"transport/1/5/2/6": [...],
     "investment/3/2/6": [...], "total": [...], "balance": [...], ...}}` (start / end in game months since year 0).
     The tab: the table with the game's grouping (carriers unfold on click, investments, the Summary block: Income =
     `total`, Loan transactions = borrowing + repayment + interest, Bank account, Debt), toggle "As in the game" /
     "Whole game"; below, Bank account and Result per period as curves over the whole game on a game-time axis (one
     point per engine column, placed at the start of its period, labelled with the engine's header). Money is printed
     the way the game does (`$-35,6 M`, `$1,18 B`). Not available with a mod older than 13 (the panel stays empty).
   - **Cargo per vehicle** (mod rev 8 / companion 0.3.1): the fast vehicle record carries `cargo` = {cargo id: count
     on board} (from `getNumCargoPerTypeInVehicle`, the same call that gives the total load) and the slow record
     `capacities` = {cargo id: capacity} (from `getVehicleCapacities`). Both are dense arrays over all cargo types in
     the engine, read 1-based by Lua, handled like `getLineCapacityUsages`. Stored as JSON in `vehicle_state.cargo`
     and `vehicle.capacities` (migration columns, NULL from older mods); `/api/vehicles` and `/api/vehicle_history`
     decode them with the cargo names. The Vehicles table shows "Carries" (chips) and the on-board icons with counts
     after the load bar; the text filter matches cargo names.
   - **Horn** (mod rev 8): `horn` command with `vehicle` or `line` (every vehicle of the line) ->
     `api.gui.sound.letVehicleHorn`, GUI thread, nothing changes in the simulation. H on the Vehicles / Lines tab,
     "Horn" button in the vehicle sheet, "Horn (all vehicles)" in the line sheet.
   - **Headquarters on the map** (mod rev 8, Guilherme Seibert Zulian): the mod looks the player's headquarters up
     once (`forEachConstructionWithMetadata("company", ...)`, the construction whose company metadata has
     `headquarters = true`) and exports `company.headquarterId/X/Y`; stored in `company.hq_id/hq_x/hq_y` (migration
     columns), returned by `/api/map` as `headquarters`, drawn as a gold marker with an "HQ" toggle; click = camera.
   - **Detail cards with history** (companion 0.3.1): Industries (`/api/industry_history`: produced / shipped /
     consumed / delivered per cargo, level and yield) and Stations (`/api/station_history`: waiting, capacity,
     overflow, lines calling there — matched on `station_group`, since the mod exports `line_stop.station` as 0)
     join the Towns, Lines and Vehicles cards. Finance tab: network (track / road km, lines, stations) and company
     value (score, assets, debt) over the selected range from the `company` table.
   - **Stops & departures** (line detail): one row per stop with departure mode, min / max stop time, extra wait,
     allowed cargos, terminals; pencil = edit a stop (mode list, seconds fields, cargo chips, "force unload"), "Apply"
     only sends the changed fields, "Apply to all stops" copies mode + waits to the whole line. Line buttons: stop /
     start all vehicles, all to depot (confirmation). Cargo: the chips show the cargos the vehicles can load at the
     stop; click -> window with all cargo types (passengers first), select then OK / Esc / click outside = immediate
     line_set_stop no_load (Cancel = nothing). Terminals (in the editor): one row per terminal of the station with its
     type (passengers / all cargo / specialised class), the loading bonus or malus for the line's cargo (+100 % / -75 %),
     the length, a "too short" warning, the mention "incompatible" for terminals of another transport mode (from the
     line detail, rev 30; "Loading the terminal details…" until it arrives);
     checkbox = vehicles may stop there, star = preferred terminal (at least one terminal must stay checked).
     Lines and Vehicles tabs: vehicle type icon in front of the name and a filter bar by type (several types can be
     combined, cross to clear).
     Deep links: `?tab=lines&line=<id>`; `?tab=vehicles&veh=<id>`.
   - **Settings** (gear top right, a centred two-column dialog, stored in the browser). Sizes as continuous sliders,
     applied live as CSS variables: icons 12-48 px (`--isz`), text 10-20 (`--fs`), table density 1-14 (`--rowpad`),
     space between cards 4-28 (`--gap`), corner radius 0-20 (`--radius`), default chart height 120-400 (`--charth`,
     read by charts.js for charts without a fixed `data-h` and by the layout's first measure), gauge thickness 4-18
     (`--barh`), map markers 12-48 (their own scale, 28 = 1; before 0.7.2 markers followed the icon size). General:
     language, start tab, refresh interval, chart history length, hide Finances, keyboard shortcuts, game clock.
     Panels: arrange / reset and the layout presets, which capture all the sizes. Then the savegames and backups.
   - **Charts** (uPlot): drag = zoom, double-click = reset, click on the legend = hide a series, cursor synchronised
     between the charts of one tab. Time range right of the tabs, one per question the player asks, all in simulation
     time (`game_time_ms`; one financial year = 1460 s whatever the calendar does, a paused game adds nothing):
     **since play** (did my last change pay? - since the game was last set running after a pause or a reload:
     first snapshot after the latest `speed = 0` row whose clock is below the current one), **1 month** (right
     now - the last month played, widened to the last 20 distinct clock values when less was played), **1 year**,
     **5 years**, **all**. Real-minute ranges were dropped in 0.6.1: at speed 1 they duplicated the game ranges,
     paused they were empty, at speed 4 they lied; `?range=5m..1h` and `6gm` still resolve to the nearest game range.
     The older part (per-minute averages, see retention) is hatched and marked "1 min average" in the tooltip.
   - **Time axis and reloads** (companion 0.6.1): the x axis of every history chart is the game's simulation clock
     (`gt`, seconds of `game_time_ms`), like the game's own charts - a pause is a point, not a plateau, and a second
     of simulation is the same width whatever the speed. Ticks read the game month; when the calendar is paused while
     the simulation runs (the date never changes, money and wear do) the axis says "-6 months ... now" instead. The
     tooltip adds the wall-clock time of the sample. The game keeps one history per save: reloading an older savegame
     makes everything played after it vanish. The collector does the same (`_track_reload`): when the simulation clock
     of a new snapshot is below the previous one, every snapshot of that game whose clock is beyond it is deleted
     (children cascade; the minute aggregates by their own clock), the event is logged in `game.reloads`
     (`{at, from_day, to_day, game_time_ms, deleted}`, last 20, shown by the amber date tile) and the console says how
     many snapshots went. The clock is therefore monotonic per game, a game range is one indexed query, and the
     database stays small (a test save with 62 reloads went from 310 MB to 63 MB when the rule was applied once at
     start-up, `PRAGMA user_version 3`, followed by a VACUUM). Dimension rows (vehicles, lines bought in an abandoned
     branch) are not touched: they age out with the usual retention. Snapshots without a clock keep a real-time axis.
   - **Panel layout** (pencil top right, or Settings > Panels): in each tab, drag a panel by its title bar and drop it
     anywhere on the 12-column grid (it snaps to its neighbours, the others make room), pull any edge to resize,
     -/+ buttons and auto height, hide a panel (it comes back through the "Hidden panels" bar), pin a card to Operations.
     Esc or Done to leave. Stored per tab in the browser (localStorage `tf3.layout`); "Reset this tab" / "all tabs".
   - **Layout presets** (bottom bar in arrange mode, and Settings > Layouts): a preset is the whole layout (every tab,
     the pinned cards) plus the display sizes (icons, text, table density), so a layout made for another screen brings
     its sizes along. Two built-ins: *Default* (the shipped layout) and *Vertical screen* (full-width tables with the
     detail below, small cards two by two, smaller sizes; made for a 1080 x 1920 portrait monitor). Built-ins are
     read-only: arranging panels while one is selected saves into *Personal 1*, which always holds the player's current
     arrangement, so trying a built-in never loses anything. "Save as…" keeps the current state under a new name
     (rename / delete on the personal ones). **Copy** puts the preset on the clipboard as JSON (`tf3-layout/1` header);
     **Paste** adds a copied one and applies it (names already taken are numbered). A pasted layout from another version
     survives: unknown panels are dropped, missing ones appended below. Stored in localStorage `tf3.presets`.
   - **Operations** (home page): vital header (date/speed, vehicles by state, overall load, average condition, alerts,
     transported, balance de-emphasised), fleet in service over time (stacked en route / terminal / depot), per-carrier
     table (load, condition, average speed, idle), alerts with age, load & average speed over time, idle / no-line
     vehicles, wear (service first), vehicles stuck en route (zero speed over several samples), most unhappy / busiest
     lines
   - **Lines**: sortable/filterable table (stops, vehicles, headway, load, average load, on board, balance, % unhappy
     pax, % late cargo, cargos); click -> route, capacities per cargo, history (vehicles/on board, quality)
   - **Average load** (`/api/lines`: `avg_load` 0..1, `avg_load_full`): sum(used) / sum(capacity) of `line_capacity`
     over the snapshots of the last 12 months of game time (`GAME_YEAR_MS` before the last snapshot), one snapshot per
     `game_time_ms` (snapshots taken while paused repeat the same values and would weigh more). The game's own Usage
     formula applied over time, as Line Manager Plus does in game - but from the database, so it survives reloads.
     `avg_load_full` = false while the save's history is shorter than 12 months (shown with "~").
   - **Average balance** (`/api/lines?years=N`, N = Settings "Average balance over", 1-20, default 5: `avg_balance`,
     `avg_balance_years`): mean of the line's yearly balance (income - running costs, `_line_finance`) over the last N
     full financial years of game time (1460 s each, `GAME_YEAR_MS`); the current, unfinished year is left out. A line
     or save with fewer full years is averaged over those it has (`avg_balance_years` < N, shown with "~").
   - **Vehicles**: text/carrier/state/wear/problem filter; line, state (no path, stopped), speed, load, condition, idle
     days, cost/year, value, nearest town; click -> sheet + speed/load/condition history
   - **Towns**: res/com/ind capacities (used/total), unhappy, public transport share, traffic, noise, pollution,
     growth; click -> happiness per mode, reachability, cargo needs, most used lines, history.
     Cargo needs show the same "supplied / needed" figures as the game's town window (mod rev 4+,
     `townBuildingSystem.getCargoSupplyAndLimit`), with the warehouse stock/capacity (`getTownStockCargo`) as a
     secondary figure; with an older mod only the warehouse stock is available, which is not what the game shows.
   - **Industries**: level, status (producing, closing, boost, manual, discarding), production rating, inputs/outputs
     per year with max and shipped/delivered; "closing only" checkbox
   - **Stations & depots**: waiting, occupancy, overflow, lines; parked vehicles, approaching, maintenance pool
   - **Served / not served** (towns, industries, stations): a three-way switch in each toolbar, remembered per
     browser (`tf3.served`). Served means your network does something there: a town has a station where a line calls
     (the game's own "stations" count includes the ones nothing stops at, so the table shows `calling/built`), a line
     calls at the station, an industry shipped an output this year (or, with no outputs, received an input).
   - **Map**: towns (size), stations (pax/cargo), industries, line routes, live vehicles (line color, red outline =
     stopped en route), geolocated alerts; filter by line, vehicle names, zoom, pan, hover, recenter. Every marker
     follows the icon-size setting (S/M/L/XL); only the part of a size carried by data (town circle, stock amount)
     grows on its own.
   - **Full-resolution terrain** (mod 14 / companion 0.6.1): the geography grid (256 x 256, heights every 2 cells =
     88 m) gave a soft relief; the game stores the ground tile by tile (`TERRAIN_TILE_HEIGHTMAP`: 65 x 65 integers at
     4 m per 256 m tile, metres = raw x `baseResolution.z` (0.05) + `offsetZ`; tile indices centred, -n/2 .. n/2-1).
     Reading a tile costs nothing (the array is in memory), so after the geography the mod walks the 44 x 44 tiles two
     per frame (~0.2 ms, 22 s for the map) and writes bands of 4 tile rows as `tf3dash_height_<k>.lua`, one string per
     tile: the first raw value then the difference to the previous vertex, zigzag variable-length base-64 digits (5 bits
     per digit, bit 32 = more digits; ~1 character per vertex on smooth ground, 9 MB for 11 files). Rewritten when
     `getTerrainEntityRevisions` changes (the game's own terrain change counter: the player raised or dug ground),
     checked once a minute. The collector (`heightmap.py`, standard library) decodes the bands and writes
     `db\height_<game>.png`, a 16-bit grayscale PNG (2 817 x 2 817, ~10 MB; neighbouring tiles share their edge
     vertices) with a sidecar `.json` (bounds, water level, scale). `/api/heightmap` returns the sidecar and the URL
     `/height/<game>.png?v=<revs>` (cached a day). The dashboard decodes the PNG itself (a canvas would keep only the
     high byte of 16-bit grey), shades it once per style - slope from the 4 m neighbours, west-north-west light,
     altitude ramp above the water level, water below the level refined by the shore masks of the grid (mod 14 samples them at the same 4 m: sub 11 per 44 m cell, the mask a string of base-64 digits since 121 bits exceed a double) - and caches
     the bitmap; the grid relief remains the fallback for older mods. New style **satellite**, the look of the game's
     own map preview: olive meadows, lighter and drier higher up, grey rock where the slope exceeds ~30 %, blue-grey
     water (the game renders its preview in C++, `MapPreviewComp`, which a mod cannot export; [Better Minimap](https://mod.io/g/transportfever3/m/better-minimap) shows
     that component in a window, we rebuild the look from the same heights).
   - **Ruler** (companion 0.5.2 / 0.6.0): two clicks on the map. `/api/distance?ax&ay&bx&by` answers the straight
     distance, the height difference and the distance the game pays (straight + 8 x the climb), then the distance by
     road and by rail over the network of the `geo` table. A real network is many islands (an industry's 4-node access
     road, a depot siding, a town the player only reached by rail: on the reference save the road graph has 25
     components, Agde being one of its own), so both ends are projected on the SAME connected component: the
     component the two ends reach with the least building (approach A + approach B) is routed, as are the candidates
     within 1.5x of that sum, and the shortest total wins (a multi-source Dijkstra per candidate; graphs and
     components cached per geo sequence, `_route_cache["graphs"]`). Up to 0.7.0 each end was projected on whatever
     segment was nearest, which often landed on an island and answered "not linked" for towns the road did join.
     The drawn route is a solid line; the approaches are dashed (= to build). `gap: true` (straight dashed A->B)
     only remains for the degenerate case where no component yields a route. Segment lengths are
     chords (curves are under-estimated by a few %); the travel times use placeholder speeds (50 km/h road, 80 rail)
     until the vehicle catalogue is exported. 4-6 ms per call on a 4 800 segment map.
     Travel times (mod 14): timed with the fastest vehicle the player owns per carrier (ehicle.top_speed, km/h,
     the slowest part of the consist from the model metadata; trams count as road) - what a new line would really
     run at, not a catalogue best case. Without any vehicle of that carrier the panel falls back to 50 / 80 km/h and
     says so.
   - **Cargo layers** (companion 0.6.0): toggles production / demand / stocks. `/api/map_cargo` returns, per industry
     and town, `out` (produced / max per year), `in` (delivered / max consumption), `stock` (amount / capacity) from
     `industry_cargo`, `town_supply` and `town_cargo` of the last snapshot (14 KB, ~45 ms). Rows of cargo icons:
     production above the marker, demand below, stocks to the right; fixed icon size, alpha proportional to the rate,
     stock bubbles grow with the square root of the amount. Hidden below `scale 0.06`. Hovering an industry, a town or a
     vehicle lists the figures (icon + percentage or amount / capacity; a vehicle: what is on board). `/api/map` only
     returns industries present in the last `industry_state` (the `industry` table keeps closed ones forever).
     Deep links: `?tab=map&maplayers=prod,need,stock&mapzoom=<town_id>`.
   - **Finances** (last tab): balance/debt, year result, cumulated transport, company sheet, running costs per carrier

## Text encoding (verified with a Chinese savegame, 9 Oct 2026)

Names travel as raw UTF-8 all the way: `app.saveUserdata` writes them unescaped (no `\ddd`), `luatable.py` reads
UTF-8, SQLite stores TEXT, `server.py` answers `charset=utf-8`. A savegame downloaded from a Chinese player (7 towns
丽水, 青田, 大港头..., 212 stations, 207 vehicles like 飞机1 / 直升机1, lines like 大港头-市区 铁路客运, full-width
punctuation （...）) showed in the dashboard with 0 replacement characters and 0 mojibake, while **the game itself did
not render those names** on a French client: `locale.zip` ships the Noto CJK fonts but the game only loads them for a
CJK UI language, so a Western client shows boxes/blanks for Chinese names. Not our bug, but worth knowing when a
player reports "the dashboard shows names the game does not". Mixed-language names (`青田 双跑道机场 Gare`) come
from the game: auto-named stations use the client's language at the time they were built.
Sorting uses the browser's `localeCompare` without a locale argument: for CJK that means code-point order, acceptable.
Known gap: `luatable._unescape` turns `\ddd` escapes into one `chr()` per byte; the game never writes them for names,
and if it ever did, multi-byte characters would come out as Latin-1 mojibake (fix: collect the bytes, decode UTF-8).

## Schema (summary)

   - **Excel export** (companion 0.13.0, button in the Journal panel header): the finances as a `.xlsx` workbook -
     the journal in both views with every line unfolded (raw amounts, not the game's "`$-35,6 M`": a spreadsheet
     formats them itself; thousands separators are set on the number cells), the company figures and cumulative
     transport over the whole recorded range, and the running cost and value of every vehicle. Written **in the
     browser** by `static/xlsx.js`: Office Open XML is a zip of a few XML files, the zip is stored uncompressed
     (CRC-32 only, a whole game is 1-3 MB), inline strings, a dozen cell styles - dark sheets like the page (the empty area too, through column styles;
     no gridlines), centred header, raised carrier rows, blue-grey totals, banded rows on the long sheets, a number
     format whose sections colour the sign green/red/grey (the legacy palette entries 3, 4, 16 are overridden: a format
     can only point into it) - frozen header row and column, filter arrows on the time series (newest first; the
     journal keeps the game's order and structure), column
     widths from the content - 90 lines, no library, nothing on the server (the data is what the API already serves).
     The file name carries the game date (`tf3-finances-1955-10-20.xlsx`). The sheets are labelled in the page's
     language.
   - **Vehicle catalogue** (mod revision 22, `tf3dash_models.lua`): `api.res.modelRep.getAll()` lists ~4500 resources
     (vehicles, people, cargo piles...); the ones whose metadata has `transportVehicle` are vehicles (325 with the base game).
     Per model: `description.name`, `availability.yearFrom/yearTo` (0 = open), `landVehicle/waterVehicle/airVehicle`
     (top speed, weights, engines with power and tractive effort - ships give `availPower` in W, aircraft `maxThrust` in N),
     `maintenance.lifespan` (game days), `transportVehicle.compartments` (the biggest load configuration of each
     compartment = capacity; its `cargoTypeSet` is resolved to cargo ids with `getAllCargoForCargoTypeSet`, or, when that
     gives nothing, from the set's included/excluded classes against each cargo type's `cargoClasses`), `loadSpeed`, and
     the price from `api.engine.util.getPartPrice` on a fresh `TransportVehiclePart` - the engine's own figure for the
     current year (`cost.price` in the files is -1 = computed). Written once after the first slow cycle and again when
     the game year changes, 40 models per frame. The engine's `placeholders` stand-ins are left out by the server.
   - **Line finances** (mod revision 23): the same calls as the game's line window (`gui/line_vehicle_mgmt/line_react_util.tl`,
     `gui/entity_window/line/line_eow.script.tl`). Per slow cycle, each line's balance over the last 12 months =
     `api.engine.util.finance.calculateBalance({line}, now - getDefaultYearDuration(), now, true)` (income minus running
     costs, `line_state.balance_year`). With the journal (once per game month), `getAccountChart(line, cfg)` with the
     journal's yearly `ChartConfig`: the engine ignores the interval and returns its own columns - quarters ("2/1963"),
     coarser in the far past - as `series[i] = { {x...}, {y...} }`, series 1 = income and 2 = running costs, both
     positive; the column labels come from `api.engine.util.chart.getChartLabel(cfg, x, false)` like the game's axis.
     Stored as given in `line_finance` (replaced each time: the engine keeps the whole account); the server gives
     one point per financial year of game time (`_line_finance`), never regrouped by calendar year (the calendar can be
     slowed or paused while the money goes on). ~4 ms for 54 lines.
- `game`: one row per savegame (key = player entity)
- `snapshot`: one row per export (seq, real time, game date, speed, error count); every fact table points to it
- rule (0.6.1 audit): a column exists because a page shows it. Everything the collector stores is read by a route and
  drawn by the dashboard; what the mod exports and nothing displays is not stored. Columns dropped by the audit
  (`Store.DROPPED`, removed from older databases at start-up, `PRAGMA user_version 4`): positions' `z`, `first_seen`
  / `last_seen` of dimensions other than `game`, `snapshot.tick/update_count/slow_seq`, `finance.bank_balance`,
  `company.oldest_vehicle`, `vehicle_state.doors_open/depot_id`, `line_stop.destroy_*`, `station.construction`,
  `town_state.buildings/congestion_levels/hap_building_*`, `town_supply.v3`, `industry_state.upgrade_progress`,
  `alert.detail`, the fleet/finance aggregates nobody plotted, the unused views.
- facts per snapshot: `finance`, `company`, `alert`, `vehicle_state`, `line_state`, `line_capacity`, `station_state`,
  `town_state`, `town_cargo`, `town_supply` (supplied / needed; land_use 0 = whole town, rows 1/2 only from mod rev 4), `town_top_line`,
  `industry_state`, `industry_cargo`, `depot_state`
- per game, not per snapshot: `geo` (map geography), `line_path` (legs driven), `finance_journal` / `finance_journal_col`
  (the game's finance table, replaced at each monthly write of the mod, never purged), `line_finance` (each line's
  income / running costs per engine column, same rhythm)
- dimensions (current attributes, upsert): `vehicle`, `line`, `line_stop`, `station`, `town`, `industry`, `depot`, `cargo_type`
- views: `v_latest_snapshot`, `v_finance_series`
- versions: `snapshot.schema` on the mod side (1 = initial; 2 = cargo ids of line capacities fixed);
  `PRAGMA user_version` on the database side (1 = fix applied to already stored `line_capacity`). The collector fixes
  on the fly the exports of a mod still on schema 1 (+1 offset: a bus "carried vehicles").

## SQL examples

```sql
-- balance curve
SELECT real_time, year, month, balance, loan FROM v_finance_series ORDER BY snapshot_id;

-- most unhappy lines (latest slow snapshot)
SELECT name, vehicles, pax_bad, pax_total, ROUND(100.0*pax_bad/NULLIF(pax_total,0),1) AS pct_bad
FROM v_line_latest ORDER BY pct_bad DESC;

-- current alerts
SELECT kind, entity_id, type_code, amount FROM v_alert_latest;

-- vehicles idle for a long time
SELECT name, carrier, state, days_in_depot, days_at_terminal FROM v_vehicle_latest
WHERE state IN ('IN_DEPOT','AT_TERMINAL') ORDER BY days_in_depot + days_at_terminal DESC;
```

## Alert codes (type_code)

- `line_problem`: ZERO_OR_ONE_STATION / DOUBLE_STATIONS / INCOMPATIBLE_STATIONS / NO_PATH / BAD_ALTERNATIVE_TERMINAL (game enum, type.d.tl ~L2140)
- `vehicle_problem`: NoPathElectric / NoPathShip / NoPathAircraft / NoPathGeneric / Blocked (~L2158)
- `line_issue`: NowhereToLoad / NowhereToUnload / NoVehicleToLoadCargo / VehicleUseless / LineCargoConfig (~L5716)
- `town_problem`: Disconnected / Overlength. Stored but **not displayed**: `getTownProblems()` flags towns as
  "Disconnected" without saying from what, the game's own UI has no such message, and on a test map it reported two
  towns that were served normally. Query the `alert` table directly if you want to see it.
- `thrown_away_cargo`: `entity_id` is a *stock list* entity, i.e. an industry (`industry.stock_list`), not a line:
  the industry discards cargo it cannot store. The dashboard shows the industry name and links to the Industries tab.
