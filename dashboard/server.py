"""TF3 Dashboard web server: serves the dashboard page and a JSON API over the SQLite database
filled by collector.py. Stdlib only.

    python server.py                 # http://localhost:8765
    python server.py --port 9000 --db D:/path/tf3_dashboard.db
"""
from __future__ import annotations

import argparse
import datetime
import io
import json
import re
import math
import os
import shutil
import sqlite3
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "0.28.0"  # companion version (semver); build_release.py reads this line

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "collector"))
import console  # noqa: E402
import tf3paths  # noqa: E402

DEFAULT_DB = tf3paths.DEFAULT_DB
STATIC = HERE / "static"
# music for the camera travelling: the player drops files in <companion>/music/, the browser plays them (the game
# has no "play this file" API). Served under /music/<name>; listed by /api/music.
MUSIC_DIR = tf3paths.ROOT / "music"
MUSIC_EXT = {".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".m4a": "audio/mp4", ".wav": "audio/wav", ".flac": "audio/flac"}

_local = threading.local()
DB_PATH: Path = DEFAULT_DB
# folder watched by the mod for dashboard -> game commands (same folder as live.lua); resolved in main()
CMD_DIR: Path | None = None
CMD_DIR_FIXED = False          # True when --cmd-dir / config.json / env pins the folder
_cmd_dir_checked = [0.0]
CMD_DISABLED = False
_cmd_lock = threading.Lock()
# Requests are answered only when the Host header names this server. Without this check a page whose domain is made
# to resolve to 127.0.0.1 (DNS rebinding) could read the whole API and post to it from the player's own browser.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
ALLOWED_HOSTS: set[str] = set(LOCAL_HOSTS)   # + --host when it names one address; filled in main()
SERVER_PORT = tf3paths.DEFAULT_PORT
_cmd_seq = [int(__import__("time").time() * 1000) % 1_000_000_000]

# commands the mod accepts (mirror of COMMANDS in dashboard_export.script.lua) -> required args
ALLOWED_CMDS = {
    "set_speed": ("speed",), "set_calendar_speed": ("factor",), "pause": (), "toggle_pause": (), "ping": (),
    "focus_entity": ("entity",), "focus_position": ("x", "y"), "follow_entity": ("entity",),
    "set_camera": ("x", "y", "dist"),  # mod rev 7+
    "camera_path": ("points",), "camera_stop": (), "camera_tour": (), "camera_cutscene": ("file",), "follow_view": ("entity",),  # travelling
    "horn": (),  # args.vehicle or args.line
    "select_entity": ("entity",), "open_line_manager": ("line",), "close_windows": (),
    "vehicle_stop": ("vehicle",), "vehicle_start": ("vehicle",), "vehicle_reverse": ("vehicle",),
    "vehicle_depart": ("vehicle",), "vehicle_to_depot": ("vehicle",),
    # lines (departure configuration of stops, whole-line vehicle actions, rename)
    "line_set_stop": ("line", "stop"), "line_set_all_stops": ("line",), "line_set_terminals": ("line", "stop", "main"),
    "line_stop_all": ("line",), "line_start_all": ("line",), "line_all_to_depot": ("line",),
    "rename_entity": ("entity", "name"),
    "set_feature": ("feature", "on"),  # mod rev 25+: switch a part of the export for this game
}


# camera_cutscene: a keyframe file is Lua, so only a resource of the game or of an active mod ("<modid>::/path.lua")
# is passed on, never a file path. The mod applies the same rule (cutsceneFile in dashboard_export.script.lua); this
# copy only gives a clear error before anything is written.
CUTSCENE_RESOURCE = re.compile(r"[A-Za-z0-9_-]*::/[A-Za-z0-9_\-/.]+\.lua")


def cutscene_file(f) -> str:
    if not isinstance(f, str) or not f or len(f) > 200:
        raise ValueError("missing argument: file")
    if ".." in f or "\\" in f or not CUTSCENE_RESOURCE.fullmatch(f):
        raise ValueError("camera_cutscene: file must be a resource path, <modid>::/path.lua")
    return f


def lua_literal(v) -> str:
    if v is None:
        return "nil"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    if isinstance(v, dict):
        return "{ " + ", ".join(f"[{lua_literal(k)}] = {lua_literal(x)}" for k, x in v.items()) + " }"
    if isinstance(v, (list, tuple)):
        return "{ " + ", ".join(lua_literal(x) for x in v) + " }"
    raise TypeError(type(v))


def cmd_dir() -> Path | None:
    """Folder the mod polls for commands: the one given with --cmd-dir, else the folder of the most recent live file
    (re-resolved at most every 10 s: mod rev 27 writes to heightmaps, revs 9-26 to towns_industries, rev 8 to dashboard_export, and the
    player may update the mod while the server runs)."""
    global CMD_DIR
    if CMD_DIR_FIXED:
        return CMD_DIR
    now = time.time()
    if CMD_DIR is None or now - _cmd_dir_checked[0] > 10:
        _cmd_dir_checked[0] = now
        found = tf3paths.export_dir()
        if found is not None:
            CMD_DIR = found
    return CMD_DIR


def write_command(cmd: str, args: dict) -> dict:
    """Write cmd.lua for the mod. Returns {"id", "cmd"} or raises ValueError."""
    if CMD_DISABLED:
        raise ValueError("commands disabled (--no-cmd)")
    d = cmd_dir()
    if d is None:
        raise ValueError("Transport Fever 3 userdata folder not found (start the game with the mod once, or set export_dir in config.json)")
    if cmd not in ALLOWED_CMDS:
        raise ValueError(f"unknown command: {cmd}")
    for k in ALLOWED_CMDS[cmd]:
        if k not in args:
            raise ValueError(f"missing argument: {k}")
    if cmd == "camera_cutscene":
        cutscene_file(args["file"])
    clean = {}
    # the camera commands carry a ground track: up to a few thousand points / indices (a line along its rails);
    # everything else stays small
    big = 4000 if cmd in ("camera_tour", "camera_path") else 64
    for k, v in args.items():
        if isinstance(v, (int, float, bool)) or v is None:
            clean[k] = v
        elif isinstance(v, str) and len(v) < 200:
            clean[k] = v
        elif isinstance(v, list) and len(v) <= big and all(isinstance(x, (int, float)) for x in v):
            clean[k] = v
        elif isinstance(v, dict) and len(v) <= 8 and all(isinstance(x, (int, float)) and isinstance(kk, str) for kk, x in v.items()):
            clean[k] = v  # e.g. main = {station, terminal}
        elif isinstance(v, list) and len(v) <= big and all(isinstance(x, dict) and len(x) <= 8 and all(isinstance(y, (int, float, bool)) and isinstance(kk, str) for kk, y in x.items()) for x in v):
            clean[k] = v  # e.g. alternatives = [{station, terminal}, ...], route = [{x, y}, ...]
        else:
            console.say(f"command {cmd}: argument {k} dropped (unsupported shape or too big)", "warn")
    with _cmd_lock:
        _cmd_seq[0] += 1
        cid = _cmd_seq[0]
        body = "function data()\nreturn " + lua_literal({"id": cid, "cmd": cmd, "args": clean}) + "\nend\n"
        d.mkdir(parents=True, exist_ok=True)
        target = tf3paths.file_in(d, "cmd")
        tmp = target.with_suffix(".tmp")
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(target)  # atomic rename: the mod never sees a half-written file
    return {"id": cid, "cmd": cmd}


_activity_seq = [0]


INTERVALS = {"interval_fast": (1, 2, 5, 10), "interval_slow": (10, 30, 60, 120)}
FEATS = ("feat_slow", "feat_vehicles", "feat_geo", "feat_heightmap", "feat_line_paths", "feat_catalogue", "feat_journal", "feat_overlength")


def write_activity(line=None, quiet=False, town=None, features=None, refresh=False) -> dict:
    """Write activity.lua: a hint that the player is interacting with the dashboard. The mod uses it to do its heavy
    work (slow cycle, big file writes) right now, while the player looks at the second screen. Not a command: it is
    sent whatever 'Permit game control' says, and the mod only changes *when* it works, never what it does."""
    d = cmd_dir()
    if d is None:
        raise ValueError("Transport Fever 3 userdata folder not found")
    with _cmd_lock:
        _activity_seq[0] += 1
        aid = _activity_seq[0]
        hint = {"id": aid, "t": time.time()}
        if isinstance(line, int) and not isinstance(line, bool) and line > 0:
            hint["line"] = line  # the line whose panel is open: the mod collects its detail (terminals, waiting; rev 30)
            if quiet:
                hint["quiet"] = True  # periodic refresh of that detail only: no relaxed budget, no slow cycle restart
        if isinstance(town, int) and not isinstance(town, bool) and town > 0:
            hint["town"] = town  # the town whose panel is open: the mod refreshes its reachability (rev 30)
        # mod rev 33: pause / resume the costly parts, and "Refresh now" (one full collection even when paused).
        # Timing only, never the game: no "Permit game control" needed
        if isinstance(features, dict):
            f = {k: v for k, v in features.items() if k in FEATS and isinstance(v, bool)}
            # mod rev 35: export intervals for this game, one of the choices of the mod settings
            f.update({k: v for k, v in features.items() if v in INTERVALS.get(k, ()) and not isinstance(v, bool)})
            if f:
                hint["features"] = f
        if refresh is True:
            hint["refresh"] = True
        body = "function data()\nreturn " + lua_literal(hint) + "\nend\n"
        d.mkdir(parents=True, exist_ok=True)
        target = tf3paths.file_in(d, "activity")
        tmp = target.with_suffix(".tmp")
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(target)
    return {"id": aid}


def db() -> sqlite3.Connection:
    con = getattr(_local, "con", None)
    if con is None:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
        con.row_factory = sqlite3.Row
        _local.con = con
    return con


def rows(sql: str, args: tuple = ()) -> list[dict]:
    out = []
    for r in db().execute(sql, args):
        d = dict(r)
        for k, v in d.items():
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                d[k] = None
        out.append(d)
    return out


def one(sql: str, args: tuple = ()) -> dict | None:
    r = rows(sql, args)
    return r[0] if r else None


_gone_cols: set[str] = set()


def _alive(table: str, alias: str) -> str:
    """SQL fragment keeping the entities still in the game: `station`, `industry` and `depot` rows are never deleted
    (the history keeps their name), the collector stamps `gone` when the mod stops exporting them (bulldozed, closed
    and removed). A database the new collector has not opened yet (dashboard started on an old copy) has no such
    column: filter nothing then, never fail. Only a positive answer is cached, the collector may add the column later."""
    if table not in _gone_cols:
        if "gone" not in {r["name"] for r in rows(f"PRAGMA table_info({table})")}:
            return ""
        _gone_cols.add(table)
    return f" AND {alias}.gone IS NULL"


def _not_wh(alias: str) -> str:
    """SQL fragment leaving warehouses out of an `industry` query: mod rev 29+ exports them in the industries section
    (is_warehouse = 1) so stations can name them and show their piles, but they are not industries (no level,
    production, rules). A database without the column (older collector) holds no warehouse: filter nothing."""
    if "industry.is_warehouse" not in _gone_cols:
        if "is_warehouse" not in {r["name"] for r in rows("PRAGMA table_info(industry)")}:
            return ""
        _gone_cols.add("industry.is_warehouse")
    return f" AND {alias}.is_warehouse IS NULL"


# ---------------------------------------------------------------- API
# savegame name for the top bar. The game does not give it to mods, so it is found in the save/ folder next to the
# export folder, in two ways:
# 1. sure: a background thread looks for the current game's town names inside the .sav files (zstd-compressed; the
#    names are stored as plain UTF-8, generated per map). The newest file that holds them is this game's save.
#    About 1 s per file, so it never runs in a request: each file is read once and the answer kept until it changes
#    (in practice one new file per autosave or save).
# 2. guess, until the scan has an answer (or when it cannot run: no zstd, no save yet): the game names its autosaves
#    "autosave_<save name>_<game date>.sav"; the latest one not after the current game date (and close to it) belongs
#    to this game. Else the most recently written manual ("<name>.sav") or recovery save
#    ("crash_<name>_<real date>_<time>.sav").
# a second autosave on the same game day gets "_2", "_3"... after the date
_AUTOSAVE_RE = re.compile(r"^autosave_(.+)_(\d{4})-(\d{2})-(\d{2})(?:_\d+)?\.sav$")
_CRASHSAVE_RE = re.compile(r"^crash_(.+)_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\d+)?\.sav$")
_save_name_cache: dict = {"at": 0.0, "dir": None, "files": [], "latest": None}


def _save_display_name(fname: str) -> str:
    m = _AUTOSAVE_RE.match(fname) or _CRASHSAVE_RE.match(fname)
    return m.group(1) if m else fname[:-4]


def _save_dir() -> Path | None:
    c = _save_name_cache
    if time.time() - c["at"] > 30:  # the folder listing is cheap, but the overview is polled every few seconds
        c["at"] = time.time()
        try:
            exp = tf3paths.export_dir()
        except Exception:
            exp = None
        d = exp.parent / "save" if exp else None
        c["dir"] = d if d and d.is_dir() else None
        files, latest = [], None
        if c["dir"]:
            try:
                for f in c["dir"].iterdir():
                    if not f.name.endswith(".sav"):
                        continue
                    m = _AUTOSAVE_RE.match(f.name)
                    if m:
                        files.append((m.group(1), (int(m.group(2)), int(m.group(3)), int(m.group(4)))))
                        continue
                    try:
                        mt = f.stat().st_mtime
                    except OSError:
                        continue
                    if latest is None or mt > latest[1]:
                        latest = (_save_display_name(f.name), mt)
            except OSError:
                files, latest = [], None
        c["files"], c["latest"] = files, latest[0] if latest else None
    return c["dir"]


def _guess_save_name(snap: dict) -> str | None:
    """Way 2 above: from the autosaves' game dates, else the last manual or recovery save (None: no save at all)."""
    if not _save_dir():
        return None
    try:
        now = (int(snap["year"]), int(snap["month"]), int(snap["day"]))
    except (KeyError, TypeError, ValueError):
        return _save_name_cache["latest"]
    best = None
    for name, d in _save_name_cache["files"]:
        if d <= now and (best is None or d > best[1]):
            best = (name, d)
    # an autosave more than two game years old is from another save (or this one is older than any autosave)
    if not best or (now[0] - best[1][0]) * 12 + (now[1] - best[1][1]) > 24:
        return _save_name_cache["latest"]
    return best[0]


def _zstd_reader(path: Path):
    """A binary stream of the decompressed .sav, and a close function; None when no zstd is available (Python
    3.14+ has it built in, as the Windows release's bundled Python; older ones use the zstd command if installed)."""
    try:
        from compression import zstd as _z  # Python 3.14+
        f = _z.open(path, "rb")
        return f, f.close
    except ImportError:
        pass
    exe = shutil.which("zstd")
    if not exe:
        return None
    import subprocess
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW: no console flashing up
    p = subprocess.Popen([exe, "-dc", "--", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kw)

    def close():
        try:
            p.kill()
        except OSError:
            pass
        p.wait()
    return p.stdout, close


class _SaveMatcher:
    """Way 1 above. want() hands over the current game's town names; the thread scans newest-first and stops at the
    first file holding enough of them. Results are kept per (file, size, mtime) for the current names."""
    CHUNK = 4 << 20
    PER_FILE_S = 60  # a damaged or huge file never blocks the queue for long

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.names: tuple = ()
        self.need = 0
        self.seen: dict = {}  # (path, size, mtime_ns) -> True / False (holds the names)
        self.answer: str | None = None
        self.thread: threading.Thread | None = None
        self.available = True

    def want(self, names: tuple) -> str | None:
        with self.lock:
            if names != self.names:
                self.names, self.seen, self.answer = names, {}, None
                # a few distinctive names: all of them for a map of one or two towns, else at least 3
                self.need = len(names) if len(names) <= 2 else 3
                self.wake.set()
            if self.thread is None and names and self.available:
                self.thread = threading.Thread(target=self._run, name="save-matcher", daemon=True)
                self.thread.start()
            return self.answer

    def _run(self) -> None:
        while True:
            try:
                self._pass()
            except Exception as e:  # never let the thread die: the guess keeps working meanwhile
                console.say(f"savegame name scan: {e}", "warn")
            self.wake.wait(30)
            self.wake.clear()

    def _pass(self) -> None:
        with self.lock:
            names, need = self.names, self.need
        d = _save_dir()
        if not names or not d:
            return
        try:
            files = sorted((f for f in d.iterdir() if f.name.endswith(".sav")), key=lambda f: f.stat().st_mtime, reverse=True)
        except OSError:
            return
        for f in files:
            try:
                st = f.stat()
            except OSError:
                continue
            key = (str(f), st.st_size, st.st_mtime_ns)
            with self.lock:
                if names != self.names:
                    return  # the game changed meanwhile: start over on the next wake
                known = self.seen.get(key)
            if known is None:
                if time.time() - st.st_mtime < 5:
                    continue  # the game may still be writing it
                known = self._holds(f, names, need)
                if known is None:  # no zstd at all: stay on the guess, do not retry
                    self.available = False
                    return
                with self.lock:
                    if names != self.names:
                        return
                    self.seen[key] = known
                time.sleep(0.2)  # leave the CPU to the game between two files
            if known:
                with self.lock:
                    if names == self.names:
                        self.answer = _save_display_name(f.name)
                return
        with self.lock:
            if names == self.names:
                self.answer = None  # not saved yet (a new map): the guess answers

    def _holds(self, path: Path, names: tuple, need: int) -> bool | None:
        try:
            r = _zstd_reader(path)
        except Exception:
            # cannot be opened (locked by the game or an antivirus, permissions): not this game for now. Cached as
            # such, so the pass goes on to older files; a later write changes size/mtime and the file is read again
            return False
        if r is None:
            return None
        stream, close = r
        pats = [n.encode("utf-8") for n in names]
        keep = max(len(p) for p in pats) - 1
        found: set = set()
        tail = b""
        t0 = time.time()
        try:
            while time.time() - t0 < self.PER_FILE_S:
                chunk = stream.read(self.CHUNK)
                if not chunk:
                    break
                buf = tail + chunk
                for p in pats:
                    if p not in found and p in buf:
                        found.add(p)
                if len(found) >= need:
                    return True
                tail = buf[-keep:] if keep > 0 else b""
        except Exception:
            return False  # unreadable / not zstd: simply not this game
        finally:
            close()
        return False


_save_matcher = _SaveMatcher()


def _save_name(gid: int, snap: dict) -> str | None:
    """Name of the savegame shown: the scan's answer when it has one, the guess otherwise."""
    try:
        towns = rows("SELECT name FROM town WHERE game_id=? AND name IS NOT NULL", (gid,))
    except sqlite3.Error:
        towns = []
    # the longest names are the most distinctive (short ones could appear inside other text by chance)
    names = sorted({str(t["name"]) for t in towns if t["name"] and len(str(t["name"])) >= 4}, key=lambda n: (-len(n), n))[:6]
    sure = _save_matcher.want(tuple(names)) if _save_dir() else None
    return sure or _guess_save_name(snap)


def api_overview(q: dict) -> dict:
    # no database file yet (the collector creates it at the first snapshot) or no snapshot: the page shows the
    # checklist instead of the dashboard. Must not raise: a 503 here hid the checklist behind "server unreachable"
    if not DB_PATH.exists():
        return {"empty": True, "version": VERSION}
    try:
        live = _live_state()
        gid = _gid()
        snap = one("SELECT * FROM snapshot WHERE game_id=? ORDER BY snapshot_id DESC LIMIT 1", (gid,)) if gid >= 0 else None
    except sqlite3.Error:
        snap = None
    if not snap:
        return {"empty": True, "version": VERSION}
    sid = snap["snapshot_id"]
    # offline: the pages show the last known situation of a save; the figures are for thinking, not for acting
    offline = not live["fresh"] or gid != live["latest_gid"]
    fin = one("SELECT * FROM finance WHERE snapshot_id=?", (sid,)) or {}
    comp = one("SELECT c.* FROM company c JOIN snapshot s USING(snapshot_id) WHERE s.game_id=? ORDER BY snapshot_id DESC LIMIT 1", (gid,)) or {}
    prev = one("""SELECT f.balance, s.real_time FROM finance f JOIN snapshot s USING(snapshot_id)
                  WHERE s.game_id=? AND s.snapshot_id < ? ORDER BY s.snapshot_id DESC LIMIT 1 OFFSET 29""", (gid, sid))
    veh = one("""SELECT COUNT(*) n, SUM(vs.state='EN_ROUTE') en_route, SUM(vs.state='AT_TERMINAL') at_terminal,
                 SUM(vs.state='IN_DEPOT') in_depot, SUM(vs.state='GOING_TO_DEPOT') to_depot, SUM(vs.no_path) no_path,
                 SUM(vs.user_stopped) stopped, SUM(vs.load) load, SUM(v.capacity) capacity, AVG(vs.maintenance) maint,
                 SUM(vs.maintenance < 0.5) worn
                 FROM vehicle_state vs JOIN vehicle v ON v.vehicle_id=vs.vehicle_id AND v.game_id=? WHERE vs.snapshot_id=?""", (gid, sid)) or {}
    alerts = rows("SELECT kind, COUNT(*) n FROM alert WHERE snapshot_id=? AND kind<>'town_problem' GROUP BY kind", (sid,))
    errors = rows("SELECT section, error FROM snapshot_error WHERE snapshot_id=?", (sid,))
    game = one("SELECT g.*, (SELECT COUNT(*) FROM snapshot s WHERE s.game_id=g.game_id) snapshots FROM game g WHERE g.game_id=?", (gid,))
    ack = None
    if snap.get("cmd_ack"):
        try:
            ack = json.loads(snap["cmd_ack"])
        except ValueError:
            ack = None
    d = cmd_dir()
    pending = tf3paths.file_in(d, "cmd").exists() if d else False
    camera = None  # None = mod rev 6 (no camera export): the views panel says so
    if snap.get("camera"):
        try:
            camera = json.loads(snap["camera"])
        except ValueError:
            camera = None
    if game and game.get("reloads"):
        try:
            game["reloads"] = json.loads(game["reloads"])
        except ValueError:
            game["reloads"] = []
    return {"snapshot": snap, "finance": fin, "company": comp, "vehicles": veh, "alerts": alerts, "errors": errors,
            "game": game, "balance_prev": prev, "save_name": _save_name(gid, snap), "lang": (game or {}).get("lang"), "units": (game or {}).get("units"), "version": VERSION, "mod_rev": _loaded_mod_rev(), "camera": camera,
            "live": {"fresh": live["fresh"], "age_s": live["age_s"], "offline": offline, "selected": _selected_game["gid"] is not None,
                     "has_other": (one("SELECT COUNT(*) n FROM game") or {}).get("n", 0) > 1},
            "collector_errors": _collector_errors(),
            "features": None if offline else _features(gid),  # mod rev 25+; feat_slow / feat_vehicles rev 33+
            "commands": {"enabled": not CMD_DISABLED, "accepted": 0 if offline else snap.get("accept_commands"), "ack": ack, "pending": pending}}


def _features(gid) -> dict | None:
    """Feature switches of the newest live.lua that carried them (mod rev 25+): {on, param}, None before."""
    try:
        r = one("SELECT features FROM snapshot WHERE game_id=? AND features IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1", (gid,))
        f = json.loads(r["features"]) if r else None
    except (sqlite3.Error, TypeError, ValueError):
        f = None
    return f if isinstance(f, dict) else None


def api_cost(q: dict) -> dict:
    """Cost gauge (mod rev 24+): the mod's time per frame, split by part of the export, from the last reports
    (one per minute in live.lua, stored in snapshot.cost). Averaged over the last ?n reports (default 10)."""
    gid = _gid()
    try:
        n = max(1, min(60, int(q.get("n", ["10"])[0])))
    except (TypeError, ValueError):
        n = 10
    try:
        recs = rows("SELECT s.real_time, s.cost FROM snapshot s WHERE s.game_id=? AND s.cost IS NOT NULL ORDER BY s.snapshot_id DESC LIMIT ?", (gid, n))
    except sqlite3.Error:
        recs = []
    reps = []
    for r in recs:
        try:
            c = json.loads(r["cost"])
        except (TypeError, ValueError):
            continue
        if isinstance(c, dict) and c.get("frames"):
            c["at"] = r["real_time"]
            reps.append(c)
    if not reps:
        return {"reports": 0, "features": _features(gid)}
    # the first minute(s) after a load hold one-off work (first slow cycle at full speed, terrain export): kept
    # apart as the load peak, out of the averages, as soon as there is a regular report to show instead
    warm = [c for c in reps if c.get("warmup")]
    steady = [c for c in reps if not c.get("warmup")]
    load_peak = max((c.get("max_frame_ms") or 0 for c in warm), default=None)
    if steady:
        reps = steady
    frames = sum(c.get("frames") or 0 for c in reps)
    span = sum(c.get("window_s") or 0 for c in reps)
    parts: dict = {}
    for c in reps:
        for p in c.get("parts") or []:
            if not isinstance(p, dict) or not p.get("name"):
                continue
            a = parts.setdefault(p["name"], {"name": p["name"], "ms": 0.0, "n": 0, "max_ms": 0.0})
            a["ms"] += p.get("ms") or 0
            a["n"] += p.get("n") or 0
            a["max_ms"] = max(a["max_ms"], p.get("max_ms") or 0)
    total = sum(c.get("total_ms") or 0 for c in reps)
    out = sorted(parts.values(), key=lambda x: -x["ms"])
    for a in out:
        a["per_frame_ms"] = a["ms"] / frames if frames else None
        a["share"] = a["ms"] / total if total else None
    return {"reports": len(reps), "span_s": span, "frames": frames, "fps": frames / span if span else None,
            "per_frame_ms": total / frames if frames else None, "frame_ms": 1000 * span / frames if frames else None,
            "max_frame_ms": max(c.get("max_frame_ms") or 0 for c in reps), "parts": out,
            "size": reps[0].get("size") or {}, "last_at": reps[0]["at"], "version": VERSION,
            "warmup": not steady, "load_peak_ms": load_peak if steady else None, "features": _features(gid)}


def api_finance(q: dict) -> dict:
    # ?all=1 (the Excel export): every row of the game, neither capped nor thinned
    limit = 10 ** 9 if (q.get("all") or ["0"])[0] == "1" else _limit(q, 600)
    gid = _gid()
    rng = _range(q)
    series = _merged_series(
        gid, rng, limit,
        detail_sql="""SELECT snapshot_id, real_time, game_time_ms, year, month, day,
                      passengers_transported, cargo_transported FROM v_finance_series WHERE game_id=? AND real_time >= ?
                      ORDER BY snapshot_id DESC LIMIT ?""",
        agg_sql="""SELECT bucket, n, game_time_ms, year, month, day, passengers_transported, cargo_transported
                   FROM agg_finance_min WHERE game_id=? AND bucket >= ? ORDER BY bucket""")
    # company figures come with the slow export (one row per ~30 s, kept 14 days): same range as the charts above
    comp = rows("""SELECT s.snapshot_id, s.real_time, s.game_time_ms, s.year, s.month, s.day, c.total_score, c.total_assets, c.debt, c.number_of_lines,
                   c.total_stations, c.track_length_m, c.road_length_m
                   FROM company c JOIN snapshot s USING(snapshot_id) WHERE s.game_id=? AND s.real_time >= ?
                   ORDER BY s.snapshot_id DESC LIMIT ?""", (gid, _since_iso(q), limit))
    comp.reverse()
    _stamp(comp)
    return {"series": series, "company": comp}


_JOURNAL_RE = re.compile(r"^\s*(?:(\d{1,2})/)?(?:(\d{1,2})/)?(\d{2,4})\s*(?:-\s*(?:(\d{1,2})/)?(?:(\d{1,2})/)?(\d{2,4}))?\s*$")


def _journal_bounds(label: str, ref_year: int | None) -> tuple[int, int] | None:
    """Period bounds (start, end) in game months since year 0, from the engine's header. Forms seen: "1920",
    "1943 - 1946", "9/87 - 11/87", "4/88", "1/3/90 - 16/3/90" (day/month/yy), "16/3/90 - 31/3/90".
    Two-digit years take the century of ref_year (the game year when the file was written)."""
    m = _JOURNAL_RE.match(label or "")
    if not m:
        return None
    a1, a2, ay, b1, b2, by = m.groups()

    def year(y: str) -> int:
        v = int(y)
        if len(y) <= 2 and ref_year:
            c = ref_year - ref_year % 100
            v += c
            if v > ref_year + 1:
                v -= 100
        return v

    def part(d, mo, y):
        # "d/m/yy" -> day, month; "m/yy" -> month; "yyyy" -> whole year
        if d is not None and mo is not None:
            return year(y), int(mo), int(d)
        if d is not None:
            return year(y), int(d), None
        return year(y), None, None
    sy, sm, sd = part(a1, a2, ay)
    start = sy * 12 + ((sm or 1) - 1) + (((sd or 1) - 1) / 31)
    if by is None:
        if sm is None:
            end = start + 12
        elif sd is None:
            end = start + 1
        else:
            end = start + 0.5
    else:
        ey, em, ed = part(b1, b2, by)
        if em is None:
            end = ey * 12 + 12
        elif ed is None:
            end = ey * 12 + em  # inclusive month
        else:
            end = ey * 12 + (em - 1) + ((ed - 1) / 31)
    return start, end


def api_journal(q: dict) -> dict:
    """The game's accounting journal. ?view=window (the Finances window's own columns) or history
    (every column since the start of the game). {cols: [{col, label, start, end}], lines: {"transport/1/5/2/6": [...],
    "total": [...], ...}} where start/end are game months since year 0 (year*12 + month-1, fractional days).
    A whole 70-year history is ~45 columns x ~30 lines: one small payload."""
    gid = _gid()
    view = (q.get("view") or ["window"])[0]
    if view not in ("window", "history"):
        view = "window"
    cols = rows("SELECT col, label, game_year FROM finance_journal_col WHERE game_id=? AND view=? ORDER BY col", (gid, view))
    if not cols:
        return {"view": view, "cols": [], "lines": {}}
    n = cols[-1]["col"] + 1
    out_cols = []
    for c in cols:
        b = _journal_bounds(c["label"], c["game_year"])
        out_cols.append({"col": c["col"], "label": c["label"], "start": b[0] if b else None, "end": b[1] if b else None})
    lines: dict[str, list[int]] = {}
    for r in rows("SELECT col, kind, carrier, key, amount FROM finance_journal WHERE game_id=? AND view=?", (gid, view)):
        name = r["kind"] if r["carrier"] < 0 and not r["key"] else (
            f"{r['kind']}/{r['carrier']}/{r['key']}" if r["carrier"] >= 0 else f"{r['kind']}/{r['key']}")
        arr = lines.get(name)
        if arr is None:
            arr = lines[name] = [0] * n
        if 0 <= r["col"] < n:
            arr[r["col"]] = r["amount"]
    return {"view": view, "cols": out_cols, "lines": lines}

def api_models(q: dict) -> dict:
    """The vehicle model catalogue (mod rev 22): every model the game knows with the purchase window's figures,
    priced for `price_year`. ?available=1 keeps only the models purchasable at the latest snapshot's year."""
    gid = _gid()
    sql = "SELECT * FROM vehicle_model WHERE game_id=? AND (category IS NULL OR category <> 'placeholders')"  # the engine's stand-ins
    args: list = [gid]
    y = one("SELECT year FROM snapshot WHERE game_id=? ORDER BY snapshot_id DESC LIMIT 1", (gid,))
    year = y["year"] if y else None
    if (q.get("available") or ["0"])[0] == "1":
        if year is not None:
            sql += " AND (year_from IS NULL OR year_from <= ?) AND (year_to IS NULL OR year_to >= ?)"
            args += [year, year]
    models = rows(sql + " ORDER BY carrier, category, year_from, name", tuple(args))
    for m in models:
        if m.get("capacities"):
            try:
                m["capacities"] = json.loads(m["capacities"])
            except ValueError:
                m["capacities"] = None
    cargo = rows("SELECT cargo_id, name, key FROM cargo_type WHERE game_id=? ORDER BY cargo_id", (gid,))
    return {"models": models, "year": year, "cargo_types": cargo}


def api_alerts(q: dict) -> dict:
    snap = one("SELECT snapshot_id FROM snapshot ORDER BY snapshot_id DESC LIMIT 1")
    if not snap:
        return {"alerts": []}
    sid = snap["snapshot_id"]
    gid = _gid()
    # thrown_away_cargo: the game reports stock lists (= industries, through industry.stock_list), not lines
    # town_problem: api.engine.util.town.getTownProblems() flags towns as "Disconnected" with no further detail and the
    # game's own UI never shows it; it is still stored but not displayed (see docs/DETAILS.md)
    # a warehouse throwing cargo away (mod rev 29+ exports warehouses with is_warehouse = 1): no Industries tab link
    wh_col = "si.is_warehouse" if _not_wh("si") else "NULL"
    al = rows(f"""SELECT a.*, 
                 COALESCE(l.name, v.name, t.name, i.name, si.name, '') AS entity_name,
                 si.industry_id AS industry_id, {wh_col} AS is_warehouse
                 FROM alert a
                 LEFT JOIN line l ON l.game_id=? AND l.line_id=a.entity_id AND a.kind IN ('line_problem','line_issue')
                 LEFT JOIN vehicle v ON v.game_id=? AND v.vehicle_id=a.entity_id AND a.kind IN ('vehicle_problem','blocked_train','no_path_vehicle')
                 LEFT JOIN town t ON t.game_id=? AND t.town_id=a.entity_id AND a.kind='town_problem'
                 LEFT JOIN industry i ON i.game_id=? AND i.industry_id=a.entity_id AND a.kind='closing_industry'
                 LEFT JOIN industry si ON si.game_id=? AND si.stock_list=a.entity_id AND a.kind='thrown_away_cargo'
                 WHERE a.snapshot_id=? AND a.kind<>'town_problem' ORDER BY a.kind, entity_name""", (gid, gid, gid, gid, gid, sid))
    # how long each alert has been present (consecutive snapshots)
    hist = rows("""SELECT kind, entity_id, COUNT(DISTINCT snapshot_id) n, MIN(s.real_time) since
                   FROM alert a JOIN snapshot s USING(snapshot_id)
                   WHERE s.game_id=? AND s.snapshot_id > (SELECT COALESCE(MAX(snapshot_id),0) FROM snapshot WHERE game_id=?) - 300
                   GROUP BY kind, entity_id""", (gid, gid))
    hmap = {(h["kind"], h["entity_id"]): h for h in hist}
    for a in al:
        h = hmap.get((a["kind"], a["entity_id"]))
        a["seen"] = h["n"] if h else 1
        a["since"] = h["since"] if h else None
    return {"alerts": al}


def api_lines(q: dict) -> dict:
    gid = _gid()
    # lines deleted in game stay in `line` (gone = snapshot of disappearance) for the history's names: hidden here.
    # The per-line MAX is scoped to this game's snapshots: the game reuses small entity ids across saves
    lines = rows("""SELECT l.line_id, l.name, l.color_r, l.color_g, l.color_b, l.transport_modes, l.custom_filters, l.reservation_priority, ls.*
                    FROM line l JOIN line_state ls ON ls.line_id=l.line_id
                    WHERE l.game_id=? AND l.gone IS NULL
                      AND ls.snapshot_id=(SELECT MAX(x.snapshot_id) FROM line_state x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id
                                          WHERE x.line_id=l.line_id AND sx.game_id=l.game_id)
                    ORDER BY l.name""", (gid,))
    sid_by_line = {l["line_id"]: l["snapshot_id"] for l in lines}
    # Correlated MAX per line (uses the (snapshot_id, line_id, cargo_id) primary key) instead of
    # "IN (SELECT MAX ... GROUP BY line_id)", which scanned the whole table through a temp b-tree.
    caps = rows("""SELECT lc.line_id, lc.cargo_id, ct.name AS cargo, ct.key AS cargo_key, lc.used, lc.capacity
                   FROM line l JOIN line_capacity lc ON lc.line_id=l.line_id
                        AND lc.snapshot_id=(SELECT MAX(x.snapshot_id) FROM line_capacity x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id
                                            WHERE x.line_id=l.line_id AND sx.game_id=l.game_id)
                   LEFT JOIN cargo_type ct ON ct.game_id=l.game_id AND ct.cargo_id=lc.cargo_id
                   WHERE l.game_id=? AND l.gone IS NULL""", (gid,))
    # speed = average of the vehicles currently en route (a vehicle waiting at a terminal would drag the line to 0)
    veh = rows(f"""SELECT vs.line_id, COUNT(*) n, SUM(vs.load) load, AVG(CASE WHEN vs.state='EN_ROUTE' THEN vs.speed_ms END) speed, SUM(vs.state='EN_ROUTE') en_route,
                         GROUP_CONCAT(DISTINCT v.carrier) carriers, GROUP_CONCAT(DISTINCT v.icon_type) icon_types
                  FROM vehicle_state vs LEFT JOIN vehicle v ON v.game_id=? AND v.vehicle_id=vs.vehicle_id
                  WHERE vs.snapshot_id=(SELECT MAX(x.snapshot_id) FROM vehicle_state x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id={int(gid)}) GROUP BY vs.line_id""", (gid,))
    vmap = {v["line_id"]: v for v in veh}
    stops = rows("""SELECT line_id, stop_index, name, station_group, station, terminal, load_mode, min_wait, max_wait, max_add_wait, waypoints,
                           force_unload, no_load, max_load, terminals, alternatives, waiting, gone, loadable
                    FROM line_stop WHERE game_id=? ORDER BY line_id, stop_index""", (gid,))
    for st in stops:
        loadable = st.get("loadable")
        st["loadable"] = json.loads(loadable) if loadable else None  # None = not known yet (older mod, line never opened)
        for k in ("no_load", "max_load", "terminals", "alternatives", "waiting"):
            try:
                st[k] = json.loads(st[k]) if st.get(k) else []
            except (TypeError, ValueError):
                st[k] = []
    smap: dict[int, list] = {}
    stmap: dict[int, list] = {}
    for s in stops:
        smap.setdefault(s["line_id"], []).append(s["name"])
        stmap.setdefault(s["line_id"], []).append(s)
    cmap: dict[int, list] = {}
    for c in caps:
        if sid_by_line.get(c["line_id"]):
            cmap.setdefault(c["line_id"], []).append(c)
    for l in lines:
        l["live"] = vmap.get(l["line_id"])
        l["stop_names"] = smap.get(l["line_id"], [])
        l["stop_list"] = stmap.get(l["line_id"], [])
        l["capacities"] = cmap.get(l["line_id"], [])
        # a stop whose station was bulldozed (the game shows the line in red): the mod exports the line bare then
        l["broken"] = any(s.get("gone") for s in l["stop_list"])
    # average load over the last 12 months of game time: sum(used) / sum(capacity) over the samples (the game's own
    # "usage" formula, applied over time, as Line Manager Plus does in game). One sample per game time: snapshots taken
    # while the game is paused repeat the same values and would weigh more. `avg_load_full` = the history covers the
    # whole 12 months (else the average is since the first sample of this save).
    last = one("SELECT MAX(game_time_ms) AS t, MIN(game_time_ms) AS t0 FROM snapshot WHERE game_id=?", (gid,))
    if last and last["t"] is not None:
        bound = last["t"] - GAME_YEAR_MS
        avg = rows("""SELECT lc.line_id, SUM(lc.used) AS used, SUM(lc.capacity) AS cap
                      FROM line_capacity lc
                      WHERE lc.snapshot_id IN (SELECT MAX(snapshot_id) FROM snapshot WHERE game_id=? AND game_time_ms > ? GROUP BY game_time_ms)
                      GROUP BY lc.line_id""", (gid, bound))
        amap = {a["line_id"]: a for a in avg}
        full = last["t0"] is not None and last["t0"] <= bound
        for l in lines:
            a = amap.get(l["line_id"])
            l["avg_load"] = round(a["used"] / a["cap"], 4) if a and a["cap"] else None
            l["avg_load_full"] = full
    # average yearly balance over the last `years` (Settings) full financial years (the game's line Balance chart,
    # _line_finance): the current, unfinished year is left out. `avg_balance_years` = years actually averaged (fewer
    # for a younger line or save; the dashboard then marks the value with "~").
    years = _int_param(q, "years", 5, 1, 50)
    if last and last["t"] is not None:
        cur = int(last["t"] // GAME_YEAR_MS)
        fin = _line_finance(gid)
        for l in lines:
            pts = [p["balance"] for p in fin.get(l["line_id"], []) if cur - years <= p["col"] < cur]
            l["avg_balance"] = round(sum(pts) / len(pts)) if pts else None
            l["avg_balance_years"] = len(pts)
    cargo_types = rows("SELECT cargo_id, name, key FROM cargo_type WHERE game_id=? ORDER BY cargo_id", (gid,))
    return {"lines": lines, "cargo_types": cargo_types}


def api_line_history(q: dict) -> dict:
    lid = int(q["id"][0])
    gid = _gid()
    hist = rows("""SELECT s.real_time, s.game_time_ms, s.year, s.month, s.day, ls.vehicles, ls.persons_on_line, ls.pax_bad, ls.pax_total, ls.cargo_bad, ls.cargo_total,
                   ls.max_frequency, ls.throughput, ls.pax_avg_quality, ls.cargo_avg_quality FROM line_state ls JOIN snapshot s USING(snapshot_id)
                   WHERE s.game_id=? AND s.real_time >= ? AND ls.line_id=? ORDER BY s.snapshot_id DESC LIMIT ?""", (gid, _since_iso(q), lid, _limit(q, 300)))
    hist.reverse()
    _stamp(hist)
    # vehicles currently assigned to this line (latest snapshot) with the name of their next stop
    veh = rows(f"""SELECT v.vehicle_id, v.name, v.carrier, v.icon_type, v.model, v.model_key, v.parts, v.capacity, v.purchase_time, v.lifespan, v.purchase_date, vs.state, vs.speed_ms, vs.load, vs.maintenance,
                  vs.stop_index, vs.no_path, vs.user_stopped, vs.days_in_depot, vs.days_at_terminal, st.name AS stop_name
                  FROM vehicle v JOIN vehicle_state vs ON vs.vehicle_id=v.vehicle_id
                  LEFT JOIN line_stop st ON st.game_id=v.game_id AND st.line_id=vs.line_id AND st.stop_index=vs.stop_index+1  -- game stopIndex is 0-based, line_stop is 1-based
                  WHERE v.game_id=? AND vs.line_id=? AND vs.snapshot_id=(SELECT MAX(x.snapshot_id) FROM vehicle_state x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id={int(gid)})
                  ORDER BY vs.stop_index, v.name""", (gid, lid))
    _ages(gid, veh)
    return {"history": hist, "vehicles": veh, "finance": _line_finance(gid, lid)}


def api_line_finance(q: dict) -> dict:
    """Every line's income / running costs per financial year (mod rev 23+), for the Excel export:
    {cols: [{col, label}], lines: [{line_id, name, points: [{col, label, income, cost, balance}]}]}."""
    gid = _gid()
    names = {r["line_id"]: r for r in rows("SELECT line_id, name, gone FROM line WHERE game_id=?", (gid,))}
    out = []
    for lid, pts in _line_finance(gid).items():
        n = names.get(lid) or {}
        if n.get("gone") is not None:
            continue
        out.append({"line_id": lid, "name": n.get("name") or f"#{lid}", "points": pts})
    out.sort(key=lambda r: str(r["name"]).lower())
    cols = sorted({p["col"] for l in out for p in l["points"]})
    labels = _fy_labels(gid)
    return {"cols": [{"col": c, "label": labels.get(c) or str(c + 1)} for c in cols], "lines": out}


def _fy_labels(gid: int) -> dict:
    """Financial year (game time, 1460 s of simulation each; 0 = the first) -> the game's own header for it, from the
    journal history (same ChartConfig as the line charts, so column i is the same year). The line chart's own labels
    (getChartLabel) name the calendar month at which the column starts, one column off from the journal's."""
    try:
        return {r["col"]: r["label"] for r in rows("SELECT col, label FROM finance_journal_col WHERE game_id=? AND view='history'", (gid,))}
    except Exception:
        return {}


def _line_finance(gid: int, lid: int | None = None) -> list | dict:
    """The game's line Balance chart, one point per financial year of game time (mod rev 23+), oldest first:
    [{col, label, income, cost, balance}], col = financial year since the start (0 = first; the chart's x), label = the
    journal's header for that year. Never regrouped by calendar year: the calendar can be slowed or paused while the
    simulation (and the money) goes on, so a calendar year holds anything from 0 to many financial years.
    Series 0 = income, 1 = running costs; costs are returned positive whatever sign the engine uses.
    With lid None: {line_id: [...]} for every line of the game."""
    try:
        pts = rows("SELECT line_id, series, idx, x, label, amount FROM line_finance WHERE game_id=?"
                   + (" AND line_id=?" if lid is not None else "") + " ORDER BY line_id, idx, series",
                   (gid, lid) if lid is not None else (gid,))
    except Exception:  # database older than the table (collector not restarted yet)
        return [] if lid is not None else {}
    by: dict[int, dict[int, dict]] = {}
    for p in pts:
        d = by.setdefault(p["line_id"], {}).setdefault(p["idx"], {"x": p["x"], "label": p["label"], "income": 0, "cost": 0})
        if p["series"] == 0:
            d["income"] = p["amount"]
        elif p["series"] == 1:
            d["cost"] = abs(p["amount"])
    labels = _fy_labels(gid)
    out = {}
    for l, m in by.items():
        out[l] = []
        for _, v in sorted(m.items()):
            if v["x"] is None:
                continue
            c = int(round(v["x"]))
            out[l].append({"col": c, "label": labels.get(c) or v["label"], "income": v["income"], "cost": v["cost"],
                           "balance": v["income"] - v["cost"]})
    return out.get(lid, []) if lid is not None else out


# Fleet history detail: one aggregate row per snapshot over every vehicle. A snapshot's vehicle rows never change
# once written, so each snapshot is summed once and kept here; a refresh only sums the snapshots that arrived since
# (was ~0.6 s of SQL per /api/fleet call, i.e. per refresh of Operations, the whole time the page is open).
_FLEET_SQL = """SELECT s.snapshot_id, s.real_time, s.game_time_ms, s.year, s.month, s.day,
                SUM(vs.state='EN_ROUTE') en_route, SUM(vs.state='AT_TERMINAL') at_terminal, SUM(vs.state='IN_DEPOT') in_depot,
                SUM(vs.load) load, SUM(v.capacity) capacity, AVG(CASE WHEN vs.state='EN_ROUTE' THEN vs.speed_ms END) avg_speed, AVG(vs.maintenance) maint
                FROM vehicle_state vs JOIN snapshot s USING(snapshot_id) JOIN vehicle v ON v.game_id=s.game_id AND v.vehicle_id=vs.vehicle_id
                WHERE s.game_id=? AND s.snapshot_id > ?
                GROUP BY s.snapshot_id ORDER BY s.snapshot_id"""
_fleet_cache: dict = {"gid": None, "rows": {}}
_fleet_lock = threading.Lock()


def _fleet_detail(gid: int) -> list[dict]:
    """Per-snapshot fleet aggregates still in the detail window, oldest first (cached, see _FLEET_SQL)."""
    with _fleet_lock:
        c = _fleet_cache
        if c["gid"] != gid:
            c["gid"], c["rows"] = gid, {}
        have = c["rows"]
        for r in rows(_FLEET_SQL, (gid, max(have) if have else -1)):
            have[r["snapshot_id"]] = r
        # the collector's retention deletes old detail: drop what is gone (cheap, primary key of vehicle_state)
        low = one("SELECT MIN(snapshot_id) m FROM vehicle_state")
        low = low["m"] if low and low["m"] is not None else None
        if low is None:
            have.clear()
        else:
            for k in [k for k in have if k < low]:
                del have[k]
        return [have[k] for k in sorted(have)][-DETAIL_FETCH_CAP:]


def api_fleet(q: dict) -> dict:
    """Fleet overview: counts by carrier/state, fill rate, worn vehicles, idle vehicles, recent history."""
    gid = _gid()
    sid = one("SELECT MAX(x.snapshot_id) sid FROM vehicle_state x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id=?", (gid,))
    sid = sid["sid"] if sid else None
    if sid is None:
        # no per-snapshot detail left (the detail window is 2 h): the current figures are unknown, but the
        # history is in the minute aggregates - give the charts that instead of an empty page
        rng = _range(q)
        hist = _merged_series(gid, rng, _limit(q, 400),
                              detail_sql="SELECT snapshot_id, real_time, game_time_ms FROM snapshot WHERE game_id=? AND real_time >= ? AND 0 LIMIT ?",
                              agg_sql="""SELECT bucket, n, game_time_ms, year, month, day, en_route, at_terminal, in_depot, load, capacity, avg_speed, maint
                                         FROM agg_fleet_min WHERE game_id=? AND bucket >= ? ORDER BY bucket""")
        if not hist:
            return {"empty": True}
        return {"by_carrier": [], "worn": [], "idle": [], "stuck": [], "history": hist, "capacity": None, "range": rng}
    by_carrier = rows("""SELECT v.carrier, COUNT(*) n, SUM(vs.state='EN_ROUTE') en_route, SUM(vs.state='AT_TERMINAL') at_terminal,
                         SUM(vs.state='IN_DEPOT') in_depot, SUM(vs.state='GOING_TO_DEPOT') to_depot,
                         SUM(vs.load) load, SUM(v.capacity) capacity, AVG(vs.maintenance) maint, SUM(vs.maintenance < 0.5) worn,
                         SUM(vs.no_path) no_path, SUM(vs.user_stopped) stopped, SUM(vs.running_cost) running_cost, SUM(vs.value) value,
                         AVG(CASE WHEN vs.state='EN_ROUTE' THEN vs.speed_ms END) avg_speed,
                         SUM(CASE WHEN vs.state='EN_ROUTE' AND vs.speed_ms < 0.5 THEN 1 ELSE 0 END) stuck
                         FROM vehicle_state vs JOIN vehicle v ON v.vehicle_id=vs.vehicle_id AND v.game_id=?
                         WHERE vs.snapshot_id=? GROUP BY v.carrier ORDER BY n DESC""", (gid, sid))
    worn = rows("""SELECT v.vehicle_id, v.name, v.carrier, v.icon_type, vs.maintenance, vs.value, vs.running_cost, l.name AS line_name
                   FROM vehicle_state vs JOIN vehicle v ON v.vehicle_id=vs.vehicle_id AND v.game_id=?
                   LEFT JOIN line l ON l.game_id=? AND l.line_id=vs.line_id
                   WHERE vs.snapshot_id=? AND vs.maintenance IS NOT NULL ORDER BY vs.maintenance ASC LIMIT 12""", (gid, gid, sid))
    idle = rows("""SELECT v.vehicle_id, v.name, v.carrier, v.icon_type, vs.state, vs.days_in_depot, vs.days_at_terminal, vs.user_stopped, vs.no_path, vs.line_id, l.name AS line_name
                   FROM vehicle_state vs JOIN vehicle v ON v.vehicle_id=vs.vehicle_id AND v.game_id=?
                   LEFT JOIN line l ON l.game_id=? AND l.line_id=vs.line_id
                   WHERE vs.snapshot_id=? AND (vs.days_in_depot > 2 OR vs.no_path = 1 OR vs.user_stopped = 1 OR vs.line_id IS NULL OR vs.line_id <= 0)
                   ORDER BY vs.no_path DESC, vs.days_in_depot DESC LIMIT 200""", (gid, gid, sid))
    # (days at a stop are not a reason to watch: a vehicle waiting for a full load is doing its job; a vehicle
    # blocked on the track is EN_ROUTE at speed zero, that is the "stuck" list below)
    # stuck: EN_ROUTE but speed ~0 for the last N snapshots
    stuck = rows("""SELECT v.vehicle_id, v.name, v.carrier, v.icon_type, l.name AS line_name, COUNT(*) n, MAX(vs.x) x, MAX(vs.y) y
                    FROM vehicle_state vs JOIN vehicle v ON v.vehicle_id=vs.vehicle_id AND v.game_id=?
                    LEFT JOIN line l ON l.game_id=? AND l.line_id=vs.line_id
                    WHERE vs.snapshot_id > ? - 15 AND vs.state='EN_ROUTE' AND vs.speed_ms < 0.3
                    GROUP BY v.vehicle_id HAVING n >= 10 ORDER BY n DESC LIMIT 15""", (gid, gid, sid))
    rng = _range(q)
    hist = _merged_series(
        gid, rng, _limit(q, 400),
        detail_sql="""SELECT s.snapshot_id, s.real_time, s.game_time_ms, s.year, s.month, s.day,
                      SUM(vs.state='EN_ROUTE') en_route, SUM(vs.state='AT_TERMINAL') at_terminal, SUM(vs.state='IN_DEPOT') in_depot,
                      SUM(vs.load) load, SUM(v.capacity) capacity, AVG(CASE WHEN vs.state='EN_ROUTE' THEN vs.speed_ms END) avg_speed, AVG(vs.maintenance) maint
                      FROM vehicle_state vs JOIN snapshot s USING(snapshot_id) JOIN vehicle v ON v.game_id=s.game_id AND v.vehicle_id=vs.vehicle_id
                      WHERE s.game_id=? AND s.real_time >= ?
                      GROUP BY s.snapshot_id ORDER BY s.snapshot_id DESC LIMIT ?""",
        agg_sql="""SELECT bucket, n, game_time_ms, year, month, day, en_route, at_terminal, in_depot, load, capacity, avg_speed, maint
                   FROM agg_fleet_min WHERE game_id=? AND bucket >= ? ORDER BY bucket""",
        detail=_fleet_detail(gid))
    caps = rows("""SELECT SUM(v.capacity) capacity FROM vehicle_state vs JOIN vehicle v ON v.vehicle_id=vs.vehicle_id AND v.game_id=? WHERE vs.snapshot_id=?""", (gid, sid))
    return {"by_carrier": by_carrier, "worn": worn, "idle": idle, "stuck": stuck, "history": hist, "capacity": caps[0]["capacity"] if caps else None, "range": rng}


def api_vehicle_history(q: dict) -> dict:
    vid = int(q["id"][0])
    gid = _gid()
    rng = _range(q)
    hist = _merged_series(
        gid, rng, _limit(q, 300),
        detail_sql="""SELECT s.real_time, s.game_time_ms, s.year, s.month, s.day, vs.state, vs.speed_ms, vs.load, vs.maintenance, vs.line_id, vs.stop_index
                      FROM vehicle_state vs JOIN snapshot s USING(snapshot_id) WHERE s.game_id=? AND s.real_time >= ? AND vs.vehicle_id=?
                      ORDER BY s.snapshot_id DESC LIMIT ?""",
        agg_sql="""SELECT bucket, n, game_time_ms, year, month, day, state, speed_ms, load, maintenance, line_id, stop_index
                   FROM agg_vehicle_min WHERE game_id=? AND bucket >= ? AND vehicle_id=? ORDER BY bucket""",
        extra=(vid,))
    v = one("SELECT v.*, vs.cargo, l.name AS line_name FROM vehicle v LEFT JOIN vehicle_state vs ON vs.vehicle_id=v.vehicle_id AND vs.snapshot_id=(SELECT MAX(snapshot_id) FROM vehicle_state x WHERE x.vehicle_id=v.vehicle_id) LEFT JOIN line l ON l.game_id=v.game_id AND l.line_id=vs.line_id WHERE v.game_id=? AND v.vehicle_id=?", (gid, vid))
    if v:
        _cargo_on_board(gid, [v])
    return {"vehicle": v, "history": hist}


def _cargo_on_board(gid: int, rows_: list[dict]) -> None:
    """Mod rev 8+ JSON columns {"<cargo id>": number} -> lists [{cargo_id, n, cargo, cargo_key}] sorted by n:
    vehicle_state.cargo = what is on board now, vehicle.capacities = what the vehicle can carry."""
    names = {c["cargo_id"]: c for c in rows("SELECT cargo_id, name, key FROM cargo_type WHERE game_id=?", (gid,))}
    for r in rows_:
        for col in ("cargo", "capacities"):
            if col not in r:
                continue
            raw = r.get(col)
            out = []
            if isinstance(raw, str) and raw:
                try:
                    for k, n in json.loads(raw).items():
                        ct = names.get(int(k), {})
                        out.append({"cargo_id": int(k), "n": n, "cargo": ct.get("name"), "cargo_key": ct.get("key")})
                except (ValueError, TypeError):
                    pass
            r[col] = sorted(out, key=lambda c: -c["n"])


def api_vehicles(q: dict) -> dict:
    gid = _gid()
    veh = rows(f"""SELECT v.vehicle_id, v.name, v.carrier, v.capacity, v.capacities, v.icon_type, v.model, v.model_key, v.parts, v.purchase_time, v.lifespan, v.purchase_date, vs.*, l.name AS line_name, t.name AS town_name
                  FROM vehicle v JOIN vehicle_state vs ON vs.vehicle_id=v.vehicle_id
                  LEFT JOIN line l ON l.game_id=v.game_id AND l.line_id=vs.line_id
                  LEFT JOIN town t ON t.game_id=v.game_id AND t.town_id=vs.closest_town
                  WHERE v.game_id=? AND vs.snapshot_id=(SELECT MAX(x.snapshot_id) FROM vehicle_state x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id={int(gid)})
                  ORDER BY v.carrier, l.name, v.name""", (gid,))
    _cargo_on_board(gid, veh)
    _ages(gid, veh)
    return {"vehicles": veh}


def _ages(gid: int, veh: list) -> None:
    """age in calendar months, as the Age column of the game's line window: today's date minus the purchase date
    (mod rev 35+). Game time cannot be used: it runs faster than the calendar when the calendar speed is lowered.
    lifespan is game time at the default calendar speed (1 year = 365.25 days of 4000 ms, the game's getLifespan: 29220000 = 20 years) -> months."""
    last = one("SELECT year, month, day FROM snapshot WHERE game_id=? ORDER BY snapshot_id DESC LIMIT 1", (gid,))
    for v in veh:
        v["age"] = None
        pd, ls = v.pop("purchase_date", None), v.get("lifespan")
        v["lifespan"] = ls / 1461000 * 12 if ls else None
        if not (pd and last and last["year"]):
            continue
        y, m, d = (int(x) for x in pd.split("-"))
        months = (last["year"] - y) * 12 + (last["month"] - m) - (1 if last["day"] < d else 0)
        v["age"] = max(0, months)


def api_towns(q: dict) -> dict:
    gid = _gid()
    towns = rows("""SELECT t.town_id, t.name, t.x, t.y, ts.* FROM town t JOIN town_state ts ON ts.town_id=t.town_id
                    WHERE t.game_id=? AND ts.snapshot_id=(SELECT MAX(snapshot_id) FROM town_state x WHERE x.town_id=t.town_id)
                    ORDER BY (COALESCE(ts.cap_res,0)+COALESCE(ts.cap_com,0)+COALESCE(ts.cap_ind,0)) DESC""", (gid,))
    cargo = rows(f"""SELECT tc.town_id, tc.cargo_id, ct.name AS cargo, ct.key AS cargo_key, tc.stock, tc.capacity
                    FROM town_cargo tc LEFT JOIN cargo_type ct ON ct.game_id=? AND ct.cargo_id=tc.cargo_id
                    WHERE tc.snapshot_id=(SELECT MAX(x.snapshot_id) FROM town_cargo x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id={int(gid)})""", (gid,))
    cmap: dict[int, list] = {}
    for c in cargo:
        cmap.setdefault(c["town_id"], []).append(c)
    # "supplied / needed" of the town window (mod schema 3+), whole town only (land_use 0); per land use stays in the DB
    supply = rows(f"""SELECT town_id, cargo_id, v1, v2 FROM town_supply
                     WHERE land_use=0 AND snapshot_id=(SELECT MAX(x.snapshot_id) FROM town_supply x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id={int(gid)})""")
    smap: dict[tuple, dict] = {(s["town_id"], s["cargo_id"]): s for s in supply}
    for c in cargo:
        s = smap.get((c["town_id"], c["cargo_id"]))
        c["supplied"] = s["v1"] if s else None
        c["needed"] = s["v2"] if s else None
    top = rows(f"""SELECT tl.town_id, tl.line_id, l.name, tl.resident_unhappy, tl.resident_total, tl.nonresident_unhappy, tl.nonresident_total
                  FROM town_top_line tl LEFT JOIN line l ON l.game_id=? AND l.line_id=tl.line_id
                  WHERE tl.snapshot_id=(SELECT MAX(x.snapshot_id) FROM town_top_line x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id={int(gid)})""", (gid,))
    tmap: dict[int, list] = {}
    for t in top:
        tmap.setdefault(t["town_id"], []).append(t)
    # the headquarters is exported as a position only (no town id): flag the town whose centre is nearest to it
    hq = one("""SELECT c.hq_x AS x, c.hq_y AS y FROM company c JOIN snapshot s USING(snapshot_id)
                WHERE s.game_id=? AND c.hq_x IS NOT NULL ORDER BY s.snapshot_id DESC LIMIT 1""", (gid,))
    hq_town = None
    if hq:
        near = [t for t in towns if t.get("x") is not None and t.get("y") is not None]
        if near:
            hq_town = min(near, key=lambda t: (t["x"] - hq["x"]) ** 2 + (t["y"] - hq["y"]) ** 2)["town_id"]
    # stations in the town where at least one line calls: the game's own "stations" figure counts every station
    # built, including the ones nothing stops at, so it cannot say whether the town is served
    served = rows(f"""SELECT s.town_id, COUNT(*) AS n FROM station s JOIN station_state ss ON ss.station_id=s.station_id
                     WHERE s.game_id={int(gid)}{_alive("station", "s")} AND ss.lines>0 AND ss.snapshot_id=(SELECT MAX(x.snapshot_id) FROM station_state x WHERE x.station_id=s.station_id)
                     GROUP BY s.town_id""")
    served_map = {s["town_id"]: s["n"] for s in served}
    for t in towns:
        t["cargo"] = cmap.get(t["town_id"], [])
        t["top_lines"] = tmap.get(t["town_id"], [])
        t["has_hq"] = t["town_id"] == hq_town
        t["stations_served"] = served_map.get(t["town_id"], 0)
    return {"towns": towns}


def api_town_history(q: dict) -> dict:
    tid = int(q["id"][0])
    gid = _gid()
    hist = rows("""SELECT s.real_time, s.game_time_ms, s.year, s.month, s.day, ts.cap_res, ts.cap_com, ts.cap_ind, ts.used_res, ts.used_com, ts.used_ind,
                   ts.hap_inside_unhappy, ts.hap_inside_total, ts.line_usage, ts.noise_db, ts.traffic_speed
                   FROM town_state ts JOIN snapshot s USING(snapshot_id) WHERE s.game_id=? AND s.real_time >= ? AND ts.town_id=? ORDER BY s.snapshot_id DESC LIMIT ?""", (gid, _since_iso(q), tid, _limit(q, 300)))
    hist.reverse()
    _stamp(hist)
    return {"history": hist}


def api_industries(q: dict) -> dict:
    gid = _gid()
    inds = rows(f"""SELECT i.industry_id, i.name, i.construction, i.max_level, i.x, i.y, st.* FROM industry i
                   JOIN industry_state st ON st.industry_id=i.industry_id
                   WHERE i.game_id=?{_alive("industry", "i")}{_not_wh("i")} AND st.snapshot_id=(SELECT MAX(snapshot_id) FROM industry_state x WHERE x.industry_id=i.industry_id)
                   ORDER BY i.name""", (gid,))
    cargo = rows(f"""SELECT ic.*, ct.name AS cargo, ct.key AS cargo_key FROM industry_cargo ic LEFT JOIN cargo_type ct ON ct.game_id=? AND ct.cargo_id=ic.cargo_id
                    WHERE ic.snapshot_id=(SELECT MAX(x.snapshot_id) FROM industry_cargo x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id={int(gid)})""", (gid,))
    cmap: dict[int, list] = {}
    for c in cargo:
        cmap.setdefault(c["industry_id"], []).append(c)
    names = {c["cargo_id"]: (c["name"], c["key"]) for c in rows("SELECT cargo_id, name, key FROM cargo_type WHERE game_id=?", (gid,))}
    for i in inds:
        i["cargo"] = cmap.get(i["industry_id"], [])
        # boosters (JSON from the mod): name the cargo each cargo booster needs
        try:
            bl = json.loads(i.get("boosters") or "null")
        except ValueError:
            bl = None
        if isinstance(bl, list):
            for bo in bl:
                for n in bo.get("needs") or []:
                    nm = names.get(n.get("cargo_type"))
                    if nm:
                        n["cargo"], n["cargo_key"] = nm
        i["boosters"] = bl
    return {"industries": inds}


def api_industry_history(q: dict) -> dict:
    """State and per-cargo yearly figures of one industry over the range (slow export, one row per ~30 s)."""
    iid = int(q["id"][0])
    gid = _gid()
    since, limit = _since_iso(q), _limit(q, 300)
    hist = rows("""SELECT s.snapshot_id, s.real_time, s.game_time_ms, s.year, s.month, s.day, st.level, st.production_rating, st.producing, st.thrown_away, st.closure_time
                   FROM industry_state st JOIN snapshot s USING(snapshot_id)
                   WHERE s.game_id=? AND s.real_time >= ? AND st.industry_id=? ORDER BY s.snapshot_id DESC LIMIT ?""", (gid, since, iid, limit))
    hist.reverse()
    _stamp(hist)
    if not hist:
        return {"history": [], "cargo": []}
    # cargo rows only for the snapshots kept above (same window, same thinning-free limit)
    cargo = rows("""SELECT ic.snapshot_id, ic.cargo_id, ic.direction, ic.produced_year, ic.max_prod_year, ic.shipped_year,
                           ic.consumed_year, ic.max_cons_year, ic.delivered_year, ct.name AS cargo, ct.key AS cargo_key
                    FROM industry_cargo ic LEFT JOIN cargo_type ct ON ct.game_id=? AND ct.cargo_id=ic.cargo_id
                    WHERE ic.industry_id=? AND ic.snapshot_id BETWEEN ? AND ? ORDER BY ic.snapshot_id""",
                 (gid, iid, hist[0]["snapshot_id"], hist[-1]["snapshot_id"]))
    return {"history": hist, "cargo": cargo}


def api_stations(q: dict) -> dict:
    gid = _gid()
    # station.catch is added by the collector's migration (0.7.1): a database the collector has not opened yet
    # (dashboard started on an old copy, offline planning) has no such column; read NULL then, never fail
    has_catch = "catch" in {r["name"] for r in rows("PRAGMA table_info(station)")}
    st = rows(f"""SELECT s.station_id, s.name, s.is_cargo, s.is_pax, s.station_group, s.x, s.y, {"s.catch" if has_catch else "NULL AS catch"}, t.name AS town_name, ss.*
                 FROM station s JOIN station_state ss ON ss.station_id=s.station_id
                 LEFT JOIN town t ON t.game_id=s.game_id AND t.town_id=s.town_id
                 WHERE s.game_id=?{_alive("station", "s")} AND ss.snapshot_id=(SELECT MAX(snapshot_id) FROM station_state x WHERE x.station_id=s.station_id)
                 ORDER BY ss.used DESC""", (gid,))
    # catchables (mod rev 16+): the stock lists in reach of each station, resolved to the industries we know and their
    # output piles at the latest industry snapshot = what the station can load (freight never waits at a station in TF3).
    # Warehouses (mod rev 29+) are exported in the industries section (is_warehouse = 1), their storage piles count as
    # "out"; an entry carries kind industry / warehouse (no kind = an older mod, which only listed industries).
    # Stock lists we do not know are kept with their id only.
    piles: dict = {}
    wh_col = "i.is_warehouse" if _not_wh("i") else "NULL"
    by_sl = {r["stock_list"]: r for r in rows(f"SELECT i.industry_id, i.stock_list, i.name, {wh_col} AS is_warehouse FROM industry i WHERE i.game_id=? AND i.stock_list IS NOT NULL", (gid,))}
    sid = one("SELECT MAX(x.snapshot_id) sid FROM industry_cargo x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id=?", (gid,))
    if sid and sid["sid"]:
        for r in rows("""SELECT ic.industry_id, ic.cargo_id, ic.stock, ic.capacity FROM industry_cargo ic
                         WHERE ic.snapshot_id=? AND ic.direction='out' AND ic.capacity IS NOT NULL ORDER BY ic.cargo_id""", (sid["sid"],)):
            piles.setdefault(r["industry_id"], []).append({"cargo": r["cargo_id"], "amount": r["stock"] or 0, "capacity": r["capacity"]})
    for s in st:
        # what waits, per cargo: [{cargo_type, cargo, total, bad}] (mod rev 15+); None when the mod does not say
        try:
            s["waiting"] = json.loads(s["waiting"]) if s.get("waiting") else None
        except (TypeError, ValueError):
            s["waiting"] = None
        try:
            catch = json.loads(s["catch"]) if s.get("catch") else None
        except (TypeError, ValueError):
            catch = None
        if catch is None:
            s["catch"] = None
            continue
        out = []
        for c in catch:
            ind = by_sl.get(c.get("stock_list"))
            kind = "warehouse" if c.get("kind") == "warehouse" or (ind and ind["is_warehouse"]) else "industry"
            out.append({"stock_list": c.get("stock_list"), "industry_id": ind["industry_id"] if ind else None, "kind": kind,
                        "name": ind["name"] if ind else None, "stock": piles.get(ind["industry_id"], []) if ind else []})
        s["catch"] = out
    cargo_types = rows("SELECT cargo_id, name, key FROM cargo_type WHERE game_id=? ORDER BY cargo_id", (gid,))
    return {"stations": st, "cargo_types": cargo_types}


def api_station_history(q: dict) -> dict:
    """Waiting items, overflow and capacity of one station over the range, plus the lines calling there."""
    sid = int(q["id"][0])
    gid = _gid()
    hist = rows("""SELECT s.real_time, s.game_time_ms, s.year, s.month, s.day, ss.used, ss.overflow, ss.pool_capacity, ss.terminal_capacity, ss.lines
                   FROM station_state ss JOIN snapshot s USING(snapshot_id)
                   WHERE s.game_id=? AND s.real_time >= ? AND ss.station_id=? ORDER BY s.snapshot_id DESC LIMIT ?""", (gid, _since_iso(q), sid, _limit(q, 300)))
    hist.reverse()
    _stamp(hist)
    # lines calling at this station: a line stop references the station *group* (line_stop.station is not
    # resolved by the mod, it is 0), so match on the group the station belongs to
    lines = rows("""SELECT DISTINCT l.line_id, l.name, l.color_r, l.color_g, l.color_b, l.transport_modes
                    FROM station st JOIN line_stop ls ON ls.game_id=st.game_id AND ls.station_group=st.station_group
                    JOIN line l ON l.game_id=ls.game_id AND l.line_id=ls.line_id AND l.gone IS NULL
                    WHERE st.game_id=? AND st.station_id=? ORDER BY l.name""", (gid, sid))
    return {"history": hist, "lines": lines}


def api_depots(q: dict) -> dict:
    gid = _gid()
    d = rows(f"""SELECT d.depot_id, d.name, d.carrier, ds.* FROM depot d JOIN depot_state ds ON ds.depot_id=d.depot_id
                WHERE d.game_id=?{_alive("depot", "d")} AND ds.snapshot_id=(SELECT MAX(snapshot_id) FROM depot_state x WHERE x.depot_id=d.depot_id)""", (gid,))
    return {"depots": d}


def api_map(q: dict) -> dict:
    gid = _gid()
    sid = one("SELECT MAX(x.snapshot_id) sid FROM vehicle_state x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id=?", (gid,))
    sid = sid["sid"] if sid else None
    veh = rows("""SELECT v.vehicle_id, v.name, v.carrier, v.icon_type, v.model_key, vs.x, vs.y, vs.speed_ms, vs.state, vs.line_id, vs.stop_index, vs.load, v.capacity, vs.cargo,
                  l.color_r, l.color_g, l.color_b, l.name AS line_name
                  FROM vehicle_state vs JOIN vehicle v ON v.vehicle_id=vs.vehicle_id AND v.game_id=?
                  LEFT JOIN line l ON l.game_id=? AND l.line_id=vs.line_id
                  WHERE vs.snapshot_id=? AND vs.x IS NOT NULL""", (gid, gid, sid)) if sid else []
    # what is on board, by cargo key: {"grain": 205, "fertilizer": 11}
    ckeys = {str(r["cargo_id"]): r["key"] for r in rows("SELECT cargo_id, key FROM cargo_type WHERE game_id=?", (gid,))}
    for v in veh:
        try:
            raw = json.loads(v.pop("cargo") or "{}")
        except (TypeError, ValueError):
            raw = {}
        v["cargo"] = {ckeys.get(k, k): n for k, n in raw.items() if n}
    towns = rows("""SELECT t.town_id, t.name, t.x, t.y, ts.cap_res+ts.cap_com+ts.cap_ind AS size FROM town t
                    LEFT JOIN town_state ts ON ts.town_id=t.town_id AND ts.snapshot_id=(SELECT MAX(snapshot_id) FROM town_state x WHERE x.town_id=t.town_id)
                    WHERE t.game_id=? AND t.x IS NOT NULL""", (gid,))
    # stations, industries and depots that left the game (bulldozed, closed and removed) keep their row for the
    # history; the collector stamps them `gone`, the map only draws the living ones
    st = rows(f"SELECT station_id, name, x, y, is_cargo, is_pax FROM station s WHERE game_id=?{_alive('station', 's')} AND x IS NOT NULL", (gid,))
    # industries: also only those of the latest state, for a database filled before `gone` existed (every entity ever
    # seen under this game key, closed or from earlier saves, would litter the map with ghosts)
    ind = rows(f"""SELECT i.industry_id, i.name, i.x, i.y FROM industry i
                  WHERE i.game_id=?{_alive("industry", "i")}{_not_wh("i")} AND i.x IS NOT NULL AND (NOT EXISTS (SELECT 1 FROM industry_state) OR i.industry_id IN
                        (SELECT industry_id FROM industry_state WHERE snapshot_id=(SELECT MAX(x.snapshot_id) FROM industry_state x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id={int(gid)})))""", (gid,))
    dep = rows(f"""SELECT d.depot_id, d.name, d.carrier, d.x, d.y, ds.vehicles, ds.incoming FROM depot d
                  LEFT JOIN depot_state ds ON ds.depot_id=d.depot_id AND ds.snapshot_id=(SELECT MAX(snapshot_id) FROM depot_state x WHERE x.depot_id=d.depot_id)
                  WHERE d.game_id=?{_alive("depot", "d")} AND d.x IS NOT NULL""", (gid,))
    hq = one("""SELECT c.hq_id AS id, c.hq_x AS x, c.hq_y AS y FROM company c JOIN snapshot s USING(snapshot_id)
                WHERE s.game_id=? AND c.hq_x IS NOT NULL ORDER BY s.snapshot_id DESC LIMIT 1""", (gid,))
    # alerts with position
    al = rows(f"SELECT kind, entity_id, x, y FROM alert WHERE snapshot_id=(SELECT MAX(snapshot_id) FROM snapshot WHERE game_id={int(gid)}) AND x IS NOT NULL")
    # line paths: stops -> station group -> station position (first station of the group with coordinates).
    # Stops at an industry (fishing zone, oil platform, mine, sawmill...) have no station row: the game's industry
    # stations are not player stations and the mod does not export them; the stop carries the industry's name, so
    # the industry's position stands in (ships, trucks and buses serving an industry would otherwise have no route).
    paths = rows("""SELECT ls.line_id, ls.stop_index, l.name, l.color_r, l.color_g, l.color_b,
                           COALESCE(s1.x, s2.x, i.x) AS x, COALESCE(s1.y, s2.y, i.y) AS y
                    FROM line_stop ls
                    JOIN line l ON l.game_id=ls.game_id AND l.line_id=ls.line_id AND l.gone IS NULL
                    LEFT JOIN station s1 ON s1.game_id=ls.game_id AND s1.station_id=ls.station_group
                    LEFT JOIN station s2 ON s2.game_id=ls.game_id AND s2.station_group=ls.station_group
                        AND s2.station_id=(SELECT MIN(station_id) FROM station x WHERE x.game_id=ls.game_id AND x.station_group=ls.station_group AND x.x IS NOT NULL)
                    LEFT JOIN industry i ON i.game_id=ls.game_id AND i.x IS NOT NULL AND s1.x IS NULL AND s2.x IS NULL
                        AND i.industry_id=(SELECT MIN(industry_id) FROM industry y WHERE y.game_id=ls.game_id AND y.name=ls.name AND y.x IS NOT NULL)
                    WHERE ls.game_id=? ORDER BY ls.line_id, ls.stop_index""", (gid,))
    lines: dict[int, dict] = {}
    for p in paths:
        d = lines.setdefault(p["line_id"], {"line_id": p["line_id"], "name": p["name"], "color_r": p["color_r"], "color_g": p["color_g"], "color_b": p["color_b"], "points": []})
        if p["x"] is not None:
            d["points"].append([p["x"], p["y"]])
    # the sample's clocks: the dashboard moves the vehicles between two samples by game time elapsed per real
    # second (0 while paused, 1, 2, 4 at the game's speeds), so it needs both stamps of the snapshot it draws
    snap = one("SELECT game_time_ms, speed, real_time, received_at FROM snapshot WHERE snapshot_id=?", (sid,)) if sid else None
    return {"vehicles": veh, "towns": towns, "stations": st, "industries": ind, "depots": dep, "headquarters": hq, "alerts": al, "lines": list(lines.values()), "snap": snap}


def api_map_cargo(q: dict) -> dict:
    """Cargo layers of the map, per owner (town or industry), from the latest slow snapshot:
      out   : what the owner produces     [{cargo, key, rate}]            rate = produced / max production per year
      in    : what the owner needs        [{cargo, key, rate}]            rate = delivered (or supplied) / need per year
      stock : what is lying there now     [{cargo, key, amount, capacity}] towns and industry piles
    One query per table, ~200 rows, a few ms."""
    gid = _gid()
    keys = {r["cargo_id"]: r["key"] for r in rows("SELECT cargo_id, key FROM cargo_type WHERE game_id=?", (gid,))}
    out: dict = {"towns": {}, "industries": {}}
    def owner(kind, oid):
        return out[kind].setdefault(str(oid), {"out": [], "in": [], "stock": []})
    sid = one("SELECT MAX(x.snapshot_id) sid FROM industry_cargo x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id=?", (gid,))
    if sid and sid["sid"]:
        for r in rows(f"""SELECT ic.industry_id, ic.cargo_id, ic.direction, ic.produced_year, ic.max_prod_year, ic.consumed_year, ic.max_cons_year, ic.delivered_year, ic.stock, ic.capacity
                         FROM industry_cargo ic JOIN industry i ON i.game_id=? AND i.industry_id=ic.industry_id AND i.x IS NOT NULL{_not_wh("i")}
                         WHERE ic.snapshot_id=?""", (gid, sid["sid"])):
            o = owner("industries", r["industry_id"])
            has_rule = any(r[k] is not None for k in ("produced_year", "max_prod_year", "consumed_year", "max_cons_year", "delivered_year"))
            if r["direction"] == "out":
                mx = r["max_prod_year"] or 0
                if has_rule:
                    o["out"].append({"cargo": r["cargo_id"], "key": keys.get(r["cargo_id"]), "rate": (r["produced_year"] or 0) / mx if mx else None})
            else:
                mx = r["max_cons_year"] or 0
                if has_rule:
                    o["in"].append({"cargo": r["cargo_id"], "key": keys.get(r["cargo_id"]), "rate": (r["delivered_year"] or 0) / mx if mx else None})
            if r["capacity"] is not None:  # the pile; output piles first so what is for sale reads first
                item = {"cargo": r["cargo_id"], "key": keys.get(r["cargo_id"]), "amount": r["stock"] or 0, "capacity": r["capacity"], "direction": r["direction"]}
                (o["stock"].insert(0, item) if r["direction"] == "out" else o["stock"].append(item))
    sid = one("SELECT MAX(x.snapshot_id) sid FROM town_supply x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id=?", (gid,))
    if sid and sid["sid"]:
        for r in rows("""SELECT ts.town_id, ts.cargo_id, SUM(ts.v1) AS supplied, SUM(ts.v2) AS needed FROM town_supply ts
                         JOIN town t ON t.game_id=? AND t.town_id=ts.town_id AND t.x IS NOT NULL
                         WHERE ts.snapshot_id=? GROUP BY ts.town_id, ts.cargo_id""", (gid, sid["sid"])):
            need = r["needed"] or 0
            owner("towns", r["town_id"])["in"].append({"cargo": r["cargo_id"], "key": keys.get(r["cargo_id"]), "rate": (r["supplied"] or 0) / need if need else None})
    sid = one("SELECT MAX(x.snapshot_id) sid FROM town_cargo x JOIN snapshot sx ON sx.snapshot_id=x.snapshot_id WHERE sx.game_id=?", (gid,))
    if sid and sid["sid"]:
        for r in rows("""SELECT tc.town_id, tc.cargo_id, tc.stock, tc.capacity FROM town_cargo tc
                         JOIN town t ON t.game_id=? AND t.town_id=tc.town_id AND t.x IS NOT NULL WHERE tc.snapshot_id=?""", (gid, sid["sid"])):
            owner("towns", r["town_id"])["stock"].append({"cargo": r["cargo_id"], "key": keys.get(r["cargo_id"]), "amount": r["stock"] or 0, "capacity": r["capacity"]})
    return out


def api_heightmap(q: dict) -> dict:
    """Full-resolution terrain: the sidecar of db/height_<game>.png written by the collector, plus the
    URL of the picture. `available: false` until the mod has exported the map once."""
    gid = _gid()
    side = DB_PATH.parent / f"height_{gid}.json"
    if not side.is_file():
        return {"available": False}
    meta = json.loads(side.read_text(encoding="utf-8"))
    # cache key = the picture file itself (mtime + size), so a regenerated PNG is fetched even when the terrain
    # revision signature did not change
    try:
        st = (DB_PATH.parent / f"height_{gid}.png").stat()
        v = f"{int(st.st_mtime)}-{st.st_size}"
    except OSError:
        return {"available": False}
    # the sidecar describes which rows of the picture are real: when the two files disagree (a partial being
    # replaced right now - the collector writes the PNG first, then the JSON), the picture's byte size tells
    if meta.get("bytes") not in (None, st.st_size):
        return {"available": False}
    meta.update({"available": True, "game_id": gid, "url": f"/height/{gid}.png?v={v}-{meta.get('bands_done', 'x')}"})
    return meta


def api_geo(q: dict) -> dict:
    """Map geography: bounds, water contours, street/track network for the current game. The browser
    passes the geo_seq it already has; when nothing changed only {geo_seq} comes back (the full payload is a few
    hundred KB, the map tab asks on every refresh)."""
    gid = _gid()
    try:
        row = one("SELECT geo_seq, received_at, data FROM geo WHERE game_id=?", (gid,))
    except sqlite3.OperationalError:  # collector older than 0.5.0 never created the table
        row = None
    if not row:
        return {"geo_seq": None, "available": False}
    have, game = q.get("have", [None])[0], q.get("game", [None])[0]
    if have is not None and str(row["geo_seq"]) == str(have) and str(gid) == str(game):
        return {"geo_seq": row["geo_seq"], "game_id": gid, "available": True, "unchanged": True}
    data = json.loads(row["data"])
    data.update({"available": True, "game_id": gid, "received_at": row["received_at"]})
    return data


# ---------------------------------------------------------------- predicted line routes
# Until a vehicle has driven a leg (mod rev 11 reports the real MOVE_PATH edges), the route of a line is predicted on
# the exported geography: shortest path over the street edges for buses / trucks / trams, over the track edges for
# trains, over the water cells of the land/water grid for ships (so they hug the coast instead of crossing land),
# straight for aircraft. Pure Python, cached per (game, geo_seq, line stops); a 5 000-edge network takes ~50 ms per leg.
import heapq

_route_cache: dict = {"key": None, "graphs": {}, "lines": {}}


def _geo_graph(edges: list, kind_test) -> dict:
    """Undirected graph over the geo edges whose kind passes kind_test: nodes = rounded endpoints (5 m snap)."""
    def key(x, y):
        return (int(round(x / 5.0)), int(round(y / 5.0)))
    adj: dict = {}
    pos: dict = {}
    for e in edges:
        if len(e) < 5 or not kind_test(e[4]):
            continue
        a, b = key(e[0], e[1]), key(e[2], e[3])
        if a == b:
            continue
        pos.setdefault(a, (e[0], e[1])); pos.setdefault(b, (e[2], e[3]))
        d = math.hypot(e[2] - e[0], e[3] - e[1])
        adj.setdefault(a, []).append((b, d, e)); adj.setdefault(b, []).append((a, d, e))
    kept = [e for e in edges if len(e) >= 5 and kind_test(e[4])]
    # connected components, once per geography: the ruler projects both ends on the SAME component. A real network
    # has many islands (an industry's access road of 4 nodes, a depot siding, a town the player only reached by
    # rail); projecting each end on whatever segment is nearest often lands on an island and says "not connected"
    # while the main network runs 50 m further.
    comp: dict = {}
    cid = 0
    for n in adj:
        if n in comp:
            continue
        cid += 1
        stack = [n]; comp[n] = cid
        while stack:
            u = stack.pop()
            for v, _, _ in adj[u]:
                if v not in comp:
                    comp[v] = cid; stack.append(v)
    by_comp: dict = {}
    for e in kept:
        c = comp.get(key(e[0], e[1]))
        if c is not None:
            by_comp.setdefault(c, []).append(e)
    return {"adj": adj, "pos": pos, "nodes": list(pos.keys()), "edges": kept, "comp": comp, "by_comp": by_comp}


def _nearest_node(gr: dict, x: float, y: float, limit: float = 400.0):
    best, bd = None, limit * limit
    for n, (px, py) in gr["pos"].items():
        d = (px - x) ** 2 + (py - y) ** 2
        if d < bd:
            best, bd = n, d
    return best


def _dijkstra(gr: dict, a, b) -> list | None:
    """Returns the list of edge records from a to b, or None."""
    if a is None or b is None or a == b:
        return None
    dist = {a: 0.0}; prev = {}; pq = [(0.0, a)]
    pos = gr["pos"]; bx, by = pos[b]
    while pq:
        d, n = heapq.heappop(pq)
        if n == b:
            break
        if d > dist.get(n, 1e18):
            continue
        for m, w, e in gr["adj"].get(n, ()):
            nd = d + w
            if nd < dist.get(m, 1e18):
                dist[m] = nd; prev[m] = (n, e); heapq.heappush(pq, (nd, m))
    if b not in prev:
        return None
    out = []; n = b
    while n != a:
        p, e = prev[n]; out.append(e); n = p
    out.reverse()
    return out


def _geo_graphs(gid: int, geo_seq, geo: dict) -> dict:
    """The road and rail graphs of the current geography, built once per (game, geo_seq) and shared by the predicted
    routes and the ruler (building both takes ~30 ms on 5 000 edges)."""
    key = (gid, geo_seq)
    if _route_cache.get("graph_key") != key:
        edges = geo.get("edges") or []
        # kind bit 8 (mod rev 21+): scenery track inside an industry, no train runs there - not part of the rail graph
        _route_cache["graphs"] = {"road": _geo_graph(edges, lambda k: (k & 1) == 0), "rail": _geo_graph(edges, lambda k: (k & 9) == 1)}
        _route_cache["graph_key"] = key
    return _route_cache["graphs"]


def api_distance(q: dict) -> dict:
    """Ruler helper: shortest distance over the existing network between two map points, by road and by rail.
    ?ax=&ay=&bx=&by= (world metres). Each end is projected on the nearest segment of that network, whatever the
    distance; the answer gives the two approach walks and the network length ({mode}_parts) and the polyline. A mode
    is never null once the network has a segment: when the two ends are not connected by it the proposal is to build
    straight from A to B ({mode}_gap true, one dashed leg, no network part). Lengths are sums of
    straight segments (curves are slightly under-measured). Read only, nothing is sent to the game."""
    gid = _gid()
    try:
        pt = [float(q.get(k, ["nan"])[0]) for k in ("ax", "ay", "bx", "by")]
    except ValueError:
        return {"error": "ax, ay, bx, by required"}
    if any(math.isnan(v) for v in pt):
        return {"error": "ax, ay, bx, by required"}
    grow = one("SELECT geo_seq, data FROM geo WHERE game_id=?", (gid,))
    if not grow:
        return {"available": False}
    graphs = _geo_graphs(gid, grow["geo_seq"], json.loads(grow["data"]))
    out: dict = {"available": True, "air": math.hypot(pt[2] - pt[0], pt[3] - pt[1])}
    t0 = time.time()
    for mode in ("road", "rail"):
        r = _network_distance(graphs[mode], pt[0], pt[1], pt[2], pt[3])
        out[mode] = r["total"] if r else None
        if r:
            out[mode + "_parts"] = [r["approach_a"], r["network"], r["approach_b"]]
            out[mode + "_points"] = r["points"]  # the way over the existing network
            out[mode + "_legs"] = r["legs"]      # the two straight legs to build, A -> network and network -> B
            out[mode + "_gap"] = r["gap"]        # True when A and B are on separate networks: the second leg bridges them
    # fastest vehicle the player owns per carrier (km/h): the speed the ruler times the trip with. TRAM counts as road.
    for row in rows("""SELECT CASE WHEN carrier='TRAM' THEN 'ROAD' ELSE carrier END AS c, MAX(top_speed) AS v FROM vehicle
                       WHERE game_id=? AND top_speed IS NOT NULL AND carrier IN ('ROAD','TRAM','RAIL') GROUP BY c""", (gid,)):
        out[row["c"].lower() + "_kmh"] = row["v"]
    out["ms"] = int((time.time() - t0) * 1000)
    return out


def _project(edges: list, x: float, y: float):
    """Nearest point of these segments to (x, y): (edge, t in [0, 1], px, py, distance). Scans every segment (a few ms)."""
    best = None
    for e in edges:
        dx, dy = e[2] - e[0], e[3] - e[1]
        l2 = dx * dx + dy * dy
        tt = 0.0 if l2 == 0 else max(0.0, min(1.0, ((x - e[0]) * dx + (y - e[1]) * dy) / l2))
        px, py = e[0] + tt * dx, e[1] + tt * dy
        d = math.hypot(px - x, py - y)
        if best is None or d < best[4]:
            best = (e, tt, px, py, d)
    return best


def _network_distance(gr: dict, ax: float, ay: float, bx: float, by: float) -> dict | None:
    """Shortest way over one network between two arbitrary map points. Both ends are projected on the SAME connected
    component, chosen by the approach walks: the component that A and B reach with the least building (approach A +
    approach B) is the one the ruler routes over. Not the cheapest total: with that, a 4-node access road near the
    middle "wins" against the real network because two straight walks are shorter than the roads. Candidates within
    1.5x the best approach sum are also routed and the shortest total among them is kept (a slightly farther
    network with a direct way beats a nearer one that goes round). The answer is always a real way over some
    component, its approach walks drawn dashed by the dashboard (= to build); the "gap" answer (build straight from
    A to B) is kept only for the degenerate case where no component yields a route."""
    if not gr["edges"]:
        return None
    best_r = None
    cands = []
    for _, edges in gr["by_comp"].items():
        pa, pb = _project(edges, ax, ay), _project(edges, bx, by)
        if pa and pb:
            cands.append((pa[4] + pb[4], edges, pa, pb))
    cands.sort(key=lambda c: c[0])
    air = math.hypot(bx - ax, by - ay)
    for s, edges, pa, pb in cands:
        if best_r is not None and s > cands[0][0] * 1.5:
            break
        r = _component_distance(gr, edges, pa, pb, ax, ay, bx, by)
        if r and (best_r is None or r["total"] < best_r["total"]):
            best_r = r
    if best_r is None:
        # no component holds both ends: the proposal is to build straight from A to B. Flagged "gap" so the
        # dashboard shows the whole thing dashed.
        return {"approach_a": 0.0, "network": 0.0, "approach_b": air, "total": air, "gap": True,
                "points": [], "legs": [[[ax, ay], [bx, by]]]}
    return best_r


def _component_distance(gr: dict, edges: list, pa, pb, ax: float, ay: float, bx: float, by: float) -> dict | None:
    """Shortest way within one connected component, given the two projections (see _project); the search starts
    from both ends of the first segment and may finish at either end of the target segment. None when the search
    fails (should not happen inside one component)."""
    def key(x, y):
        return (int(round(x / 5.0)), int(round(y / 5.0)))
    ea, ta, pax, pay, da = pa
    eb, tb, pbx, pby, db = pb
    la, lb = math.hypot(ea[2] - ea[0], ea[3] - ea[1]), math.hypot(eb[2] - eb[0], eb[3] - eb[1])
    if ea is eb:  # both on the same segment
        net = abs(ta - tb) * la
        return {"approach_a": da, "network": net, "approach_b": db, "total": da + net + db, "gap": False,
                "points": [[pax, pay], [pbx, pby]], "legs": [[[ax, ay], [pax, pay]], [[pbx, pby], [bx, by]]]}
    srcs = {key(ea[0], ea[1]): ta * la, key(ea[2], ea[3]): (1 - ta) * la}
    dsts = {key(eb[0], eb[1]): tb * lb, key(eb[2], eb[3]): (1 - tb) * lb}
    dist = dict(srcs); prev = {}; pq = [(d, n) for n, d in srcs.items()]; heapq.heapify(pq)
    best, best_n = None, None
    while pq:
        d, n = heapq.heappop(pq)
        if d > dist.get(n, 1e18):
            continue
        if n in dsts and (best is None or d + dsts[n] < best):
            best, best_n = d + dsts[n], n
        if best is not None and d >= best:
            break
        for m, w, e in gr["adj"].get(n, ()):
            nd = d + w
            if nd < dist.get(m, 1e18):
                dist[m] = nd; prev[m] = (n, e); heapq.heappush(pq, (nd, m))
    pos = gr["pos"]
    if best is None:
        return None
    nodes = [best_n]; n = best_n
    while n in prev:
        n = prev[n][0]; nodes.append(n)
    nodes.reverse()
    pts = [[pax, pay]] + [[pos[n][0], pos[n][1]] for n in nodes] + [[pbx, pby]]
    return {"approach_a": da, "network": best, "approach_b": db, "total": da + best + db, "gap": False,
            "points": pts, "legs": [[[ax, ay], [pax, pay]], [[pbx, pby], [bx, by]]]}


def _water_route(geo: dict, ax: float, ay: float, bx: float, by: float) -> list | None:
    """A* over the water cells of the land/water grid (8-neighbour); returns a polyline [[x, y], ...] or None."""
    grid, rowsrl, bounds = geo.get("grid"), geo.get("water_rows"), geo.get("bounds")
    if not grid or not rowsrl or not bounds:
        return None
    nx, ny = grid
    cw, ch = (bounds[2] - bounds[0]) / nx, (bounds[3] - bounds[1]) / ny
    water = [bytearray(nx) for _ in range(ny)]
    for r, line in enumerate(rowsrl[:ny]):
        col, on = 0, False
        for n in str(line).split(","):
            n = int(n or 0)
            if on:
                for k in range(col, min(nx, col + n)):
                    water[r][k] = 1
            col += n; on = not on
    def cell(x, y):
        c = min(nx - 1, max(0, int((x - bounds[0]) / cw))); r = min(ny - 1, max(0, int((bounds[3] - y) / ch)))
        return (c, r)
    def centre(c):
        return [bounds[0] + (c[0] + 0.5) * cw, bounds[3] - (c[1] + 0.5) * ch]
    def nearest_water(c, rad=6):
        if water[c[1]][c[0]]:
            return c
        best, bd = None, 1e9
        for dr in range(-rad, rad + 1):
            for dc in range(-rad, rad + 1):
                cc, rr = c[0] + dc, c[1] + dr
                if 0 <= cc < nx and 0 <= rr < ny and water[rr][cc] and dc * dc + dr * dr < bd:
                    best, bd = (cc, rr), dc * dc + dr * dr
        return best
    s, t = nearest_water(cell(ax, ay)), nearest_water(cell(bx, by))
    if s is None or t is None:
        return None
    # cost: 1 per step (1.414 diagonal) + a small penalty next to land so the route keeps a little off the shore
    def shore(c):
        for dc, dr in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            cc, rr = c[0] + dc, c[1] + dr
            if not (0 <= cc < nx and 0 <= rr < ny) or not water[rr][cc]:
                return 0.6
        return 0.0
    h = lambda c: math.hypot(c[0] - t[0], c[1] - t[1])
    g = {s: 0.0}; prev = {}; pq = [(h(s), s)]; seen = set()
    while pq:
        _, c = heapq.heappop(pq)
        if c == t:
            break
        if c in seen:
            continue
        seen.add(c)
        for dc in (-1, 0, 1):
            for dr in (-1, 0, 1):
                if not dc and not dr:
                    continue
                m = (c[0] + dc, c[1] + dr)
                if not (0 <= m[0] < nx and 0 <= m[1] < ny) or not water[m[1]][m[0]]:
                    continue
                if dc and dr and not (water[c[1]][m[0]] and water[m[1]][c[0]]):
                    continue  # no corner cutting through land
                ng = g[c] + (1.4142 if dc and dr else 1.0) + shore(m)
                if ng < g.get(m, 1e18):
                    g[m] = ng; prev[m] = c; heapq.heappush(pq, (ng + h(m), m))
    if t not in prev and t != s:
        return None
    path = [t]; c = t
    while c != s:
        c = prev[c]; path.append(c)
    path.reverse()
    pts = [[ax, ay]] + [centre(c) for c in path[1:-1]] + [[bx, by]]
    # thin collinear-ish points (keep every change of direction)
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        a, b, c = out[-1], pts[i], pts[i + 1]
        if abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])) > 1.0:
            out.append(b)
    out.append(pts[-1])
    return out


def _line_mode(transport_modes) -> str:
    try:
        tm = set(json.loads(transport_modes) if isinstance(transport_modes, str) else (transport_modes or []))
    except (TypeError, ValueError):
        tm = set()
    if tm & {7, 8}:
        return "rail"
    if tm & {10, 12}:
        return "water"
    if tm & {9, 11, 13}:
        return "air"
    return "road"  # bus, truck, tram (trams run on street edges)


def predicted_routes(gid: int) -> dict:
    """{line_id: {"mode", "legs": [{"stop": i, "edges": [ids]} | {"stop": i, "points": [[x, y], ...]}]}} for every line
    with 2+ located stops. Cached until the geography or the set of stops changes."""
    grow = one("SELECT geo_seq, data FROM geo WHERE game_id=?", (gid,))
    if not grow:
        return {}
    stops = rows("""SELECT ls.line_id, ls.stop_index, l.transport_modes, COALESCE(s1.x, s2.x, i.x) AS x, COALESCE(s1.y, s2.y, i.y) AS y
                    FROM line_stop ls JOIN line l ON l.game_id=ls.game_id AND l.line_id=ls.line_id AND l.gone IS NULL
                    LEFT JOIN station s1 ON s1.game_id=ls.game_id AND s1.station_id=ls.station_group
                    LEFT JOIN station s2 ON s2.game_id=ls.game_id AND s2.station_group=ls.station_group
                        AND s2.station_id=(SELECT MIN(station_id) FROM station x WHERE x.game_id=ls.game_id AND x.station_group=ls.station_group AND x.x IS NOT NULL)
                    LEFT JOIN industry i ON i.game_id=ls.game_id AND i.x IS NOT NULL AND s1.x IS NULL AND s2.x IS NULL
                        AND i.industry_id=(SELECT MIN(industry_id) FROM industry y WHERE y.game_id=ls.game_id AND y.name=ls.name AND y.x IS NOT NULL)
                    WHERE ls.game_id=? ORDER BY ls.line_id, ls.stop_index""", (gid,))
    key = (gid, grow["geo_seq"], tuple((s["line_id"], s["stop_index"], s["x"], s["y"]) for s in stops))
    if _route_cache["key"] == key:
        return _route_cache["lines"]
    geo = json.loads(grow["data"])
    graphs = _geo_graphs(gid, grow["geo_seq"], geo)
    by_line: dict = {}
    for s in stops:
        by_line.setdefault(s["line_id"], {"modes": s["transport_modes"], "stops": []})
        if s["x"] is not None:
            by_line[s["line_id"]]["stops"].append((s["stop_index"], s["x"], s["y"]))
    out: dict = {}
    t0 = time.time()
    for lid, d in by_line.items():
        st = d["stops"]
        if len(st) < 2:
            continue
        mode = _line_mode(d["modes"])
        legs = []
        n = len(st)
        for i in range(n):
            a, b = st[i], st[(i + 1) % n]
            if n == 2 and i == 1:
                break  # a shuttle: one leg, the way back is the same
            if mode in ("road", "rail"):
                gr = graphs[mode]
                p = _dijkstra(gr, _nearest_node(gr, a[1], a[2]), _nearest_node(gr, b[1], b[2]))
                if p:
                    legs.append({"stop": b[0], "edges": [e[5] for e in p if len(e) > 5]})
                    continue
            elif mode == "water":
                p = _water_route(geo, a[1], a[2], b[1], b[2])
                if p:
                    legs.append({"stop": b[0], "points": p}); continue
            legs.append({"stop": b[0], "points": [[a[1], a[2]], [b[1], b[2]]]})
        out[lid] = {"mode": mode, "legs": legs}
    console.say(f"line routes predicted for {len(out)} lines in {int((time.time() - t0) * 1000)} ms", "info")
    _route_cache.update({"key": key, "lines": out})
    return out


def api_line_paths(q: dict) -> dict:
    """Where each line runs: {line_id: {"mode", "legs": [{stop, edges: [edge entity ids]} | {stop, points}]}}.
    Legs driven by a vehicle (MOVE_PATH) are real; the others are predicted on the geography
    (see predicted_routes) and flagged "predicted". `stamp` lets the browser skip an unchanged answer."""
    gid = _gid()
    try:
        rs = rows("SELECT line_id, stop_index, edges, received_at FROM line_path WHERE game_id=? ORDER BY line_id, stop_index", (gid,))
    except sqlite3.OperationalError:
        rs = []
    real: dict = {}
    for r in rs:
        real.setdefault(r["line_id"], {})[r["stop_index"]] = json.loads(r["edges"])
    pred = predicted_routes(gid)
    stamp = f"{max((r['received_at'] for r in rs), default='')}|{_route_cache['key'] and hash(_route_cache['key'])}"
    if q.get("have", [None])[0] == stamp:
        return {"stamp": stamp, "unchanged": True}
    out: dict = {}
    for lid in set(real) | set(pred):
        legs = []
        pl = pred.get(lid, {}).get("legs", [])
        seen = set()
        for leg in pl:
            s = leg["stop"]; seen.add(s)
            if lid in real and s in real[lid]:
                legs.append({"stop": s, "edges": real[lid][s]})
            else:
                legs.append(dict(leg, predicted=True))
        for s, e in sorted((real.get(lid) or {}).items()):
            if s not in seen:
                legs.append({"stop": s, "edges": e})
        out[lid] = {"mode": pred.get(lid, {}).get("mode"), "legs": legs}
    return {"stamp": stamp, "lines": out}


DETAIL_FETCH_CAP = 20000  # 2 h at 2 s = 3600 rows per series; generous bound for the SQL
# Ranges follow the SIMULATION clock. The game has two clocks: the simulation (game_time_ms, which drives vehicles,
# running costs and the finance report: one financial year = 365 days x 4 s = 1460 s of simulation,
# base/model_metadata_util.lua) and the calendar (the date shown, for vehicle availability), which the player can slow
# down or pause while money keeps flowing. "1 year" is therefore a finance-report year whatever the calendar does, and
# a paused game adds nothing to any range. One range per question the player asks:
#   run  - "did my last change pay?"  since the game was last set running (speed 0 -> >0), or the last reload
#   1gm  - "right now"                 the last month played
#   1gy  - "this year"                 1460 s
#   5gy  - "the trend"                 7300 s
#   all  - everything recorded
# The collector keeps one timeline per save (a reload deletes what was recorded beyond it), so the clock is monotonic
# and a range is "snapshots whose clock is inside the window"; the first of them gives the real-time bound every
# history query filters on. Every point also carries `gt` (simulation seconds), the x axis of the charts.
GAME_RANGES = {"1gm": 1, "1gy": 12, "5gy": 60}
GAME_YEAR_MS = 365 * 4 * 1000
# earlier dashboards sent real-minute ranges and "6gm": map them so old links and saved settings keep working
RANGE_ALIASES = {"5m": "1gm", "10m": "1gm", "15m": "1gm", "20m": "1gm", "30m": "1gm", "45m": "1gm", "1h": "1gy", "6gm": "1gy"}
RANGES = {"run", "1gm", "1gy", "5gy", "all"}


def _range(q: dict) -> str:
    r = q.get("range", ["all"])[0]
    r = RANGE_ALIASES.get(r, r)
    return r if r in RANGES else "all"


def _epoch(iso_str: str) -> float:
    return datetime.datetime.fromisoformat(iso_str).timestamp()


def _run_start(gid: int) -> dict | None:
    """First snapshot of the current run: the one after the latest pause (speed 0 while the simulation did not
    advance) - or after the latest reload, whichever is later. Paused points before it are left out, so the chart
    starts where the player pressed play."""
    last = one("SELECT snapshot_id, game_time_ms FROM snapshot WHERE game_id=? AND game_time_ms IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1", (gid,))
    if not last:
        return None
    # latest snapshot whose clock is strictly below the previous one: impossible on a clean timeline, so instead
    # look for the latest snapshot taken while paused and whose clock is below the current one (a pause the game
    # has moved on from)
    pause = one("""SELECT MAX(snapshot_id) AS sid FROM snapshot WHERE game_id=? AND speed=0 AND game_time_ms < ?""", (gid, last["game_time_ms"]))
    return one("SELECT MIN(real_time) AS rt FROM snapshot WHERE game_id=? AND snapshot_id > ?", (gid, (pause and pause["sid"]) or 0))


def _range_secs(rng: str) -> float:
    """Seconds of real time covered by the range (0 = everything). A game-time range is measured on the snapshots of
    the current game: the first one whose simulation clock is inside the window gives the bound."""
    if rng == "all":
        return 0
    gid = _gid()
    if rng == "run":
        first = _run_start(gid)
        return max(1.0, time.time() - _epoch(first["rt"])) if first and first["rt"] else 0
    months = GAME_RANGES.get(rng)
    if not months:
        return 0
    last = one("SELECT snapshot_id, game_time_ms FROM snapshot WHERE game_id=? AND game_time_ms IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1", (gid,))
    if not last:
        return 0
    bound = last["game_time_ms"] - months * GAME_YEAR_MS // 12
    if _timeline_clean():
        first = one("SELECT MIN(real_time) AS rt FROM snapshot WHERE game_id=? AND game_time_ms >= ?", (gid, bound))
        # a paused game (or one that just reloaded) has played little since: a window measured on the clock alone
        # could hold a handful of identical points. Widen it until it holds at least 20 distinct clock values, so
        # "1 month" always means the last month played, not the last month of a stopped pendulum.
        n = one("SELECT COUNT(DISTINCT game_time_ms) AS n FROM snapshot WHERE game_id=? AND game_time_ms >= ?", (gid, bound))
        if n and n["n"] < 20:
            wider = one("""SELECT MIN(real_time) AS rt FROM (SELECT real_time FROM snapshot WHERE game_id=? AND game_time_ms IS NOT NULL
                           GROUP BY game_time_ms ORDER BY game_time_ms DESC LIMIT 20)""", (gid,))
            if wider and wider["rt"]:
                first = wider
    else:
        # database not yet cleaned by a collector of this version (reloaded branches still inside): walk the current
        # run only - the latest row whose clock is below the bound, or ahead of the last one, ends the search
        edge = one("""SELECT MAX(snapshot_id) AS sid FROM snapshot WHERE game_id=? AND snapshot_id <= ?
                      AND (game_time_ms < ? OR game_time_ms > ?)""", (gid, last["snapshot_id"], bound, last["game_time_ms"]))
        first = one("SELECT MIN(real_time) AS rt FROM snapshot WHERE game_id=? AND snapshot_id > ?", (gid, (edge and edge["sid"]) or 0))
    if not first or not first["rt"]:
        return 0
    return max(1.0, time.time() - _epoch(first["rt"]))


_timeline_state = {"v": None, "at": 0.0}


def _timeline_clean() -> bool:
    """True once the collector applied the one-timeline rule (PRAGMA user_version >= 3); checked every 30 s."""
    now = time.time()
    if now - _timeline_state["at"] > 30:
        r = one("PRAGMA user_version")
        _timeline_state["v"] = (r or {}).get("user_version", 0)
        _timeline_state["at"] = now
    return (_timeline_state["v"] or 0) >= 3


def _since_iso(q: dict) -> str:
    secs = _range_secs(_range(q))
    return datetime.datetime.fromtimestamp(time.time() - secs).isoformat(timespec="seconds") if secs else "0000"


def _gt(h: dict) -> None:
    """Simulation seconds of a row (None when the snapshot had no clock): the x axis of the charts."""
    g = h.get("game_time_ms")
    h["gt"] = g / 1000 if isinstance(g, (int, float)) else None


def _stamp(hist: list[dict]) -> None:
    for h in hist:
        h["ts"] = _epoch(h["real_time"])
        h["agg"] = 0
        _gt(h)


def _merged_series(gid: int, rng: str, limit: int, detail_sql: str, agg_sql: str, extra: tuple = (),
                   detail: list[dict] | None = None) -> list[dict]:
    """Time series = per-minute aggregates (older) + per-snapshot detail (recent), both inside the range.
    Every row gets `ts` (unix seconds) and `agg` (0 = detail, 60 = one-minute bucket).
    `limit` bounds the number of detail rows (most recent first) and, when the result is still too dense,
    the detail part is thinned to roughly `limit` points so the browser never gets more than it can draw."""
    secs = _range_secs(rng)
    since_ts = time.time() - secs if secs else 0
    since_iso = datetime.datetime.fromtimestamp(since_ts).isoformat(timespec="seconds") if secs else "0000"
    # fetch the whole detail window (bounded by the collector's retention, ~2 h) and thin afterwards,
    # so the aggregate/detail boundary never shows a hole
    if detail is None:
        detail = rows(detail_sql, (gid, since_iso) + extra + (DETAIL_FETCH_CAP,))
        detail.reverse()
    else:  # precomputed, oldest first (see _fleet_detail)
        detail = [dict(d) for d in detail if (d["real_time"] or "") >= since_iso]
    for d in detail:
        d["ts"] = _epoch(d["real_time"])
        d["agg"] = 0
        _gt(d)
    if len(detail) > limit:
        step = len(detail) / limit
        detail = [detail[int(i * step)] for i in range(limit)] + [detail[-1]]
    first_detail_ts = detail[0]["ts"] if detail else time.time()
    agg = rows(agg_sql, (gid, int(since_ts // 60) * 60 if secs else 0) + extra)
    out = []
    for a in agg:
        if a["bucket"] + 60 > first_detail_ts:  # overlap: detail wins
            continue
        a["ts"] = a["bucket"]
        a["agg"] = 60
        a["real_time"] = datetime.datetime.fromtimestamp(a["bucket"]).isoformat(timespec="seconds")
        _gt(a)
        out.append(a)
    out.extend(detail)
    return out


def _limit(q: dict, default: int, cap: int = 5000) -> int:
    try:
        return max(10, min(cap, int(q.get("limit", [default])[0])))
    except (TypeError, ValueError):
        return default


def _int_param(q: dict, name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(q.get(name, [default])[0])))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- which game the pages show
# Normally the game of the newest snapshot. While the game is closed (no snapshot for LIVE_MAX_AGE_S) the user may
# pick another save recorded in the database to think about it offline: POST /api/select_game. The choice is held
# in memory and shared by every browser; the live game takes over again as soon as a fresh snapshot arrives.
LIVE_MAX_AGE_S = 120
_selected_game: dict = {"gid": None}
_select_lock = threading.Lock()


def _latest_snapshot() -> dict | None:
    return one("SELECT snapshot_id, game_id, real_time, received_at FROM snapshot ORDER BY snapshot_id DESC LIMIT 1")


def _live_state() -> dict:
    """{fresh, age_s, latest_gid}: fresh = the game wrote within LIVE_MAX_AGE_S (export time, not import time)."""
    s = _latest_snapshot()
    if not s:
        return {"fresh": False, "age_s": None, "latest_gid": None}
    age = time.time() - _epoch(s["real_time"] or s["received_at"])
    return {"fresh": age < LIVE_MAX_AGE_S, "age_s": age, "latest_gid": s["game_id"]}


def _gid() -> int:
    live = _live_state()
    with _select_lock:
        sel = _selected_game["gid"]
        if sel is not None and live["fresh"]:
            _selected_game["gid"] = sel = None  # the game is back: show it
    if sel is not None:
        return sel
    return live["latest_gid"] if live["latest_gid"] is not None else -1


def select_game(body: dict) -> dict:
    """POST /api/select_game {key} (or {key: null} to go back to the latest). Refused while the game is live."""
    key = body.get("key")
    with _select_lock:
        if key is None:
            _selected_game["gid"] = None
            return {"ok": True, "selected": None}
        if _live_state()["fresh"]:
            raise ValueError("the game is running: it decides which save is shown")
        r = one("SELECT game_id FROM game WHERE key=?", (str(key),))
        if not r:
            raise ValueError("unknown save")
        _selected_game["gid"] = r["game_id"]
        return {"ok": True, "selected": key}


# ---------------------------------------------------------------- camera views (saved next to the database)
# db/camera_views.json = { "<game key>": [ {id, name, x, y, dist, angle, pitch}, ... ] }. Views belong to a savegame
# (map coordinates), so they are keyed by the collector's game key ("player:<entity>"). Kept out of the database on
# purpose: the database is a rebuildable cache, the views are the player's own work.
VIEWS_MAX = 9       # Shift+1..9 on the dashboard
VIEWS_NAME_MAX = 40
_views_lock = threading.Lock()


def _views_path(name: str = "camera_views") -> Path:
    return DB_PATH.parent / f"{name}.json"


def _views_load(name: str = "camera_views") -> dict:
    p = _views_path(name)
    if not p.exists():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (ValueError, OSError):
        return {}


def _views_save(d: dict, name: str = "camera_views") -> None:
    p = _views_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


# db/travellings.json = { "<game key>": [ {id, name, kind, ...spec}, ... ] } - saved camera travellings.
# A travelling is a recipe, not a baked path: {kind: "view", view: <view id>, move, dir, amp} | {kind: "chain"} |
# {kind: "line", line: <line id>} plus the shared settings {dur, loop, music, vol, tail, alt?}; it is rebuilt from the
# current state when played (a line tour over today's vehicles, a view that follows its vehicle...).
TRAVEL_MAX = 20
TRAVEL_NUM = ("dur", "amp", "vol", "alt", "dir", "view", "line")
TRAVEL_STR = ("kind", "move", "music")
TRAVEL_BOOL = ("loop", "tail")


def _travel_clean(spec: dict) -> dict:
    out = {}
    for k in TRAVEL_NUM:
        v = spec.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            out[k] = v
    for k in TRAVEL_STR:
        v = spec.get(k)
        if isinstance(v, str) and len(v) <= 200:
            out[k] = v
    for k in TRAVEL_BOOL:
        if k in spec:
            out[k] = bool(spec.get(k))
    # a chain names its views in order (ids of saved camera views); without it, every view of the panel
    views = spec.get("views")
    if isinstance(views, list):
        out["views"] = [int(v) for v in views if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)][:VIEWS_MAX]
    # a place picked by the random travelling (station, town, industry): the framing itself, not a saved view
    spot = spec.get("spot")
    if isinstance(spot, dict):
        s = {k: float(spot[k]) for k in ("x", "y", "dist", "angle", "pitch") if isinstance(spot.get(k), (int, float)) and not isinstance(spot.get(k), bool) and math.isfinite(spot[k])}
        if len(s) == 5:
            s["name"] = str(spot.get("name") or "")[:VIEWS_NAME_MAX]
            out["spot"] = s
    if out.get("kind") not in ("view", "chain", "line", "spot") or (out["kind"] == "spot" and "spot" not in out):
        raise ValueError("bad travelling kind")
    return out


# Export of a travelling for the game's own camera tool (Camera Manager, shown when the game runs in debug mode):
# <userdata>/keyframes/tf3dash_<name>.lua, next to the export folder (heightmaps). The mod cannot write there (the game
# lets mods write to three folders only), the companion can. The dashboard samples the travelling (eye position,
# heading, pitch every 0.5 s); the Lua is written here from numbers only, in the layout of the files the tool saves
# itself: function data() return { camera = { {angle, fovY, pitch, position, roll, speed, time}, ... }, ... } end.
# Only tf3dash_ files are ever written (a re-export of the same travelling replaces its own file, nothing else).
KEYFRAMES_MAX = 4000
_KF_SLUG = re.compile(r"[^A-Za-z0-9_-]+")
_KF_MUSIC = re.compile(r"[A-Za-z0-9_-]*::/[A-Za-z0-9_\-/. ']+\.ogg")


def keyframes_dir() -> Path:
    d = cmd_dir() or tf3paths.export_dir()
    if d is None:
        raise ValueError("Transport Fever 3 userdata folder not found (start the game with the mod once, or set export_dir in config.json)")
    return d.parent / "keyframes"


def write_keyframes(body: dict) -> dict:
    """POST /api/keyframes: {name, keys: [{t, x, y, z, angle, pitch, fov}], music?} -> {file, name, keys, duration}."""
    import unicodedata
    raw = unicodedata.normalize("NFKD", str(body.get("name") or "")).encode("ascii", "ignore").decode()
    slug = _KF_SLUG.sub("_", raw).strip("_")[:40] or "travelling"
    keys = body.get("keys")
    if not isinstance(keys, list) or not 2 <= len(keys) <= KEYFRAMES_MAX:
        raise ValueError(f"keys: 2..{KEYFRAMES_MAX} keyframes")

    def n(k: dict, f: str, lo: float, hi: float) -> float:
        v = k.get(f)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or not lo <= v <= hi:
            raise ValueError(f"keyframe {f} out of range")
        return float(v)
    out, last = [], -1.0
    for k in keys:
        if not isinstance(k, dict):
            raise ValueError("keyframe must be an object")
        t = n(k, "t", 0, 36000)
        if t < last:
            raise ValueError("keyframe times must not go back")
        last = t
        x, y, z = n(k, "x", -1e5, 1e5), n(k, "y", -1e5, 1e5), n(k, "z", -1e4, 1e5)
        a, p, fov = n(k, "angle", -1e4, 1e4), n(k, "pitch", -1.6, 1.6), n(k, "fov", 0.05, 3.0)
        out += ["\t\t\t{ ", f"\t\t\t\tangle = {a:.6f},", f"\t\t\t\tfovY = {fov:.6f},", f"\t\t\t\tpitch = {p:.6f},",
                f"\t\t\t\tposition = {{ {x:.3f}, {y:.3f}, {z:.3f}, }},", "\t\t\t\troll = 0,", "\t\t\t\tspeed = 50,",
                f"\t\t\t\ttime = {round(t, 3):g},", "\t\t\t},"]
    music = body.get("music")
    music = music if isinstance(music, str) and len(music) < 200 and _KF_MUSIC.fullmatch(music) else ""
    text = "\n".join(["function data()", "return { ", "\t\tcamera = {", *out, "\t\t},", "\t\tenvironmentParams = { },", "\t\tfades = { },",
                      "\t\tmusic = " + lua_literal(music) + ",", "\t\tportraits = { },", "\t\tsubtitles = { },", "\t\tvoiceOvers = { },",
                      "\t}", "end", ""])
    d = keyframes_dir()
    d.mkdir(parents=True, exist_ok=True)  # the folder exists once the game's camera tool saved something; created otherwise
    target = d / f"tf3dash_{slug}.lua"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)
    console.say(f"keyframes written: {target} ({len(keys)} keys, {last:.0f} s)", "info")
    return {"file": str(target), "name": "keyframes/" + target.name, "keys": len(keys), "duration": last}


def api_travellings(q: dict) -> dict:
    key = _game_key()
    return {"game": key, "items": _views_load("travellings").get(key, []) if key else [], "max": TRAVEL_MAX}


def edit_travellings(body: dict) -> dict:
    """POST /api/travellings: {action: add|update|rename|delete|move, id?, name?, spec?, delta?}."""
    key = _game_key()
    if not key:
        raise ValueError("no game in the database yet")
    action = str(body.get("action", ""))
    with _views_lock:
        store = _views_load("travellings")
        items = [v for v in store.get(key, []) if isinstance(v, dict)]
        tid = body.get("id")
        idx = next((i for i, v in enumerate(items) if v.get("id") == tid), None)
        if action == "add":
            if len(items) >= TRAVEL_MAX:
                raise ValueError(f"at most {TRAVEL_MAX} travellings")
            name = str(body.get("name") or "").strip()[:VIEWS_NAME_MAX] or f"Travelling {len(items) + 1}"
            items.append({"id": max([v.get("id", 0) for v in items] + [0]) + 1, "name": name, **_travel_clean(body.get("spec") or {})})
        elif idx is None:
            raise ValueError("unknown travelling")
        elif action == "update":
            name = items[idx]["name"]; iid = items[idx]["id"]
            items[idx] = {"id": iid, "name": name, **_travel_clean({**items[idx], **(body.get("spec") or {})})}
        elif action == "rename":
            name = str(body.get("name") or "").strip()[:VIEWS_NAME_MAX]
            if not name:
                raise ValueError("empty name")
            items[idx]["name"] = name
        elif action == "delete":
            items.pop(idx)
        elif action == "move":
            j = idx + (1 if body.get("delta", 0) > 0 else -1)
            if 0 <= j < len(items):
                items[idx], items[j] = items[j], items[idx]
        else:
            raise ValueError(f"unknown action: {action}")
        store[key] = items
        _views_save(store, "travellings")
    return {"game": key, "items": items, "max": TRAVEL_MAX}


def _game_key() -> str | None:
    """Key of the game the pages show (see _gid)."""
    if not DB_PATH.exists():
        return None
    gid = _gid()
    r = one("SELECT key FROM game WHERE game_id=?", (gid,)) if gid >= 0 else None
    return r["key"] if r else None


def _view_num(v, name: str) -> float:
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
        # the camera block of the latest snapshot lacks a number: mod older than rev 7, or a snapshot written while
        # the camera API was unavailable (loading screen) - say so instead of "bad dist"
        raise ValueError(f"the current camera has no {name} (wait for the next snapshot, or update the mod)")
    return float(v)


def _view_follow(cam: dict, body: dict) -> dict:
    """A view attached to a vehicle: when the camera was following one and the caller asked to keep it
    (body.attach true), store the entity and its name; recalled with follow_view instead of set_camera."""
    if not body.get("attach"):
        return {}
    ent = cam.get("follow")
    if not isinstance(ent, (int, float)) or isinstance(ent, bool) or ent <= 0:
        raise ValueError("camera is not following a vehicle")
    r = one("SELECT name FROM vehicle WHERE vehicle_id=? ORDER BY last_seen DESC LIMIT 1", (int(ent),))
    return {"follow": int(ent), "follow_name": (r["name"] if r else None)}


def api_views(q: dict) -> dict:
    key = _game_key()
    return {"game": key, "views": _views_load().get(key, []) if key else [], "max": VIEWS_MAX}


def edit_views(body: dict) -> dict:
    """POST /api/views: {action: add|update|rename|delete|move, ...}. Returns the new list."""
    key = _game_key()
    if not key:
        raise ValueError("no game in the database yet")
    action = str(body.get("action", ""))
    with _views_lock:
        store = _views_load()
        views = [v for v in store.get(key, []) if isinstance(v, dict)]
        vid = body.get("id")
        idx = next((i for i, v in enumerate(views) if v.get("id") == vid), None)
        if action == "add":
            if len(views) >= VIEWS_MAX:
                raise ValueError(f"at most {VIEWS_MAX} views")
            cam = body.get("camera") or {}
            name = str(body.get("name") or "").strip()[:VIEWS_NAME_MAX] or f"View {len(views) + 1}"
            views.append({"id": max([v.get("id", 0) for v in views] + [0]) + 1, "name": name,
                          **{k: _view_num(cam.get(k), k) for k in ("x", "y", "dist", "angle", "pitch")}, **_view_follow(cam, body)})
        elif idx is None:
            raise ValueError("unknown view")
        elif action == "update":  # overwrite the camera, keep the name
            cam = body.get("camera") or {}
            views[idx].update({k: _view_num(cam.get(k), k) for k in ("x", "y", "dist", "angle", "pitch")})
            views[idx].pop("follow", None); views[idx].pop("follow_name", None)
            views[idx].update(_view_follow(cam, body))
        elif action == "rename":
            name = str(body.get("name") or "").strip()[:VIEWS_NAME_MAX]
            if not name:
                raise ValueError("empty name")
            views[idx]["name"] = name
        elif action == "delete":
            views.pop(idx)
        elif action == "move":  # delta -1 / +1 in the list (= the Shift+N slot)
            j = idx + (1 if body.get("delta", 0) > 0 else -1)
            if 0 <= j < len(views):
                views[idx], views[j] = views[j], views[idx]
        else:
            raise ValueError(f"unknown action: {action}")
        store[key] = views
        _views_save(store)
    return {"game": key, "views": views, "max": VIEWS_MAX}


# ---------------------------------------------------------------- savegames: list, backup, restore
# db/backups/tf3-dashboard-<label>-<stamp>.zip = { tf3_dashboard.db (consistent copy via the SQLite backup API),
# camera_views.json, manifest.json }. Restore: the camera views are merged at once (per game key); the database copy
# is written to db/restore_pending.db and swapped in by the collector at its next start (it owns the live file).
BACKUP_DIR_NAME = "backups"
RESTORE_PENDING = "restore_pending.db"
_backup_lock = threading.Lock()


def _backup_dir() -> Path:
    return DB_PATH.parent / BACKUP_DIR_NAME


def _safe_name(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in s)[:40].strip("_") or "game"


def api_games(q: dict) -> dict:
    """Savegames known to the database (label, dates seen, game date, reloads) and the backups on disk."""
    games = []
    if DB_PATH.exists():
        try:
            # the three last columns are added by the collector (migration); an older database has none of them
            have = {r["name"] for r in rows("PRAGMA table_info(game)")}
            opt = ", ".join(f"g.{c}" if c in have else f"NULL AS {c}" for c in ("label", "last_game_day", "reloads"))
            games = rows(f"""SELECT g.game_id, g.key, g.first_seen, g.last_seen, g.lang, {opt},
                                   (SELECT COUNT(*) FROM snapshot s WHERE s.game_id=g.game_id) snapshots,
                                   (SELECT MIN(real_time) FROM snapshot s WHERE s.game_id=g.game_id) oldest,
                                   (SELECT COUNT(*) FROM vehicle v WHERE v.game_id=g.game_id) vehicles,
                                   (SELECT COUNT(*) FROM line l WHERE l.game_id=g.game_id AND l.gone IS NULL) lines
                            FROM game g ORDER BY g.last_seen DESC""")
        except sqlite3.Error:
            games = []
    views = _views_load()
    for gm in games:
        try:
            gm["reloads"] = json.loads(gm["reloads"]) if gm.get("reloads") else []
        except ValueError:
            gm["reloads"] = []
        gm["views"] = len(views.get(gm["key"], []))
    cur = _game_key()
    backups = []
    bd = _backup_dir()
    if bd.is_dir():
        for p in sorted(bd.glob("*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
            item = {"file": p.name, "size": p.stat().st_size, "time": datetime.datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")}
            try:
                with zipfile.ZipFile(p) as z:
                    item.update(json.loads(z.read("manifest.json").decode("utf-8")))
            except (OSError, KeyError, ValueError, zipfile.BadZipFile):
                item["bad"] = True
            backups.append(item)
    pending = (DB_PATH.parent / RESTORE_PENDING).exists()
    live = _live_state()
    latest = next((gm["key"] for gm in games if gm["game_id"] == live["latest_gid"]), None)
    # current = the save the pages show; latest = the save the game last wrote; selectable while the game is closed
    forget = []
    fp = DB_PATH.parent / FORGET_PENDING
    if fp.exists():
        try:
            forget = list(json.loads(fp.read_text(encoding="utf-8")).get("keys") or [])
        except (OSError, ValueError):
            forget = []
    return {"current": cur, "latest": latest, "selectable": not live["fresh"], "games": games, "backups": backups, "dir": str(bd),
            "restore_pending": pending, "forget_pending": forget, "db_size": _db_size()}


def make_backup(body: dict) -> dict:
    """POST /api/backup: zip the database (consistent copy) and the camera views into db/backups/."""
    if not DB_PATH.exists():
        raise ValueError("no database yet")
    with _backup_lock:
        bd = _backup_dir()
        bd.mkdir(parents=True, exist_ok=True)
        games = api_games({})["games"]
        cur = next((gm for gm in games if gm["key"] == _game_key()), None)
        label = str(body.get("label") or (cur or {}).get("label") or (cur or {}).get("key") or "game")
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        out = bd / f"tf3-dashboard-{_safe_name(label)}-{stamp}.zip"
        tmp_db = bd / f".backup-{stamp}.db"
        src = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            dst = sqlite3.connect(tmp_db)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        manifest = {"label": label, "created": datetime.datetime.now().isoformat(timespec="seconds"), "version": VERSION,
                    "games": [{"key": gm["key"], "label": gm.get("label"), "snapshots": gm["snapshots"], "last_seen": gm["last_seen"],
                               "last_game_day": gm.get("last_game_day")} for gm in games]}
        try:
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                z.write(tmp_db, "tf3_dashboard.db")
                vp = _views_path()
                if vp.exists():
                    z.write(vp, "camera_views.json")
                z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
        finally:
            tmp_db.unlink(missing_ok=True)
        console.say(f"backup written: {out.name} ({out.stat().st_size // 1024} KB)", "info")
        return {"file": out.name, "size": out.stat().st_size, **manifest}


def restore_backup(body: dict) -> dict:
    """POST /api/restore {file, what: views|all}: merge the camera views now; with what=all also stage the database
    copy for the collector to swap in at its next start (it must not be replaced under a running collector)."""
    name = str(body.get("file") or "")
    p = (_backup_dir() / name).resolve()
    if not name or p.parent != _backup_dir().resolve() or not p.is_file():
        raise ValueError("unknown backup")
    what = str(body.get("what") or "views")
    res = {"views_merged": 0, "db_staged": False}
    with _backup_lock, zipfile.ZipFile(p) as z:
        names = set(z.namelist())
        if "camera_views.json" in names:
            try:
                old = json.loads(z.read("camera_views.json").decode("utf-8"))
            except ValueError:
                old = {}
            with _views_lock:
                store = _views_load()
                for key, views in (old.items() if isinstance(old, dict) else []):
                    if isinstance(views, list) and views and not store.get(key):
                        store[key] = views[:VIEWS_MAX]
                        res["views_merged"] += len(store[key])
                _views_save(store)
        if what == "all" and "tf3_dashboard.db" in names:
            target = DB_PATH.parent / RESTORE_PENDING
            with z.open("tf3_dashboard.db") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            res["db_staged"] = True
            console.say(f"database from {p.name} staged: the collector swaps it in at its next start (restart {tf3paths.launcher_name()})", "warn")
    return res


FORGET_PENDING = "forget_pending.json"


def forget_game(body: dict) -> dict:
    """POST /api/forget_game {key}: delete a recorded save. The server only reads the database, so the request is
    staged in db/forget_pending.json and the collector (owner of the file) deletes on its next loop pass, then
    compacts. Refused for the save the game is writing right now; the camera views and travellings of that save
    go too (they are the player's work, but they belong to a save he no longer wants here)."""
    key = str(body.get("key") or "")
    if not key:
        raise ValueError("no save given")
    if not one("SELECT 1 FROM game WHERE key=?", (key,)):
        raise ValueError("unknown save")
    live = _live_state()
    latest_key = None
    if live["latest_gid"] is not None:
        r = one("SELECT key FROM game WHERE game_id=?", (live["latest_gid"],))
        latest_key = r["key"] if r else None
    if live["fresh"] and key == latest_key:
        raise ValueError("this save is being played right now")
    with _backup_lock:
        target = DB_PATH.parent / FORGET_PENDING
        req = {"keys": []}
        if target.exists():
            try:
                req = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                req = {"keys": []}
        if key not in req["keys"]:
            req["keys"].append(key)
        target.write_text(json.dumps(req), encoding="utf-8")
    with _views_lock:
        for name in ("camera_views", "travellings"):
            store = _views_load(name)
            if key in store:
                del store[key]
                _views_save(store, name)
    with _select_lock:
        _selected_game["gid"] = None  # whatever was shown, fall back to the latest
    console.say(f"save {key} queued for deletion: the collector removes it within seconds", "warn")
    return {"queued": True}


_errlog_cache: dict = {"at": 0.0, "value": None}


def _collector_errors() -> dict | None:
    """db/collector_errors.log written in the last 24 h: {count, age_s, path}, else None. The collector appends one
    traceback per failed ingest; 0.6.1-0.6.3 filled it for three releases without anyone looking. Checked at most
    every 10 s (a stat, plus a count of 'ingest failed' lines only when the file changed)."""
    now = time.time()
    if now - _errlog_cache["at"] < 10:
        return _errlog_cache["value"]
    _errlog_cache["at"] = now
    path = DB_PATH.parent / "collector_errors.log"
    try:
        st = path.stat()
    except OSError:
        _errlog_cache["value"] = None
        return None
    age = now - st.st_mtime
    if age > 86400 or st.st_size == 0:
        _errlog_cache["value"] = None
        return None
    prev = _errlog_cache.get("sig")
    if prev != (st.st_mtime, st.st_size):
        n = 0
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("===== "):  # one header per failed ingest (collector.py)
                        n += 1
        except OSError:
            n = 0
        _errlog_cache["sig"] = (st.st_mtime, st.st_size)
        _errlog_cache["count"] = n
    _errlog_cache["value"] = {"count": _errlog_cache.get("count", 0), "age_s": int(age), "path": str(path)}
    return _errlog_cache["value"]


def _db_size() -> dict:
    """Bytes on disk: main file + WAL (the WAL is folded in by the collector's hourly compaction)."""
    out = {"file": 0, "wal": 0}
    try:
        out["file"] = DB_PATH.stat().st_size
    except OSError:
        pass
    try:
        out["wal"] = (DB_PATH.parent / (DB_PATH.name + "-wal")).stat().st_size
    except OSError:
        pass
    return out


# the game's own soundtrack: base/content/music.zip holds 24 OGG tracks. Served straight out of the zip (one entry
# read per request, nothing extracted, nothing copied): they stay where the player's game put them. Listed under the
# "game:" prefix so the dashboard can tell them from the player's own files in music/.
_game_music: dict = {"zip": None, "tracks": None, "at": 0.0}


def game_music_zip() -> Path | None:
    if _game_music["zip"] is not None and _game_music["zip"] is not False:
        return _game_music["zip"]
    try:
        import extract_icons  # same folder: finds the game install (config.json game_dir, Steam, Epic, GOG)
        g = extract_icons.find_game()
        z = g / "base" / "content" / "music.zip" if g else None
        _game_music["zip"] = z if z and z.is_file() else False
    except Exception:  # noqa: BLE001
        _game_music["zip"] = False
    return _game_music["zip"] or None


def game_music_tracks() -> list[str]:
    if _game_music["tracks"] is not None and time.time() - _game_music["at"] < 300:
        return _game_music["tracks"]
    out: list[str] = []
    z = game_music_zip()
    if z:
        try:
            with zipfile.ZipFile(z) as zf:
                out = sorted(n for n in zf.namelist() if n.lower().endswith(".ogg"))
        except (OSError, zipfile.BadZipFile):
            out = []
    _game_music["tracks"], _game_music["at"] = out, time.time()
    return out


_update = {"at": 0.0, "latest": None}
_update_lock = threading.Lock()
UPDATE_URL = "https://api.github.com/repos/M1r077/tf3-dashboard/releases/latest"


def _ver(s: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", s or "")[:3])


def api_update(q: dict) -> dict:
    """Newest companion release on GitHub (asked by the page only when the update check is on). One request at most
    every 6 hours; any failure (offline, rate limit) simply reports nothing new."""
    import urllib.request
    with _update_lock:
        if time.time() - _update["at"] > 6 * 3600:
            _update["at"] = time.time()
            try:
                req = urllib.request.Request(UPDATE_URL, headers={"User-Agent": "tf3-dashboard/" + VERSION, "Accept": "application/vnd.github+json"})
                with urllib.request.urlopen(req, timeout=5) as r:
                    rel = json.loads(r.read().decode("utf-8"))
                if not rel.get("draft") and not rel.get("prerelease"):
                    mod_rev, mod_zip = None, None
                    for a in rel.get("assets") or []:
                        m = re.fullmatch(r"tf3_dashboard_export-rev(\d+)\.zip", a.get("name") or "")
                        if m:
                            mod_rev, mod_zip = int(m.group(1)), a.get("browser_download_url")
                    _update["latest"] = {"version": (rel.get("tag_name") or "").lstrip("v"), "url": rel.get("html_url"), "mod_rev": mod_rev, "mod_zip": mod_zip}
            except Exception:
                pass
        latest = _update["latest"]
    newer = bool(latest and _ver(latest["version"]) > _ver(VERSION))
    out = {"version": VERSION, "latest": latest["version"] if latest else None, "url": latest["url"] if newer else None, "newer": newer}
    out.update(mod_copies(latest))
    return out


def _mod_rev(folder: Path) -> int | None:
    try:
        return int(json.loads((folder / "mod.json").read_text(encoding="utf-8")).get("revision"))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


_loaded_rev = {"at": 0.0, "rev": None}


def _loaded_mod_rev() -> int | None:
    """Revision of the mod the game loaded, shown beside the companion version. Read again once a minute at most
    (the overview is asked at every refresh, the game log does not change that often)."""
    if time.time() - _loaded_rev["at"] > 60:
        _loaded_rev["at"] = time.time()
        try:
            _loaded_rev["rev"] = mod_copies(None)["mod_loaded_rev"]
        except Exception:
            pass
    return _loaded_rev["rev"]


def mod_copies(latest: dict | None) -> dict:
    """Which copy of the mod the game loaded (from its log) and its revision, against the mod of the latest GitHub
    release and the Mod Hub copy. mod_newer: a newer revision is on GitHub (e.g. still waiting for mod.io approval),
    installable by hand into <userdata>/mods. local_stale: the hand-installed copy is not newer than the Mod Hub
    one any more and now hides its updates."""
    g = tf3paths.game_log(CMD_DIR if CMD_DIR and CMD_DIR.is_dir() else None) or {}
    ud, loaded_dir = g.get("userdata"), g.get("mod_dir")
    local_dir = str(Path(ud) / "mods" / "tf3_dashboard_export") if ud else None
    loaded = _mod_rev(Path(loaded_dir)) if loaded_dir else None
    is_local = bool(loaded_dir and local_dir and Path(loaded_dir) == Path(local_dir))
    hub = None
    if g.get("modio_root"):
        for d in Path(g["modio_root"]).glob("*"):
            if (d / "mod.json").is_file() and '"tf3_dashboard_export"' in (d / "mod.json").read_text(encoding="utf-8", errors="replace"):
                hub = _mod_rev(d)
    # a Mod Hub copy sits in mod.io/<game>/mods/<mod id>/, so the log names that folder, never tf3_dashboard_export
    if loaded is None and g.get("mod_source") == "mod.io":
        loaded = hub
    gh_rev = (latest or {}).get("mod_rev")
    return {"mod_loaded_rev": loaded, "mod_latest_rev": gh_rev, "mod_hub_rev": hub, "mod_local_dir": local_dir,
            "mod_is_local": is_local, "mod_url": (latest or {}).get("url"), "mod_zip": (latest or {}).get("mod_zip"),
            "mod_newer": bool(loaded and gh_rev and gh_rev > loaded and "staging_area" not in (loaded_dir or "")),
            "local_stale": bool(is_local and loaded and hub and hub >= loaded)}


MOD_ZIP_PREFIX = "https://github.com/M1r077/tf3-dashboard/releases/download/"
MOD_ZIP_MAX = 20 * 1024 * 1024
MOD_DIR_NAME = "tf3_dashboard_export"
_modrev_lock = threading.Lock()


def _mod_archive_files(data: bytes, rev: int) -> list[tuple[str, bytes]]:
    """The files of a mod archive as (path inside the mod folder, bytes). Refused: any path outside
    tf3_dashboard_export/, and an archive whose mod.json is not the revision GitHub announced."""
    files = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            name = info.filename
            if info.is_dir():
                continue
            if not name.startswith(MOD_DIR_NAME + "/") or ".." in name.split("/") or "\\" in name or ":" in name:
                raise ValueError(f"unexpected path in the archive: {name}")
            files.append((name[len(MOD_DIR_NAME) + 1:], z.read(info)))
    names = dict(files)
    if "mod.json" not in names:
        raise ValueError("the archive has no mod.json")
    got = json.loads(names["mod.json"].decode("utf-8-sig")).get("revision")
    if got != rev:
        raise ValueError(f"the archive holds revision {got}, GitHub says {rev}")
    return files


def install_mod_revision(body: dict) -> dict:
    """POST /api/modrev_install: download the mod of the latest GitHub release into <userdata>/mods, in place of the
    copy the game loads now. Only when GitHub has a newer revision than the game runs. The old folder is moved to the
    companion's data folder (not deleted); the game uses the new copy at its next start. Nothing else is touched."""
    import urllib.request
    with _modrev_lock:
        latest = _update["latest"]
        if not latest or not latest.get("mod_zip") or not latest.get("mod_rev"):
            raise ValueError("no mod revision on GitHub to install (check for updates first)")
        cur = mod_copies(latest)
        if not cur["mod_newer"]:
            raise ValueError("the game already runs the newest mod revision")
        if not cur["mod_local_dir"]:
            raise ValueError("the game's userdata folder is not known: start the game once with the dashboard running")
        url = latest["mod_zip"]
        if not url.startswith(MOD_ZIP_PREFIX):
            raise ValueError("refused: the archive is not a release asset of the companion repository")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "tf3-dashboard/" + VERSION})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read(MOD_ZIP_MAX + 1)
        except OSError as e:
            raise ValueError(f"download failed: {e}") from None
        if len(data) > MOD_ZIP_MAX:
            raise ValueError("the downloaded archive is too big")
        files = _mod_archive_files(data, latest["mod_rev"])
        target = Path(cur["mod_local_dir"])
        stage = tf3paths.DATA_DIR / "mod_stage"
        if stage.exists():
            shutil.rmtree(stage)
        for rel, content in files:
            p = stage / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
        backup = None
        if target.exists():
            backup = tf3paths.DATA_DIR / "mod_backup" / f"{MOD_DIR_NAME}-rev{cur['mod_loaded_rev']}-{time.strftime('%Y%m%d-%H%M%S')}"
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(target), str(backup))
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(stage), str(target))
        except OSError:
            if backup:
                shutil.move(str(backup), str(target))
            raise
        return {"installed": latest["mod_rev"], "dir": str(target), "backup": str(backup) if backup else None}


def api_music(q: dict) -> dict:
    """Audio for the camera travelling: the player's files in <companion>/music/ (not recursive) and the game's own
    soundtrack ("game:<entry>" names, read from the game's music.zip on demand)."""
    tracks = []
    if MUSIC_DIR.is_dir():
        tracks = sorted(p.name for p in MUSIC_DIR.iterdir() if p.is_file() and p.suffix.lower() in MUSIC_EXT)
    game = ["game:" + n for n in game_music_tracks()]
    return {"dir": str(MUSIC_DIR), "tracks": tracks, "game": game}


def api_diag(q: dict) -> dict:
    """Why is the dashboard empty? Where the game's export is looked for, whether live.lua is there and how old it
    is, what the database holds. Shown by the dashboard on its empty screen; also handy to paste in a bug report."""
    d = tf3paths.diag(CMD_DIR if CMD_DIR and CMD_DIR.is_dir() else None, DB_PATH)
    d["version"] = VERSION
    d["db"] = str(DB_PATH)
    d["db_exists"] = DB_PATH.exists()
    d["snapshots"] = 0
    d["last_snapshot_age_s"] = None
    if d["db_exists"]:
        try:
            r = one("SELECT COUNT(*) n, MAX(received_at) last FROM snapshot")
            d["snapshots"] = (r or {}).get("n") or 0
            last = (r or {}).get("last")
            if last:
                dt = datetime.datetime.fromisoformat(last)
                d["last_snapshot_age_s"] = max(0.0, (datetime.datetime.now() - dt).total_seconds())
        except sqlite3.Error as e:
            d["db_error"] = str(e)
    return d


# ---------------------------------------------------------------- notes (one plain text file, one note per line)
# Notes tab. Each note is one line: "YYYY-MM-DD HH:MM | save name | text". The file is the whole database: open it in
# any editor, sync it, let another tool read it. Default <program folder>/notes/notes.txt; the Notes tab ("Change
# location") or config.json "notes_file" moves it.
NOTES_MAX_CHARS = 2000
_notes_lock = threading.Lock()
_NOTE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) \| (.*?) \| (.*)$")
_NOTE_RE2 = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) \| (.*)$")  # a hand-written "time | text" line


def notes_path() -> Path:
    cfg = tf3paths.load_config().get("notes_file")
    if isinstance(cfg, str) and cfg.strip():
        return Path(os.path.expandvars(os.path.expanduser(cfg.strip())))
    return tf3paths.DATA_DIR / "notes" / "notes.txt"


def _read_note_lines() -> list[str]:
    try:
        raw = notes_path().read_text(encoding="utf-8-sig", errors="replace")  # -sig: Notepad may add a BOM
    except FileNotFoundError:
        return []
    return [ln.rstrip("\r") for ln in raw.split("\n") if ln.strip()]


def api_notes(_q=None) -> dict:
    p = notes_path()
    with _notes_lock:
        lines = _read_note_lines()
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = None
    out = []
    for i, ln in enumerate(lines):
        m = _NOTE_RE.match(ln)
        if m:
            when, save, text = m.groups()
        else:
            m2 = _NOTE_RE2.match(ln)
            when, save, text = (m2.group(1), "", m2.group(2)) if m2 else ("", "", ln)
        out.append({"i": i, "raw": ln, "time": when, "save": save, "text": text})
    return {"file": str(p), "mtime": mtime, "count": len(out), "notes": out[-5000:]}


def add_note(body: dict) -> dict:
    text = " ".join(str(body.get("text", "")).split())  # one line: newlines and tabs become spaces
    if not text:
        raise ValueError("empty note")
    if len(text) > NOTES_MAX_CHARS:
        raise ValueError(f"note too long (max {NOTES_MAX_CHARS} characters)")
    save = " ".join(str(body.get("save") or "").replace("|", "/").split())[:120]
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M} | {save} | {text}"
    p = notes_path()
    with _notes_lock:
        p.parent.mkdir(parents=True, exist_ok=True)
        need_nl = False
        try:
            if p.stat().st_size > 0:
                with open(p, "rb") as f:
                    f.seek(-1, os.SEEK_END)
                    need_nl = f.read(1) != b"\n"  # a hand-edited file may lack the final newline
        except FileNotFoundError:
            pass
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            f.write(("\n" if need_nl else "") + line + "\n")
    return {"note": line}


def delete_note(body: dict) -> dict:
    try:
        i = int(body.get("i"))
    except (TypeError, ValueError):
        raise ValueError("bad note index")
    raw = str(body.get("raw", ""))
    p = notes_path()
    with _notes_lock:
        lines = _read_note_lines()
        if not (0 <= i < len(lines)) or lines[i] != raw:  # the file was edited meanwhile: never delete the wrong line
            raise ValueError("the notes file changed, reload and try again")
        del lines[i]
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text("".join(ln + "\n" for ln in lines), encoding="utf-8", newline="\n")
        os.replace(tmp, p)
    return {"deleted": raw}


def _config_write(updates: dict) -> None:
    """Merge into config.json without losing its other keys. A config.json that does not parse is never overwritten."""
    cfgp = tf3paths.CONFIG
    cfg: dict = {}
    if cfgp.exists():
        try:
            with open(cfgp, encoding="utf-8-sig") as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                raise ValueError("not an object")
        except (OSError, ValueError):
            raise ValueError("config.json is not valid JSON: fix or remove it first")
    cfg.update(updates)
    tmp = cfgp.with_name(cfgp.name + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=4, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")  # no BOM
    os.replace(tmp, cfgp)


def set_notes_location(body: dict) -> dict:
    raw = str(body.get("path") or "").strip().strip('"')
    if not raw:
        raise ValueError("empty path")
    new = Path(os.path.expandvars(os.path.expanduser(raw)))
    if not new.is_absolute():
        raise ValueError("give a full path, for example C:\\Users\\you\\Documents\\TF3-Notes\\notes.txt")
    if new.suffix.lower() != ".txt":
        raise ValueError("the file name must end in .txt")
    if new.is_dir():
        raise ValueError("that path is a folder: add a file name such as notes.txt")
    old = notes_path()
    with _notes_lock:
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            with open(new, "a", encoding="utf-8"):  # creates it empty when new, and proves we can write there
                pass
            copied = False
            if new != old and old.is_file() and new.stat().st_size == 0:
                shutil.copyfile(old, new)  # the old file stays where it is
                copied = True
        except OSError as e:
            raise ValueError(f"cannot use that location: {e}")
        _config_write({"notes_file": str(new)})
    return {"file": str(new), "copied": copied}


ROUTES = {
    "/api/notes": api_notes, "/api/overview": api_overview, "/api/cost": api_cost, "/api/finance": api_finance, "/api/journal": api_journal, "/api/alerts": api_alerts, "/api/lines": api_lines,
    "/api/line_history": api_line_history, "/api/vehicles": api_vehicles, "/api/fleet": api_fleet, "/api/vehicle_history": api_vehicle_history, "/api/towns": api_towns,
    "/api/town_history": api_town_history, "/api/industries": api_industries, "/api/industry_history": api_industry_history, "/api/stations": api_stations,
    "/api/station_history": api_station_history, "/api/depots": api_depots, "/api/map": api_map, "/api/map_cargo": api_map_cargo, "/api/geo": api_geo, "/api/heightmap": api_heightmap, "/api/line_paths": api_line_paths, "/api/distance": api_distance, "/api/travellings": api_travellings, "/api/diag": api_diag, "/api/views": api_views,
    "/api/games": api_games, "/api/music": api_music, "/api/update": api_update, "/api/models": api_models, "/api/line_finance": api_line_finance,
}

POST_MAX_BYTES = 2 * 1024 * 1024  # request body limit; a line tour with its whole ground track stays well below

MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # the default handler logs every request; here only failed ones (4xx/5xx). Pages, static files, icons and
        # polling stay silent; commands sent to the game are logged in do_POST where the command name is known
        req = str(args[0]) if args else ""
        code = str(args[1]) if len(args) > 1 else ""
        # browsers probe these on their own (Chrome/Edge DevTools, favicon): not an error of ours
        if code == "404" and (" /.well-known/" in req or " /favicon.ico " in req):
            return
        if code[:1] in ("4", "5"):
            console.say(f"{code} {req}", "warn" if code == "404" else "error")

    def log_error(self, fmt, *args):  # routed through log_message already (4xx/5xx)
        pass

    def handle(self):
        try:
            super().handle()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _local_authority(netloc: str) -> bool:
        """'host[:port]' names this server: an allowed host name and our port (80 when the port is left out)."""
        try:
            p = urlparse("//" + netloc)
            host, port = (p.hostname or "").lower(), p.port or 80
        except ValueError:
            return False
        return host in ALLOWED_HOSTS and port == SERVER_PORT

    def _host_ok(self) -> bool:
        """Refuse a request whose Host header names another site (DNS rebinding). Browsers always send it; a client
        without one (HTTP/1.0 script) is not a browser and cannot be steered by a web page."""
        host = self.headers.get("Host")
        if host is None or self._local_authority(host):
            return True
        self._send(403, b"forbidden host", "text/plain")
        return False

    def _post_ok(self) -> bool:
        """A POST from our own page only. The client address is 127.0.0.1 for any site open in the player's browser,
        so it proves nothing: Origin (sent by browsers with every POST) must be this server, and the body must be
        declared JSON, which a cross-site page cannot send without a CORS preflight this server never answers."""
        origin = self.headers.get("Origin")
        if origin is not None:
            o = urlparse(origin)
            if o.scheme != "http" or not self._local_authority(o.netloc):
                self._send(403, json.dumps({"ok": False, "error": "cross-site request refused"}).encode(), "application/json")
                return False
        if self.headers.get_content_type() != "application/json":
            self._send(415, json.dumps({"ok": False, "error": "Content-Type must be application/json"}).encode(), "application/json")
            return False
        return True

    def do_GET(self):
        if not self._host_ok():
            return
        u = urlparse(self.path)
        if u.path in ROUTES:
            try:
                data = ROUTES[u.path](parse_qs(u.query))
                self._send(200, json.dumps(data, default=str).encode("utf-8"), "application/json; charset=utf-8")
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass  # the browser went away mid-answer (reload, tab closed): nothing to tell anyone
            except sqlite3.OperationalError as e:
                self._send(503, json.dumps({"error": str(e)}).encode(), "application/json")
            except Exception as e:  # noqa: BLE001
                try:
                    self._send(500, json.dumps({"error": repr(e)}).encode(), "application/json")
                except OSError:
                    pass
            return
        if u.path.startswith("/height/") and u.path.endswith(".png"):
            # the terrain picture next to the database (collector output); cached for a day, the URL carries a version
            gid = u.path[8:-4]
            f = (DB_PATH.parent / f"height_{gid}.png").resolve() if gid.isdigit() else None
            if not f or not f.is_file():
                self._send(404, b"not found", "text/plain")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(f.stat().st_size))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            try:
                self.wfile.write(f.read_bytes())
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass
            return
        if u.path.startswith("/music/"):
            # audio for the travelling, whole file (browsers cope without range requests for local files)
            from urllib.parse import unquote
            name = unquote(u.path[7:])
            if name.startswith("game:"):
                entry = name[5:]
                z = game_music_zip()
                if not z or entry not in game_music_tracks():
                    self._send(404, b"not found", "text/plain")
                    return
                with zipfile.ZipFile(z) as zf:
                    self._send(200, zf.read(entry), "audio/ogg")
                return
            f = (MUSIC_DIR / name).resolve()
            if MUSIC_DIR.resolve() not in f.parents or not f.is_file() or f.suffix.lower() not in MUSIC_EXT:
                self._send(404, b"not found", "text/plain")
                return
            self._send(200, f.read_bytes(), MUSIC_EXT[f.suffix.lower()])
            return
        path = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
        f = (STATIC / path).resolve()
        if STATIC.resolve() not in f.parents or not f.is_file():
            self._send(404, b"not found", "text/plain")
            return
        self._send(200, f.read_bytes(), MIME.get(f.suffix, "application/octet-stream"))

    def do_POST(self):
        u = urlparse(self.path)
        if u.path not in ("/api/cmd", "/api/activity", "/api/views", "/api/travellings", "/api/keyframes", "/api/backup", "/api/restore", "/api/select_game", "/api/forget_game", "/api/note_add", "/api/note_delete", "/api/notes_location", "/api/modrev_install"):
            self._send(404, b"not found", "text/plain")
            return
        # local only: never accept commands from another host, nor from another site open in the local browser
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            self._send(403, json.dumps({"error": "local only"}).encode(), "application/json")
            return
        if not self._host_ok() or not self._post_ok():
            return
        if u.path == "/api/activity":
            try:
                line, quiet, town, feats, refresh = None, False, None, None, False
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if 0 < n <= 1024:
                        body = json.loads(self.rfile.read(n) or b"{}") or {}
                        line, quiet, town = body.get("line"), body.get("quiet") is True, body.get("town")
                        feats, refresh = body.get("features"), body.get("refresh") is True
                except (ValueError, AttributeError):
                    line, quiet, town, feats, refresh = None, False, None, None, False
                res = write_activity(line, quiet, town, feats, refresh)
                self._send(200, json.dumps({"ok": True, **res}).encode(), "application/json; charset=utf-8")
            except (ValueError, OSError) as e:
                self._send(200, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json; charset=utf-8")
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0 or n > POST_MAX_BYTES:  # negative = read until the client hangs up, huge = all into memory
                raise ValueError(f"request body must be 0..{POST_MAX_BYTES} bytes")
            body = json.loads(self.rfile.read(n) or b"{}")
            if u.path in ("/api/views", "/api/travellings"):
                res = (edit_views if u.path == "/api/views" else edit_travellings)(body if isinstance(body, dict) else {})
                self._send(200, json.dumps({"ok": True, **res}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                return
            if u.path in ("/api/backup", "/api/restore", "/api/select_game", "/api/forget_game", "/api/keyframes", "/api/note_add", "/api/note_delete", "/api/notes_location", "/api/modrev_install"):
                fn = {"/api/backup": make_backup, "/api/restore": restore_backup, "/api/select_game": select_game, "/api/forget_game": forget_game, "/api/keyframes": write_keyframes, "/api/note_add": add_note, "/api/note_delete": delete_note, "/api/notes_location": set_notes_location, "/api/modrev_install": install_mod_revision}[u.path]
                res = fn(body if isinstance(body, dict) else {})
                self._send(200, json.dumps({"ok": True, **res}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                return
            if not _live_state()["fresh"]:
                raise ValueError("the game is not running: nothing to command")
            res = write_command(str(body.get("cmd", "")), body.get("args") or {})
            console.say(f"command -> game: {body.get('cmd')} {json.dumps(body.get('args') or {})}", "info")
            self._send(200, json.dumps({"ok": True, **res}).encode(), "application/json; charset=utf-8")
        except (ValueError, TypeError, zipfile.BadZipFile) as e:
            self._send(400, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json; charset=utf-8")
        except sqlite3.Error as e:  # no database yet, or the collector holds it: same answer as the GET routes
            self._send(503, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json; charset=utf-8")
        except OSError as e:
            self._send(500, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json; charset=utf-8")


def main(argv=None) -> int:
    global DB_PATH, CMD_DIR, CMD_DISABLED, CMD_DIR_FIXED, SERVER_PORT
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=None, help="SQLite database (default: db/tf3_dashboard.db or config.json)")
    ap.add_argument("--port", type=int, default=None, help="HTTP port (default: 8765 or config.json)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--cmd-dir", type=Path, default=None, help="folder where the command file is written for the mod (default: the folder of the mod's live file)")
    ap.add_argument("--no-cmd", action="store_true", help="disable dashboard -> game commands")
    args = ap.parse_args(argv)
    DB_PATH = tf3paths.db_path(args.db)
    tf3paths.apply_pending_restore(DB_PATH, say=lambda m: console.say(m, "warn"))  # whichever of collector/server starts first does it
    port = tf3paths.port(args.port)
    SERVER_PORT = port
    if args.host.strip("[]") not in ("", "0.0.0.0", "::"):  # a wildcard names no host a browser would use
        ALLOWED_HOSTS.add(args.host.strip("[]").lower())
    CMD_DISABLED = bool(args.no_cmd)
    CMD_DIR_FIXED = bool(args.cmd_dir or tf3paths.load_config().get("export_dir") or os.environ.get("TF3_EXPORT_DIR"))
    CMD_DIR = None if CMD_DISABLED else tf3paths.export_dir(args.cmd_dir)
    console.banner(f"TF3 Dashboard server {VERSION}", f"database: {DB_PATH}",
                   f"commands -> {'disabled' if CMD_DISABLED else CMD_DIR or '(game folder not found yet, will retry on first command)'}")
    for w in tf3paths.sync_warning(DB_PATH):
        console.say(w, "warn")
    for d in tf3paths.ensure_export_dir(args.cmd_dir):  # the game may not create its export folder itself
        console.say(f"created {d} for the game to write into", "ok")
    if not DB_PATH.exists():
        console.say("database not found yet (the collector creates it at the first snapshot)", "wait")
    try:
        srv = ThreadingHTTPServer((args.host, port), Handler)
    except OSError as e:
        console.say(f"cannot listen on port {port}: {e}", "error")
        return 1
    console.say(f"open http://{args.host}:{port}/ in your browser (full screen on the second monitor: F11)", "ok")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
