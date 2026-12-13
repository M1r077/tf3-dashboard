"""TF3 Dashboard collector: watches <userdata>/heightmaps/tf3dash_live.lua written by the
tf3_dashboard_export mod, parses it and stores everything in a SQLite database.

Usage:
    python collector.py                       # watch, default paths
    python collector.py --once                # import the current file once and exit
    python collector.py --db D:/path/tf3.db --live "C:/.../heightmaps/tf3dash_live.lua"
    python collector.py --status              # print a short summary of the database

No third-party dependency (stdlib only).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import console  # noqa: E402
import heightmap  # noqa: E402
import luatable  # noqa: E402
import tf3paths  # noqa: E402

VERSION = tf3paths.version()
SCHEMA_SQL = Path(__file__).resolve().parent / "schema.sql"
ERROR_LOG = tf3paths.DATA_DIR / "db" / "collector_errors.log"



def _ymd(d) -> str | None:
    """[year, month, day] from the mod -> "Y-M-D"."""
    if isinstance(d, list) and len(d) == 3 and all(isinstance(x, (int, float)) for x in d):
        return "%d-%d-%d" % tuple(int(x) for x in d)
    return None

def iso(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts if ts is not None else time.time()).isoformat(timespec="seconds")


_instance_lock_fh = None  # kept open for the life of the process: the OS releases the lock when it dies


def acquire_instance_lock(db_path: Path) -> int | None:
    """One collector per database. Locks <db>.lock (an OS file lock, so a killed process never leaves a stale
    lock behind) and writes our PID in it. Returns None when acquired, else the PID written by the holder
    (0 when unreadable)."""
    global _instance_lock_fh
    path = db_path.with_name(db_path.name + ".lock")
    fh = open(path, "a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt  # byte-range lock, mandatory on Windows: lock one byte far past the PID so the holder's
            fh.seek(4096)  # PID stays readable by the process that lost
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            fh.seek(0)
            other = int((fh.read() or "0").strip() or 0)
        except (OSError, ValueError):
            other = 0
        fh.close()
        return other
    fh.seek(0); fh.truncate(); fh.write(str(os.getpid())); fh.flush()
    _instance_lock_fh = fh
    return None


def g(d: Any, *keys: str, default: Any = None) -> Any:
    """Safe nested get on dict/list parsed from Lua."""
    cur = d
    for k in keys:
        if isinstance(cur, dict):
            cur = cur.get(k)
        else:
            return default
        if cur is None:
            return default
    return cur


def b(v: Any) -> int | None:
    if v is None:
        return None
    return 1 if v else 0


def xyz(p: Any) -> tuple[Any, Any, Any]:
    if isinstance(p, dict):
        return p.get("x"), p.get("y"), p.get("z")
    return None, None, None


def clean_enum(v: Any) -> Any:
    """The mod writes tostring(value) for unknown enum values -> "nil" means unknown."""
    if v in (None, "nil", ""):
        return None
    return v


def hz_to_headway(hz: Any) -> float | None:
    """Game reports line frequency in Hz (departures per second); store seconds between departures."""
    try:
        hz = float(hz)
    except (TypeError, ValueError):
        return None
    if hz <= 0:
        return None
    return 1.0 / hz


def _epoch(iso_str: str) -> float:
    """ISO local time (as written by iso()) -> unix seconds."""
    return dt.datetime.fromisoformat(iso_str).timestamp()


def _local_offset() -> int:
    """Seconds to subtract from strftime('%s', local_iso) to get the true epoch (SQLite assumes UTC)."""
    now = time.time()
    return int(round(now - dt.datetime.fromtimestamp(now).replace(tzinfo=dt.timezone.utc).timestamp())) * -1


# every INSERT names its columns: a database created by an older companion may carry extra or fewer columns
# (migrations add them), and a positional VALUES list then fails on every slow cycle (0.6.1 -> 0.6.3: boosters)
TOWN_STATE_COLS = ("snapshot_id, town_id, development_active, cap_res, cap_com, cap_ind, used_res, used_com, used_ind, stations, "
                   "noise_db, pollution_db, area_km2, line_usage, traffic_speed, reach_com_private, reach_com_public, reach_ind_private, "
                   "reach_ind_public, hap_inside_unhappy, hap_inside_total, hap_car_unhappy, hap_car_total, hap_walk_unhappy, hap_walk_total, "
                   "hap_to_res_unhappy, hap_to_res_total, hap_to_nonres_unhappy, hap_to_nonres_total, hap_from_res_unhappy, hap_from_res_total, "
                   "hap_from_nonres_unhappy, hap_from_nonres_total")


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def as_list(v: Any) -> list:
    if v is None:
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, dict):
        return list(v.values())
    return [v]


def _bool(v: Any) -> int | None:
    """Lua boolean -> 0/1 (None stays None)."""
    if v is None:
        return None
    return 1 if v else 0


def _merge_terminals(numbering: list, detail_json: str | None) -> str | None:
    """Terminals of a stop = the numbering of this cycle (n, station, terminal: the station may have been rebuilt) plus
    the detail fields the line detail file stored earlier for the same station:terminal (mod rev 30+)."""
    if not numbering:
        return None
    try:
        old = {f"{x.get('station')}:{x.get('terminal')}": x for x in (json.loads(detail_json) if detail_json else []) if isinstance(x, dict)}
    except (TypeError, ValueError):
        old = {}
    out = []
    for t in numbering:
        d = old.get(f"{t.get('station')}:{t.get('terminal')}")
        out.append({**d, **t} if d else t)
    return json.dumps(out)


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        # 30 s busy timeout: a backup from the dashboard or a VACUUM may hold the file for a few seconds
        self.con = sqlite3.connect(str(db_path), timeout=30)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA_SQL.read_text(encoding="utf-8"))
        self._migrate()
        self._game_cache: dict[str, int] = {}
        self._last_slow_seq: dict[int, int] = {}
        self._last_features: dict[int, tuple] = {}  # game -> (json, received_at) of the last stored feature switches
        self._schema: int | float | None = None  # mod export schema of the snapshot being ingested
        self.note: str | None = None  # one-line event for the console (set by ingest, printed by the loop)

    # columns added after the first release; CREATE TABLE IF NOT EXISTS does not add them to old DBs
    MIGRATIONS = (
        ("game", "lang", "TEXT"),
        ("game", "units", "TEXT"),           # "imperial" / "metric": the game's distance and speed option (mod rev 32)
        ("snapshot", "accept_commands", "INTEGER"),
        ("snapshot", "cmd_ack", "TEXT"),
        ("vehicle", "icon_type", "TEXT"),
        ("vehicle", "model", "TEXT"),
        ("cargo_type", "key", "TEXT"),
        ("vehicle", "model_key", "TEXT"),
        ("vehicle", "parts", "TEXT"),
        ("vehicle", "purchase_time", "INTEGER"),  # game time the earliest part was bought (mod rev 34+)
        ("vehicle", "lifespan", "INTEGER"),  # lifespan of that part, same unit (mod rev 34+)
    ("vehicle", "purchase_date", "TEXT"),  # calendar date of purchase_time, "Y-M-D" (mod rev 35+)
        ("line", "custom_filters", "INTEGER"),
        ("line", "reservation_priority", "REAL"),
        ("line_stop", "load_mode", "INTEGER"),
        ("company", "hq_x", "REAL"),
        ("company", "hq_y", "REAL"),
        ("company", "hq_id", "INTEGER"),
        ("line_stop", "min_wait", "REAL"),
        ("line_stop", "max_wait", "REAL"),
        ("line_stop", "max_add_wait", "REAL"),
        ("line_stop", "waypoints", "INTEGER"),
        ("line_stop", "force_unload", "INTEGER"),
        ("line_stop", "no_load", "TEXT"),
        ("line_stop", "max_load", "TEXT"),
        ("line_stop", "terminals", "TEXT"),
        ("line_stop", "alternatives", "TEXT"),
        ("line_stop", "waiting", "TEXT"),
        ("station", "is_pax", "INTEGER"),
        ("depot", "x", "REAL"),
        ("depot", "y", "REAL"),
        ("snapshot", "camera", "TEXT"),
        ("snapshot", "cost", "TEXT"),
        ("snapshot", "features", "TEXT"),
        ("vehicle_state", "cargo", "TEXT"),  # {"<cargo id>": count} of what is on board
        ("vehicle", "capacities", "TEXT"),   # {"<cargo id>": capacity} = what the vehicle can carry
        ("game", "label", "TEXT"),           # "<first town> · <year first seen>", to tell saves apart in the UI
        ("game", "last_game_day", "INTEGER"),  # year*10000+month*100+day of the last snapshot (kept for the UI)
        ("vehicle", "top_speed", "INTEGER"),   # km/h, the slowest part of the consist (model metadata)
        ("industry_cargo", "stock", "INTEGER"),    # the pile now
        ("industry_cargo", "capacity", "INTEGER"),
        ("game", "reloads", "TEXT"),         # JSON [{at, from_day, to_day, game_time_ms, deleted}]: each reload of an older save
        ("agg_vehicle_min", "game_time_ms", "INTEGER"),  # simulation clock of the minute, like the other aggregates
        ("agg_meta", "thin_until", "TEXT"),  # slow snapshots older than this are thinned to one per game day
        ("industry_state", "boosters", "TEXT"),  # 0.6.1 added it to the schema but not here: pre-0.6.1 databases lost every slow cycle since
        ("station_state", "waiting", "TEXT"),  # JSON [{cargo_type, cargo, total, bad}] what waits at the station (mod rev 15+)
        ("station", "catch", "TEXT"),  # JSON [{entity, stock_list, kind}] stock lists in the station's catchment area (mod rev 16+)
        ("line", "gone", "INTEGER"),  # snapshot in which a line stopped being exported (deleted in game); NULL = alive
        ("line_stop", "gone", "INTEGER"),
        ("line_stop", "loadable", "TEXT"),  # JSON cargo ids the stop can load, as the game's cargo filter window (mod rev 34+, line detail)  # 1 = the stop's station was bulldozed, the line still lists it (mod rev 17+)
        ("station", "gone", "INTEGER"),  # snapshot in which a station stopped being exported (bulldozed); NULL = alive
        ("industry", "gone", "INTEGER"),  # same for an industry (closed and removed from the map)
        ("depot", "gone", "INTEGER"),  # same for a depot
        ("line_state", "balance_year", "INTEGER"),  # income - running costs over the last 12 months (mod rev 23+)
        ("line_finance", "label", "TEXT"),  # the engine's column label of a yearly line finance point
        ("industry", "is_warehouse", "INTEGER"),  # 1 = a warehouse (WAREHOUSE component, mod rev 29+), exported in the industries section
    )

    # one-shot data fixes, tracked with PRAGMA user_version
    DATA_VERSION = 3

    def _migrate(self):
        # tables whose layout changed before any release and that the mod rewrites in full on its next file: when the
        # stored layout lacks a column of the current schema, drop and recreate (nothing is lost)
        for table, must_have in (("finance_journal", "view"), ("finance_journal_col", "view")):
            cols = {r["name"] for r in self.con.execute(f"PRAGMA table_info({table})")}
            if cols and must_have not in cols:
                self.con.execute(f"DROP TABLE {table}")
        self.con.executescript(SCHEMA_SQL.read_text(encoding="utf-8"))
        for table, col, typ in self.MIGRATIONS:
            cols = {r["name"] for r in self.con.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        self.added_columns = self._sync_columns()
        v = self.con.execute("PRAGMA user_version").fetchone()[0]
        if v < 1:
            # mod schema 1 exported line capacities with cargo ids off by one (+1): the engine returns a
            # dense per-cargo array that Lua reads 1-based. Shift stored rows back and drop the phantom
            # "all zero" rows that the old mod exported for every cargo type.
            self.con.execute("DELETE FROM line_capacity WHERE IFNULL(used,0)=0 AND IFNULL(capacity,0)=0")
            self.con.execute("UPDATE line_capacity SET cargo_id = cargo_id - 1")
            self.con.execute("PRAGMA user_version = 1")
        if v < 3:
            # one timeline per save, like the game: measurements taken after a point the player later reloaded
            # belong to a branch that no longer exists. Drop them once for what was recorded before this rule.
            n = 0
            for row in self.con.execute("SELECT game_id FROM game").fetchall():
                n += self._drop_dead_branches(row["game_id"])
            # per-vehicle minutes recorded before this version: take the clock of the fleet minute (same bucket)
            self.con.execute("""UPDATE agg_vehicle_min SET game_time_ms = (SELECT f.game_time_ms FROM agg_fleet_min f
                                WHERE f.game_id=agg_vehicle_min.game_id AND f.bucket=agg_vehicle_min.bucket) WHERE game_time_ms IS NULL""")
            self.con.execute("PRAGMA user_version = 3")
            self.con.commit()
        if v < 4:
            # columns the dashboard never showed (audit of 0.6.1): stop carrying them
            self._drop_columns()
            for view in ("v_line_latest", "v_vehicle_latest", "v_alert_latest"):
                self.con.execute(f"DROP VIEW IF EXISTS {view}")
            self.con.execute("DROP VIEW IF EXISTS v_finance_series")
            self.con.executescript(SCHEMA_SQL.read_text(encoding="utf-8"))  # recreate the trimmed view
            self.con.execute("PRAGMA user_version = 4")
            self.con.commit()
        self.con.commit()  # space freed by a migration is reclaimed by compact() on its next pass

    @staticmethod
    def schema_columns(sql: str | None = None) -> dict[str, dict[str, str]]:
        """{table: {column: declared type}} read from schema.sql. Uses an in-memory database so SQLite does the
        parsing: what CREATE TABLE declares is exactly what PRAGMA table_info reports."""
        mem = sqlite3.connect(":memory:")
        mem.executescript(sql if sql is not None else SCHEMA_SQL.read_text(encoding="utf-8"))
        out = {}
        for (name,) in mem.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            out[name] = {r[1]: r[2] for r in mem.execute(f"PRAGMA table_info({name})")}
        mem.close()
        return out

    def _sync_columns(self) -> list[tuple[str, str]]:
        """Safety net behind MIGRATIONS: any column that schema.sql declares and the database lacks is added
        (ALTER TABLE ADD COLUMN, nullable). 0.6.1 added industry_state.boosters to the schema and forgot the
        migration: on older databases every slow insert failed for three releases. With this, a forgotten entry
        costs a console line instead of the history. Returns what was added."""
        added = []
        for table, want in self.schema_columns().items():
            have = {r["name"] for r in self.con.execute(f"PRAGMA table_info({table})")}
            if not have:
                continue  # the table itself is created by the CREATE TABLE IF NOT EXISTS above
            for col, typ in want.items():
                if col not in have:
                    try:
                        self.con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ or ''}".rstrip())
                    except sqlite3.OperationalError as e:
                        # NOT NULL without default, or a key column: cannot be added in place. Better to stop here
                        # with the reason than to fail on every insert
                        raise RuntimeError(f"database {self.db_path} lacks {table}.{col} and it cannot be added ({e}): "
                                           f"a migration is missing in collector.py") from e
                    added.append((table, col))
        return added

    # (table, column) pairs removed by the 0.6.1 audit; dropped from databases created before it
    DROPPED = (
        ("game", "player_entity"), ("game", "note"),
        ("snapshot", "slow_seq"), ("snapshot", "tick"), ("snapshot", "update_count"),
        ("finance", "bank_balance"), ("company", "oldest_vehicle"),
        ("vehicle", "first_seen"), ("vehicle_state", "z"), ("vehicle_state", "doors_open"), ("vehicle_state", "depot_id"),
        ("line", "first_seen"), ("line", "last_seen"),
        ("line_stop", "slow_seq"), ("line_stop", "destroy_for_config_change"), ("line_stop", "destroy_for_refresh"),
        ("station", "construction"), ("station", "z"), ("station", "first_seen"), ("station", "last_seen"),
        ("town", "z"), ("town", "first_seen"), ("town", "last_seen"),
        ("town_state", "buildings"), ("town_state", "congestion_levels"), ("town_state", "hap_building_unhappy"), ("town_state", "hap_building_total"),
        ("town_supply", "v3"),
        ("industry", "z"), ("industry", "first_seen"), ("industry", "last_seen"), ("industry_state", "upgrade_progress"),
        ("depot", "first_seen"), ("depot", "last_seen"),
        ("alert", "z"), ("alert", "detail"),
        ("agg_fleet_min", "vehicles"), ("agg_fleet_min", "to_depot"), ("agg_fleet_min", "stuck"),
        ("agg_vehicle_min", "x"), ("agg_vehicle_min", "y"),
        ("agg_finance_min", "balance"), ("agg_finance_min", "loan"), ("agg_finance_min", "earnings_ytd"),
        ("geo", "edge_count"), ("geo", "water_count"),
    )

    def _drop_columns(self) -> None:
        # views that mention a column block its removal: drop them first, the schema script recreates them
        for view in ("v_latest_snapshot", "v_finance_series", "v_line_latest", "v_vehicle_latest", "v_alert_latest"):
            self.con.execute(f"DROP VIEW IF EXISTS {view}")
        for table, col in self.DROPPED:
            cols = {r["name"] for r in self.con.execute(f"PRAGMA table_info({table})")}
            if col in cols:
                self.con.execute(f"ALTER TABLE {table} DROP COLUMN {col}")

    def _drop_dead_branches(self, gid: int) -> int:
        """Walk the snapshots of a game from the latest backwards and delete every one whose simulation clock is
        ahead of a later snapshot (recorded, then abandoned by a reload). Returns the number deleted."""
        rows = self.con.execute("SELECT snapshot_id, game_time_ms FROM snapshot WHERE game_id=? AND game_time_ms IS NOT NULL ORDER BY snapshot_id DESC", (gid,)).fetchall()
        floor, dead = None, []
        for r in rows:
            if floor is not None and r["game_time_ms"] > floor:
                dead.append(r["snapshot_id"])
            else:
                floor = r["game_time_ms"]
        for chunk in _chunks(dead, 500):
            marks = ",".join("?" * len(chunk))
            self.con.execute(f"DELETE FROM snapshot WHERE snapshot_id IN ({marks})", chunk)
        # the per-minute aggregates carry the clock too: same walk, by minute; the dead minutes are removed from the
        # three aggregate tables (per-vehicle minutes older than this version have no clock and stay)
        aggs = self.con.execute("SELECT bucket, game_time_ms FROM agg_finance_min WHERE game_id=? AND game_time_ms IS NOT NULL ORDER BY bucket DESC", (gid,)).fetchall()
        floor, dead_min = None, []
        for r in aggs:
            if floor is not None and r["game_time_ms"] > floor:
                dead_min.append(r["bucket"])
            else:
                floor = r["game_time_ms"]
        for chunk in _chunks(dead_min, 500):
            marks = ",".join("?" * len(chunk))
            for table in ("agg_fleet_min", "agg_finance_min", "agg_vehicle_min"):
                self.con.execute(f"DELETE FROM {table} WHERE game_id=? AND bucket IN ({marks})", [gid, *chunk])
        return len(dead) + len(dead_min)

    # ------------------------------------------------------------ game
    def game_id(self, snap: dict, now: str) -> int:
        player = snap.get("player")
        # a "game" = a player entity id; TF3 reuses small ids across saves, so also fold in the year of
        # the first snapshot seen in this process. Good enough to separate sessions in the dashboard.
        key = f"player:{player}"
        if key in self._game_cache:
            gid = self._game_cache[key]
            self.con.execute("UPDATE game SET last_seen=? WHERE game_id=?", (now, gid))
            return gid
        row = self.con.execute("SELECT game_id FROM game WHERE key=?", (key,)).fetchone()
        if row:
            gid = row["game_id"]
            self.con.execute("UPDATE game SET last_seen=? WHERE game_id=?", (now, gid))
        else:
            cur = self.con.execute(
                "INSERT INTO game(key, first_seen, last_seen) VALUES (?,?,?)", (key, now, now)
            )
            gid = cur.lastrowid
        self._game_cache[key] = gid
        return gid

    def _track_reload(self, gid: int, sid: int, t: dict, now: str) -> None:
        """One timeline per save, the way the game keeps its own history. The simulation clock (game_time_ms) only
        goes backwards when the player reloads an older savegame; everything recorded beyond that point was a branch
        the player abandoned, so it is deleted (snapshot children cascade, aggregates by their clock). The reload is
        logged in game.reloads for the date tile. The same key (player entity) is reused for every load of a save."""
        gt = t.get("game_time_ms")
        if not isinstance(gt, (int, float)):
            return
        prev = self.con.execute("SELECT game_time_ms FROM snapshot WHERE game_id=? AND snapshot_id<? AND game_time_ms IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1", (gid, sid)).fetchone()
        y, m, d = t.get("year"), t.get("month"), t.get("day")
        day = int(y) * 10000 + int(m) * 100 + int(d) if all(isinstance(v, (int, float)) for v in (y, m, d)) else None
        if prev and prev["game_time_ms"] > gt:
            row = self.con.execute("SELECT last_game_day, reloads FROM game WHERE game_id=?", (gid,)).fetchone()
            deleted = self.con.execute("DELETE FROM snapshot WHERE game_id=? AND snapshot_id<? AND game_time_ms > ?", (gid, sid, gt)).rowcount
            for table in ("agg_fleet_min", "agg_finance_min", "agg_vehicle_min"):
                self.con.execute(f"DELETE FROM {table} WHERE game_id=? AND game_time_ms > ?", (gid, gt))
            try:
                reloads = json.loads(row["reloads"]) if row and row["reloads"] else []
            except ValueError:
                reloads = []
            reloads.append({"at": now, "from_day": row["last_game_day"] if row else None, "to_day": day,
                            "game_time_ms": int(gt), "deleted": deleted})
            self.con.execute("UPDATE game SET reloads=? WHERE game_id=?", (json.dumps(reloads[-20:]), gid))
            back = (prev["game_time_ms"] - gt) / 1000
            self.note = f"savegame reloaded ({back:.0f} s of simulation back): {deleted} snapshots of the abandoned branch removed"
        if day is not None:
            self.con.execute("UPDATE game SET last_game_day=? WHERE game_id=? AND IFNULL(last_game_day,-1)<>?", (day, gid, day))

    def _label_game(self, gid: int, towns: Any) -> None:
        """game.label = '<first town> · <first seen year>' once towns are known (slow section)."""
        if self.con.execute("SELECT label FROM game WHERE game_id=?", (gid,)).fetchone()["label"]:
            return
        names = [g(x, "name") for x in as_list(towns) if isinstance(g(x, "name"), str)]
        if not names:
            return
        row = self.con.execute("SELECT first_seen FROM game WHERE game_id=?", (gid,)).fetchone()
        self.con.execute("UPDATE game SET label=? WHERE game_id=?", (f"{sorted(names)[0]} · {row['first_seen'][:10]}", gid))

    # ------------------------------------------------------------ ingest
    def ingest_geo(self, snap: dict, geo: dict) -> bool:
        """Store the map geography written by the mod (tf3dash_geo.lua) for the game `snap` belongs to.
        One row per game, replaced on every new file; skipped when geo_seq did not change. Returns True when stored."""
        gid = self.game_id(snap, iso())
        water = [as_list(w) for w in as_list(geo.get("water"))]
        edges = [as_list(e) for e in as_list(geo.get("edges"))]
        # the mod's geo_seq restarts at 1 on every load: the row's own sequence is what the browser caches on, so
        # it just increments per stored file (the caller only passes files whose mtime changed)
        data = {"bounds": as_list(geo.get("bounds")) or None, "tiles": as_list(geo.get("tiles")) or None,
                "water_level": geo.get("water_level"), "water": water, "edges": edges,
                # land/water grid (run lengths per row, north first) + coarse heights: see the mod's geoGridStep
                "grid": as_list(geo.get("grid")) or None, "water_rows": as_list(geo.get("water_rows")),
                "heights": as_list(geo.get("heights")), "height_every": geo.get("height_every"),
                "height_range": as_list(geo.get("height_range")) or None,
                # shore refinement: [col, row, mask] per boundary cell, mask bit k = sub-cell k on water
                "shore": [as_list(s) for s in as_list(geo.get("shore"))], "shore_sub": geo.get("shore_sub")}
        import hashlib
        digest = hashlib.sha1(json.dumps(data, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
        row = self.con.execute("SELECT geo_seq, data FROM geo WHERE game_id=?", (gid,)).fetchone()
        # same content as last time (the mod rewrites its file on every load): keep the row and its sequence
        if row and json.loads(row["data"]).get("digest") == digest:
            return False
        seq = (row["geo_seq"] or 0) + 1 if row else 1
        data["geo_seq"], data["digest"] = seq, digest
        self.con.execute(
            "INSERT OR REPLACE INTO geo(game_id, geo_seq, received_at, data) VALUES (?,?,?,?)",
            (gid, seq, iso(), json.dumps(data, separators=(",", ":"))))
        self.con.commit()
        return True

    def ingest_line_paths(self, snap: dict, lp: dict) -> int:
        """Replace the line paths of the game `snap` belongs to with the mod's file. Returns the leg count."""
        gid = self.game_id(snap, iso())
        now = iso()
        rows = []
        for rec in as_list(lp.get("items")):
            if not isinstance(rec, dict):
                continue
            for leg in as_list(rec.get("legs")):
                edges = [int(e) for e in as_list(g(leg, "edges")) if isinstance(e, (int, float))]
                if g(rec, "line") is not None and g(leg, "stop") is not None and edges:
                    rows.append((gid, int(rec["line"]), int(leg["stop"]), json.dumps(edges, separators=(",", ":")), now))
        self.con.execute("DELETE FROM line_path WHERE game_id=?", (gid,))
        self.con.executemany("INSERT INTO line_path(game_id, line_id, stop_index, edges, received_at) VALUES (?,?,?,?,?)", rows)
        self.con.commit()
        return len(rows)

    def ingest_line_detail(self, snap: dict, ld: dict) -> int:
        """Merge tf3dash_line_detail.lua (mod rev 30+: the line opened on the dashboard, collected in one frame) into
        that line's stops: terminal details + overlength, waiting cargo. Returns the number of stops updated."""
        it = ld.get("item")
        if not isinstance(it, dict) or it.get("line") is None:
            return 0
        gid = self.game_id(snap, iso())
        lid = int(it["line"])
        n = 0
        for st in as_list(it.get("stops")):
            if not isinstance(st, dict) or st.get("stop_index") is None:
                continue
            row = self.con.execute("SELECT terminals FROM line_stop WHERE game_id=? AND line_id=? AND stop_index=?",
                                   (gid, lid, int(st["stop_index"]))).fetchone()
            if row is None:
                continue
            det = [x for x in as_list(st.get("terminals")) if isinstance(x, dict)]
            try:
                base = [x for x in (json.loads(row["terminals"]) if row["terminals"] else []) if isinstance(x, dict)]
            except (TypeError, ValueError):
                base = []
            # the stop's numbering from the last cycle stays authoritative (fall back on the detail's own when empty), but
            # stripped to n/station/terminal: the stored row also holds the previous detail, which must not win over this one
            numbering = [{k: x[k] for k in ("n", "station", "terminal") if k in x} for x in (base or det)]
            terms = _merge_terminals(numbering, json.dumps(det)) if numbering else None
            waiting = [x for x in as_list(st.get("waiting")) if isinstance(x, dict) and x.get("cargo_type") is not None]
            loadable = st.get("loadable")
            self.con.execute("UPDATE line_stop SET terminals=?, waiting=?, loadable=COALESCE(?, loadable) WHERE game_id=? AND line_id=? AND stop_index=?",
                             (terms, json.dumps([{"cargo_type": x["cargo_type"], "total": g(x, "total"), "bad": g(x, "bad")} for x in waiting]) if waiting else None,
                              json.dumps([x for x in as_list(loadable) if isinstance(x, (int, float))]) if loadable is not None else None,
                              gid, lid, int(st["stop_index"])))
            n += 1
        self.con.commit()
        return n

    def ingest_models(self, snap: dict, mf: dict) -> int:
        """Replace the vehicle model catalogue (tf3dash_models.lua) of the game `snap` belongs to: every model the
        game knows with the purchase window's figures, priced for the year the file was written for."""
        gid = self.game_id(snap, iso())
        now, year = iso(), mf.get("year")
        rows = []
        for it in as_list(mf.get("items")):
            if not isinstance(it, dict) or it.get("id") is None:
                continue
            caps = it.get("capacities")
            rows.append((gid, int(it["id"]), it.get("key"), it.get("name"), it.get("carrier"), it.get("category"), it.get("year_from"), it.get("year_to"),
                         it.get("top_speed"), it.get("power"), it.get("effort"), it.get("engine"), it.get("weight_empty"), it.get("weight_payload"),
                         it.get("capacity"), json.dumps(caps, separators=(",", ":")) if isinstance(caps, dict) and caps else None,
                         it.get("load_speed"), it.get("lifespan"), it.get("price"), year, now))
        self.con.execute("DELETE FROM vehicle_model WHERE game_id=?", (gid,))
        self.con.executemany("""INSERT INTO vehicle_model(game_id, model_id, key, name, carrier, category, year_from, year_to, top_speed, power, effort,
                                 engine, weight_empty, weight_payload, capacity, capacities, load_speed, lifespan, price, price_year, received_at)
                                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
        self.con.commit()
        return len(rows)

    def ingest_journal(self, snap: dict, jf: dict) -> int:
        """Replace the game's accounting journal views (tf3dash_journal.lua) for the game `snap` belongs
        to. Returns the number of columns stored over both views."""
        j = jf.get("journal")
        if not isinstance(j, dict):
            return 0
        gid = self.game_id(snap, iso())
        now = iso()
        year = j.get("year")
        total = 0
        for view in ("window", "history"):
            tab = j.get(view)
            if not isinstance(tab, dict):
                continue
            periods = [str(p) for p in as_list(tab.get("periods"))]
            count = len(periods)
            rows: list[tuple] = []

            def series(kind: str, carrier: int, key: str, vals: Any) -> None:
                for i, v in enumerate(as_list(vals)[:count]):
                    if isinstance(v, (int, float)):
                        rows.append((gid, view, i, kind, carrier, key, int(v)))

            for carrier, by_key in (tab.get("transport") or {}).items():
                if isinstance(by_key, dict):
                    for key, vals in by_key.items():
                        series("transport", int(carrier), str(key), vals)
            for key, vals in (tab.get("investment") or {}).items():
                series("investment", -1, str(key), vals)
            for key, vals in (tab.get("other") or {}).items():
                series("other", -1, str(key), vals)
            for kind in ("loan", "interest", "loanBorrowing", "loanRepayment", "total", "balance"):
                if kind in tab:
                    series(kind, -1, "", tab[kind])
            self.con.execute("DELETE FROM finance_journal WHERE game_id=? AND view=?", (gid, view))
            self.con.execute("DELETE FROM finance_journal_col WHERE game_id=? AND view=?", (gid, view))
            self.con.executemany(
                "INSERT INTO finance_journal(game_id, view, col, kind, carrier, key, amount) VALUES (?,?,?,?,?,?,?)", rows)
            self.con.executemany(
                "INSERT INTO finance_journal_col(game_id, view, col, label, received_at, game_year) VALUES (?,?,?,?,?,?)",
                [(gid, view, i, p, now, year) for i, p in enumerate(periods)])
            total += count
        # per-line yearly income / running costs (mod rev 23+): the engine keeps the full account, replace it whole
        lines = j.get("lines")
        if isinstance(lines, list) or isinstance(lines, dict):
            rows = []
            for ln in as_list(lines):
                if not isinstance(ln, dict) or not isinstance(ln.get("id"), (int, float)):
                    continue
                lid = int(ln["id"])
                for si, ser in enumerate(as_list(ln.get("series"))):
                    if isinstance(ser, dict) and isinstance(ser.get("xs"), str):
                        # mod rev 31+: { xs = "326,327,...", ys = "0,1368991,..." }, no per-point label (the
                        # server names the columns from the journal history)
                        xs, ys = ser["xs"].split(","), str(ser.get("ys") or "").split(",")
                        for k in range(min(len(xs), len(ys))):
                            try:
                                x, y = int(xs[k]), int(ys[k])
                            except ValueError:
                                continue
                            rows.append((gid, lid, si, k, x, None, y, now))
                        continue
                    for k, p in enumerate(as_list(ser)):
                        p = as_list(p)
                        if len(p) >= 2 and isinstance(p[1], (int, float)):
                            rows.append((gid, lid, si, k, p[0] if isinstance(p[0], (int, float)) else None,
                                         str(p[2]) if len(p) > 2 and p[2] not in (None, False) else None, int(p[1]), now))
            self.con.execute("DELETE FROM line_finance WHERE game_id=?", (gid,))
            self.con.executemany(
                "INSERT OR REPLACE INTO line_finance(game_id, line_id, series, idx, x, label, amount, received_at) VALUES (?,?,?,?,?,?,?,?)", rows)
        self.con.commit()
        return total
    def ingest(self, snap: dict) -> int | None:
        now = iso()
        real_time = iso(snap.get("real_time")) if isinstance(snap.get("real_time"), (int, float)) else now
        gid = self.game_id(snap, now)
        self._schema = snap.get("schema") if isinstance(snap.get("schema"), (int, float)) else 1
        t = snap.get("time") or {}
        seq = snap.get("seq")
        # skip exact duplicates (file not rewritten since last read)
        dup = self.con.execute(
            "SELECT snapshot_id FROM snapshot WHERE game_id=? AND seq=? AND real_time=?", (gid, seq, real_time)
        ).fetchone()
        if dup:
            return None
        ack = snap.get("cmd_ack")
        cam = snap.get("camera")  # {x, y, dist, angle, pitch, follow?}; absent with rev 6
        cost = snap.get("cost")  # cost gauge report, in one snapshot per minute (rev 24+)
        # feature switches (rev 25+): in every live.lua, stored when they change and every 5 minutes (the housekeeping
        # thins old snapshots; the server reads the newest stored one)
        feats = json.dumps(snap["features"], sort_keys=True) if isinstance(snap.get("features"), dict) else None
        if feats is not None:
            last = self._last_features.get(gid)
            if last and last[0] == feats and time.time() - last[1] < 300:
                feats = None
            else:
                self._last_features[gid] = (feats, time.time())
        cur = self.con.execute(
            """INSERT INTO snapshot(game_id, seq, real_time, received_at, game_time_ms, year, month, day,
               time_of_day_s, speed, millis_per_day, n_errors, accept_commands, cmd_ack, camera, cost, features)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (gid, seq, real_time, now, t.get("game_time_ms"), t.get("year"), t.get("month"),
             t.get("day"), t.get("time_of_day_sec"), t.get("speed"), t.get("millis_per_day"), len(as_list(snap.get("errors"))),
             b(snap.get("accept_commands")) if snap.get("accept_commands") is not None else None,
             json.dumps(ack) if isinstance(ack, dict) else None,
             json.dumps(cam) if isinstance(cam, dict) else None,
             json.dumps(cost) if isinstance(cost, dict) else None, feats),
        )
        sid = cur.lastrowid
        if isinstance(t.get("lang"), str) and t["lang"]:
            self.con.execute("UPDATE game SET lang=? WHERE game_id=? AND (lang IS NULL OR lang<>?)", (t["lang"], gid, t["lang"]))
        if t.get("units") in ("imperial", "metric"):
            self.con.execute("UPDATE game SET units=? WHERE game_id=? AND (units IS NULL OR units<>?)", (t["units"], gid, t["units"]))
        self._track_reload(gid, sid, t, now)
        for e in as_list(snap.get("errors")):
            self.con.execute("INSERT INTO snapshot_error(snapshot_id, section, error) VALUES (?,?,?)",
                             (sid, g(e, "section"), g(e, "error")))

        self._finance(sid, snap.get("finance"))
        self._alerts(sid, snap.get("alerts"))
        self._vehicles(sid, gid, now, snap.get("vehicles"))

        # slow sections: only store when freshly collected (slow_seq changed)
        slow_seq = snap.get("slow_seq")
        if slow_seq is not None and self._last_slow_seq.get(gid) != slow_seq:
            self._last_slow_seq[gid] = slow_seq
            self._cargo_types(gid, snap.get("cargo_types"))
            self._company(sid, snap.get("company"))
            # a section the mod reported as failed this cycle is incomplete: nothing may be marked gone from it
            failed = {g(e, "section") for e in as_list(snap.get("errors"))}
            self._lines(sid, gid, now, slow_seq, snap.get("lines"), "lines" not in failed)
            self._stations(sid, gid, now, snap.get("stations"), "stations" not in failed)
            self._towns(sid, gid, now, snap.get("towns"))
            self._label_game(gid, snap.get("towns"))
            self._industries(sid, gid, now, snap.get("industries"), "industries" not in failed)
            self._depots(sid, gid, now, snap.get("depots"), "depots" not in failed)
        self.con.commit()
        return sid

    # ------------------------------------------------------------ sections
    def _finance(self, sid: int, f: Any):
        if not isinstance(f, dict):
            return
        self.con.execute(
            "INSERT OR REPLACE INTO finance(snapshot_id, balance, loan, earnings_ytd, passengers_transported, cargo_transported) VALUES (?,?,?,?,?,?)",
            (sid, f.get("balance"), f.get("loan"), f.get("earnings_year_to_date"),
             f.get("passengers_transported"), f.get("cargo_transported")),
        )

    def _company(self, sid: int, c: Any):
        if not isinstance(c, dict):
            return
        self.con.execute(
            """INSERT OR REPLACE INTO company (snapshot_id, total_score, rail_vehicles, trams, road_vehicles, aircrafts, ships,
                   track_length_m, track_electric_m, bridge_length_m, tunnel_length_m, road_length_m, supplied_towns,
                   connected_industries, number_of_lines, total_stations, rail_stations, tram_stations, road_stations,
                   aircraft_stations, ship_stations, top_speed, top_length, total_assets, debt,
                   hq_x, hq_y, hq_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, c.get("totalScore"), c.get("railVehicles"), c.get("trams"), c.get("roadVehicles"), c.get("aircrafts"),
             c.get("ships"), c.get("trackTotalLength"), c.get("trackElectricLength"), c.get("bridgeTotalLength"),
             c.get("tunnelTotalLength"), c.get("roadTotalLength"), c.get("suppliedTowns"), c.get("connectedIndustries"),
             c.get("numberOfLines"), c.get("totalStations"), c.get("railStations"), c.get("tramStations"),
             c.get("roadStations"), c.get("aircraftStations"), c.get("shipStations"), c.get("topSpeed"),
             c.get("topLength"), c.get("totalAssets"), c.get("debt"),
             c.get("headquarterX"), c.get("headquarterY"), c.get("headquarterId")),
        )

    def _cargo_types(self, gid: int, cts: Any):
        for ct in as_list(cts):
            if isinstance(ct, dict) and ct.get("id") is not None:
                # name = localized display name (follows the game language); key = language-neutral id
                # from the resource file ("grain"), used by the dashboard for icons. Older mods don't send key.
                self.con.execute("""INSERT INTO cargo_type(game_id, cargo_id, name, key) VALUES (?,?,?,?)
                                    ON CONFLICT(game_id, cargo_id) DO UPDATE SET name=excluded.name, key=COALESCE(excluded.key, cargo_type.key)""",
                                 (gid, ct["id"], ct.get("name"), ct.get("key")))

    def _alerts(self, sid: int, a: Any):
        if not isinstance(a, dict):
            return
        ins = "INSERT INTO alert(snapshot_id, kind, entity_id, related_id, type_code, stop_index, amount, x, y) VALUES (?,?,?,?,?,?,?,?,?)"
        for p in as_list(a.get("line_problems")):
            x, y, _z = xyz(g(p, "pos"))
            self.con.execute(ins, (sid, "line_problem", g(p, "line"), None, g(p, "type"), None, None, x, y))
        for p in as_list(a.get("line_issues")):
            self.con.execute(ins, (sid, "line_issue", g(p, "line"), g(p, "cargo_type"), g(p, "type"), g(p, "stop"), None, None, None))
        for p in as_list(a.get("vehicle_problems")):
            for v in as_list(g(p, "vehicles")):
                self.con.execute(ins, (sid, "vehicle_problem", v, None, g(p, "type"), None, None, None, None))
        for p in as_list(a.get("blocked_trains")):
            self.con.execute(ins, (sid, "blocked_train", g(p, "train"), g(p, "blocked_by"), None, None, None, None, None))
        for v in as_list(a.get("no_path_vehicles")):
            self.con.execute(ins, (sid, "no_path_vehicle", v, None, None, None, None, None, None))
        for p in as_list(a.get("town_problems")):
            for tn in as_list(g(p, "towns")):
                self.con.execute(ins, (sid, "town_problem", tn, None, g(p, "type"), None, None, None, None))
        for p in as_list(a.get("closing_industries")):
            self.con.execute(ins, (sid, "closing_industry", g(p, "industry"), None, None, None, None, None, None))
        for p in as_list(a.get("thrown_away_cargo")):
            self.con.execute(ins, (sid, "thrown_away_cargo", g(p, "stock_list"), None, None, None, g(p, "amount"), None, None))

    def _vehicles(self, sid: int, gid: int, now: str, vs: Any):
        for v in as_list(vs):
            if not isinstance(v, dict) or v.get("id") is None:
                continue
            vid = v["id"]
            caps = v.get("capacities")
            self.con.execute(
                """INSERT INTO vehicle(game_id, vehicle_id, name, carrier, capacity, last_seen, icon_type, model, model_key, parts, capacities, top_speed, purchase_time, lifespan, purchase_date)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(game_id, vehicle_id) DO UPDATE SET name=COALESCE(excluded.name, vehicle.name),
                   carrier=COALESCE(excluded.carrier, vehicle.carrier), capacity=COALESCE(excluded.capacity, vehicle.capacity),
                   last_seen=excluded.last_seen,
                   icon_type=COALESCE(excluded.icon_type, vehicle.icon_type), model=COALESCE(excluded.model, vehicle.model),
                   model_key=COALESCE(excluded.model_key, vehicle.model_key), parts=COALESCE(excluded.parts, vehicle.parts),
                   capacities=COALESCE(excluded.capacities, vehicle.capacities), top_speed=COALESCE(excluded.top_speed, vehicle.top_speed),
                   purchase_time=COALESCE(excluded.purchase_time, vehicle.purchase_time), lifespan=COALESCE(excluded.lifespan, vehicle.lifespan),
                   purchase_date=COALESCE(excluded.purchase_date, vehicle.purchase_date)""",
                (gid, vid, v.get("name"), clean_enum(v.get("carrier")), v.get("capacity"), now,
                 clean_enum(v.get("icon_type")), v.get("model"), v.get("model_key"), v.get("parts"),
                 json.dumps(caps, separators=(",", ":")) if isinstance(caps, dict) and caps else None, v.get("top_speed"),
                 v.get("purchase_time"), v.get("lifespan"), _ymd(v.get("purchase_date"))),
            )
            x, y, _z = xyz(v.get("pos"))
            cargo = v.get("cargo")
            self.con.execute(
                """INSERT OR REPLACE INTO vehicle_state(snapshot_id, vehicle_id, line_id, state, stop_index, x, y, speed_ms, load,
                   maintenance, running_cost, value, user_stopped, no_path, days_in_depot, days_at_terminal, closest_town, cargo)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, vid, v.get("line"), clean_enum(v.get("state")), v.get("stop_index"), x, y, v.get("speed"), v.get("load"),
                 v.get("maintenance"), v.get("running_cost"), v.get("value"), b(v.get("user_stopped")), b(v.get("no_path")),
                 v.get("days_in_depot"), v.get("days_at_terminal"), v.get("closest_town"),
                 json.dumps(cargo, separators=(",", ":")) if isinstance(cargo, dict) and cargo else None),
            )

    def _lines(self, sid: int, gid: int, now: str, slow_seq: int, ls: Any, section_ok: bool = True):
        seen: list[int] = []
        for l in as_list(ls):
            if not isinstance(l, dict) or l.get("id") is None:
                continue
            lid = l["id"]
            seen.append(lid)
            c = l.get("color") or {}
            # gone=NULL on every pass: a line comes back alive when an older save is reloaded
            self.con.execute(
                """INSERT INTO line(game_id, line_id, name, color_r, color_g, color_b, transport_modes)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(game_id, line_id) DO UPDATE SET name=excluded.name, color_r=excluded.color_r, color_g=excluded.color_g,
                   color_b=excluded.color_b, transport_modes=excluded.transport_modes, gone=NULL""",
                (gid, lid, l.get("name"), c.get("x"), c.get("y"), c.get("z"), json.dumps(as_list(l.get("transport_modes")))),
            )
            q = l.get("quality") or {}
            self.con.execute(
                "INSERT OR REPLACE INTO line_state(snapshot_id, line_id, stops, vehicles, max_frequency, throughput, persons_on_line, pax_bad, pax_total, pax_avg_quality, cargo_bad, cargo_total, cargo_avg_quality, balance_year) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, lid, l.get("stops"), l.get("vehicles"), hz_to_headway(l.get("max_frequency")), l.get("throughput"), l.get("persons_on_line"),
                 q.get("pax_bad"), q.get("pax_total"), q.get("pax_avg"), q.get("cargo_bad"), q.get("cargo_total"), q.get("cargo_avg"),
                 int(l["balance_year"]) if isinstance(l.get("balance_year"), (int, float)) else None),
            )
            # mod schema 1 exported these cargo ids off by one (see _migrate)
            shift = -1 if (self._schema or 1) < 2 else 0
            for cap in as_list(l.get("capacity")):
                if isinstance(cap, dict) and cap.get("cargo_type") is not None and (cap.get("capacity") or cap.get("used")):
                    self.con.execute("INSERT OR REPLACE INTO line_capacity(snapshot_id, line_id, cargo_id, used, capacity) VALUES (?,?,?,?,?)",
                                     (sid, lid, cap["cargo_type"] + shift, cap.get("used"), cap.get("capacity")))
            stops = as_list(l.get("stop_list"))
            if stops:
                # mod rev 30+: terminal details, waiting cargo and overlength come from the line detail file (the line
                # opened on the dashboard), not from this cycle. Keep what it wrote when the stop still points at the
                # same station group; older mods send everything here and simply overwrite it.
                kept: dict[int, tuple] = {}
                if (self._schema or 0) >= 8:
                    for r in self.con.execute("SELECT stop_index, station_group, terminals, waiting FROM line_stop WHERE game_id=? AND line_id=?", (gid, lid)):
                        kept[r["stop_index"]] = (r["station_group"], r["terminals"], r["waiting"])
                self.con.execute("DELETE FROM line_stop WHERE game_id=? AND line_id=?", (gid, lid))
                for i, s in enumerate(stops, start=1):
                    no_load = as_list(g(s, "no_load")) if isinstance(s, dict) else []
                    max_load = as_list(g(s, "max_load")) if isinstance(s, dict) else []
                    terminals = [x for x in as_list(g(s, "terminals")) if isinstance(x, dict)] if isinstance(s, dict) else []
                    alternatives = [x for x in as_list(g(s, "alternatives")) if isinstance(x, dict)] if isinstance(s, dict) else []
                    waiting = [x for x in as_list(g(s, "waiting")) if isinstance(x, dict) and x.get("cargo_type") is not None] if isinstance(s, dict) else []
                    terminals_json = json.dumps(terminals) if terminals else None
                    waiting_json = json.dumps([{"cargo_type": x["cargo_type"] + shift, "total": g(x, "total"), "bad": g(x, "bad")} for x in waiting]) if waiting else None
                    k = kept.get(i)
                    if k is not None and k[0] == g(s, "station_group") and not g(s, "gone"):
                        terminals_json = _merge_terminals(terminals, k[1])
                        waiting_json = k[2]
                    self.con.execute(
                        """INSERT OR REPLACE INTO line_stop(game_id, line_id, stop_index, station_group, station, terminal, name,
                           load_mode, min_wait, max_wait, max_add_wait, waypoints, force_unload, no_load, max_load,
                           terminals, alternatives, waiting, gone)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (gid, lid, i, g(s, "station_group"), g(s, "station"), g(s, "terminal"), g(s, "name"),
                         g(s, "load_mode"), g(s, "min_wait"), g(s, "max_wait"), g(s, "max_add_wait"), g(s, "waypoints"),
                         _bool(g(s, "force_unload")),
                         json.dumps([x for x in no_load if isinstance(x, (int, float))]) if no_load else None,
                         json.dumps([{"cargo_type": g(m, "cargo_type"), "max": g(m, "max")} for m in max_load if isinstance(m, dict)]) if max_load else None,
                         terminals_json,
                         json.dumps([{"station": g(a, "station"), "terminal": g(a, "terminal")} for a in alternatives]) if alternatives is not None else None,
                         waiting_json,
                         1 if g(s, "gone") else None))  # station bulldozed, line still calls there (mod rev 17+)
            if isinstance(l, dict) and (l.get("custom_filters") is not None or l.get("reservation_priority") is not None):
                self.con.execute("UPDATE line SET custom_filters=?, reservation_priority=? WHERE game_id=? AND line_id=?",
                                 (_bool(l.get("custom_filters")), l.get("reservation_priority"), gid, lid))
        # the mod exports every line of the player each cycle: one that is missing was deleted in game (the lists kept
        # them forever, each under its default name "Line 1"). Marked, not deleted: the history keeps the name.
        gone = self._mark_gone("line", "line_id", sid, gid, seen, section_ok and ls is not None)
        if gone:
            self.con.execute(f"DELETE FROM line_stop WHERE game_id=? AND line_id IN ({','.join('?' * len(gone))})", (gid, *gone))

    def _mark_gone(self, table: str, key: str, sid: int, gid: int, seen: list, complete: bool) -> list:
        """Entities of this game not in the complete export of this cycle have left the game (bulldozed, closed and
        removed, deleted): stamp `gone` with the snapshot, keep the row so the history keeps the name and position.
        Nothing is marked when the section failed in the mod or its file is missing this cycle (complete=False)."""
        if not complete:
            return []
        marks = ",".join("?" * len(seen))
        where = f"game_id=? AND gone IS NULL{' AND ' + key + ' NOT IN (' + marks + ')' if seen else ''}"
        gone = [r[0] for r in self.con.execute(f"SELECT {key} FROM {table} WHERE {where}", (gid, *seen))]
        if gone:
            self.con.execute(f"UPDATE {table} SET gone=? WHERE game_id=? AND {key} IN ({','.join('?' * len(gone))})", (sid, gid, *gone))
        return gone

    def _stations(self, sid: int, gid: int, now: str, ss: Any, section_ok: bool = True):
        seen: list[int] = []
        for s in as_list(ss):
            if not isinstance(s, dict) or s.get("id") is None:
                continue
            seen.append(s["id"])
            x, y, _z = xyz(s.get("pos"))
            # catchables (mod rev 16+): stock lists the station can load from; changes only when something is built, so
            # it lives on the station row, not in the per-cycle state. Kept as-is when an older mod does not send it.
            catch = [x for x in as_list(s.get("catch")) if isinstance(x, dict) and x.get("stock_list") is not None]
            # gone=NULL on every pass: a station comes back when an older save is reloaded
            self.con.execute(
                """INSERT INTO station(game_id, station_id, name, town_id, station_group, is_cargo, is_pax, x, y, catch)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(game_id, station_id) DO UPDATE SET name=excluded.name, town_id=excluded.town_id, station_group=excluded.station_group,
                   is_cargo=excluded.is_cargo, is_pax=COALESCE(excluded.is_pax, station.is_pax), x=excluded.x, y=excluded.y,
                   catch=COALESCE(excluded.catch, station.catch), gone=NULL""",
                (gid, s["id"], s.get("name"), s.get("town"), s.get("station_group"), b(s.get("cargo")), None if s.get("pax") is None else b(s.get("pax")), x, y,
                 json.dumps([{"stock_list": x["stock_list"], "kind": "warehouse" if x.get("kind") == "warehouse" else "industry"} for x in catch], separators=(",", ":")) if "catch" in s else None),
            )
            waiting = as_list(s.get("waiting"))
            self.con.execute("INSERT OR REPLACE INTO station_state(snapshot_id, station_id, used, overflow, pool_capacity, terminal_capacity, lines, waiting) VALUES (?,?,?,?,?,?,?,?)",
                             (sid, s["id"], s.get("used"), s.get("overflow"), s.get("pool_capacity"), s.get("terminal_capacity"), s.get("lines"),
                              json.dumps(waiting, separators=(",", ":")) if waiting else None))
        self._mark_gone("station", "station_id", sid, gid, seen, section_ok and ss is not None)

    def _towns(self, sid: int, gid: int, now: str, ts: Any):
        def pair(p: Any) -> tuple[Any, Any]:
            return (g(p, "unhappy"), g(p, "total")) if isinstance(p, dict) else (None, None)

        for t in as_list(ts):
            if not isinstance(t, dict) or t.get("id") is None:
                continue
            tid = t["id"]
            x, y, _z = xyz(t.get("pos"))
            self.con.execute(
                """INSERT INTO town(game_id, town_id, name, x, y) VALUES (?,?,?,?,?)
                   ON CONFLICT(game_id, town_id) DO UPDATE SET name=excluded.name, x=excluded.x, y=excluded.y""",
                (gid, tid, t.get("name"), x, y),
            )
            usage = as_list(t.get("usage"))
            used = [g(u, "used") for u in usage] + [None] * 3
            h = t.get("happiness") or {}
            r = t.get("reach") or {}
            vals = [sid, tid, b(t.get("development_active")), t.get("cap_res"), t.get("cap_com"), t.get("cap_ind"),
                    used[0], used[1], used[2], t.get("stations"), t.get("noise_db"), t.get("pollution_db"),
                    t.get("area_km2"), t.get("line_usage"), t.get("traffic_speed"),
                    r.get("com_private"), r.get("com_public"), r.get("ind_private"), r.get("ind_public")]
            for k in ("inside", "by_car", "walking", "to_resident", "to_non_resident", "from_resident", "from_non_resident"):
                vals.extend(pair(h.get(k)))
            self.con.execute("INSERT OR REPLACE INTO town_state(" + TOWN_STATE_COLS + ") VALUES (" + ",".join("?" * len(vals)) + ")", vals)
            for sc in as_list(t.get("stock")):
                if isinstance(sc, dict) and sc.get("cargo_type") is not None:
                    self.con.execute("INSERT OR REPLACE INTO town_cargo(snapshot_id, town_id, cargo_id, stock, capacity) VALUES (?,?,?,?,?)",
                                     (sid, tid, sc["cargo_type"], sc.get("stock"), sc.get("capacity")))
            for sp in as_list(t.get("supply")):  # mod schema 3+
                if isinstance(sp, dict) and sp.get("cargo_type") is not None:
                    self.con.execute("INSERT OR REPLACE INTO town_supply(snapshot_id, town_id, land_use, cargo_id, v1, v2) VALUES (?,?,?,?,?,?)",
                                     (sid, tid, sp.get("land_use") or 0, sp["cargo_type"], sp.get("v1"), sp.get("v2")))
            for tl in as_list(t.get("top_lines")):
                if isinstance(tl, dict) and tl.get("line") is not None:
                    ru, rt = pair(tl.get("resident"))
                    nu, nt = pair(tl.get("non_resident"))
                    self.con.execute("INSERT OR REPLACE INTO town_top_line(snapshot_id, town_id, line_id, resident_unhappy, resident_total, nonresident_unhappy, nonresident_total) VALUES (?,?,?,?,?,?,?)", (sid, tid, tl["line"], ru, rt, nu, nt))

    def _industries(self, sid: int, gid: int, now: str, inds: Any, section_ok: bool = True):
        seen: list[int] = []
        for i in as_list(inds):
            if not isinstance(i, dict) or i.get("id") is None:
                continue
            iid = i["id"]
            seen.append(iid)
            x, y, _z = xyz(i.get("pos"))
            self.con.execute(
                """INSERT INTO industry(game_id, industry_id, name, construction, stock_list, max_level, x, y, is_warehouse)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(game_id, industry_id) DO UPDATE SET name=excluded.name, construction=excluded.construction,
                   stock_list=excluded.stock_list, max_level=excluded.max_level, x=excluded.x, y=excluded.y, is_warehouse=excluded.is_warehouse, gone=NULL""",
                (gid, iid, i.get("name"), i.get("construction"), i.get("stock_list"), i.get("max_level"), x, y, 1 if i.get("warehouse") else None),
            )
            self.con.execute(
                """INSERT OR REPLACE INTO industry_state(snapshot_id, industry_id, level, closure_time, manual, producing, boost_rule,
                   boost_persons, production_rating, thrown_away, boosters) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, iid, i.get("level"), i.get("closure_time"), b(i.get("manual")), b(i.get("producing")),
                 b(i.get("boost_rule")), b(i.get("boost_persons")), i.get("production_rating"), i.get("thrown_away"),
                 json.dumps(i["boosters"], separators=(",", ":")) if isinstance(i.get("boosters"), list) and i["boosters"] else None),
            )
            # piles: per (direction, cargo type) the amount lying there and the pile size; summed when an
            # industry has several stocks of the same cargo. Storage stocks count as "out" (a warehouse ships them).
            piles: dict = {}
            for p in as_list(i.get("stock")):
                if isinstance(p, dict) and p.get("cargo_type") is not None:
                    key = ("in" if p.get("kind") == "in" else "out", p["cargo_type"])
                    cur = piles.setdefault(key, [0, 0])
                    cur[0] += int(p.get("stock") or 0); cur[1] += int(p.get("capacity") or 0)
            for c in as_list(i.get("inputs")):
                if isinstance(c, dict) and c.get("cargo_type") is not None:
                    pile = piles.pop(("in", c["cargo_type"]), (None, None))
                    self.con.execute("INSERT OR REPLACE INTO industry_cargo(snapshot_id, industry_id, cargo_id, direction, produced_year, max_prod_year, shipped_year, consumed_year, max_cons_year, delivered_year, stock, capacity) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                     (sid, iid, c["cargo_type"], "in", None, None, None, c.get("consumed_year"), c.get("max_consumption_year"), c.get("delivered_year"), pile[0], pile[1]))
            for c in as_list(i.get("outputs")):
                if isinstance(c, dict) and c.get("cargo_type") is not None:
                    pile = piles.pop(("out", c["cargo_type"]), (None, None))
                    self.con.execute("INSERT OR REPLACE INTO industry_cargo(snapshot_id, industry_id, cargo_id, direction, produced_year, max_prod_year, shipped_year, consumed_year, max_cons_year, delivered_year, stock, capacity) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                     (sid, iid, c["cargo_type"], "out", c.get("produced_year"), c.get("max_production_year"), c.get("shipped_year"), None, None, None, pile[0], pile[1]))
            for (direction, ct), pile in piles.items():  # piles without a rule (warehouses, storage stocks)
                self.con.execute("INSERT OR REPLACE INTO industry_cargo(snapshot_id, industry_id, cargo_id, direction, produced_year, max_prod_year, shipped_year, consumed_year, max_cons_year, delivered_year, stock, capacity) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                 (sid, iid, ct, direction, None, None, None, None, None, None, pile[0], pile[1]))
        self._mark_gone("industry", "industry_id", sid, gid, seen, section_ok and inds is not None)

    def _depots(self, sid: int, gid: int, now: str, ds: Any, section_ok: bool = True):
        seen: list[int] = []
        for d in as_list(ds):
            if not isinstance(d, dict) or d.get("id") is None:
                continue
            seen.append(d["id"])
            x, y, _z = xyz(d.get("pos"))
            self.con.execute(
                """INSERT INTO depot(game_id, depot_id, name, carrier, x, y) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(game_id, depot_id) DO UPDATE SET name=excluded.name, carrier=excluded.carrier,
                   x=COALESCE(excluded.x, depot.x), y=COALESCE(excluded.y, depot.y), gone=NULL""",
                (gid, d["id"], d.get("name"), clean_enum(d.get("carrier")), x, y),
            )
            self.con.execute("INSERT OR REPLACE INTO depot_state(snapshot_id, depot_id, vehicles, incoming, maintenance_pool, pool_max, pool_avg) VALUES (?,?,?,?,?,?,?)",
                             (sid, d["id"], d.get("vehicles"), d.get("incoming"), d.get("maintenance_pool"), d.get("pool_max"), d.get("pool_avg")))
        self._mark_gone("depot", "depot_id", sid, gid, seen, section_ok and ds is not None)

    # ------------------------------------------------------------ retention / aggregation
    # detail (one row per snapshot) is kept for `detail_hours`; everything older is rolled up into the
    # agg_*_min tables (one row per real-time minute) and deleted. Slow sections (lines, towns, stations,
    # industries, depots: one row per ~30 s, ~20 KB per snapshot on a medium network) are thinned beyond
    # `detail_hours` to the last snapshot of each GAME day (calendar date of the snapshot: pauses and game
    # speed take care of themselves) and then kept for as long as the game exists in the database - the game
    # itself never forgets its logbooks either; `--forget-game` is the only purge. Per-vehicle minutes
    # (agg_vehicle_min, ~100 B x vehicles x minutes) are dropped after `vehicle_days`; the fleet and
    # finance minutes are a few hundred bytes each and are kept.
    def rollup(self, detail_hours: float = 2.0, vehicle_days: float = 7.0, say=None) -> dict:
        c = self.con
        stats = {"agg_minutes": 0, "deleted_snapshots": 0, "thinned_slow": 0, "vehicle_minutes": 0}
        now = time.time()
        for row in c.execute("SELECT game_id FROM game").fetchall():
            gid = row["game_id"]
            # 1) aggregate all closed minutes not yet aggregated (regardless of retention: cheap and keeps
            #    the aggregate series continuous so the UI can read detail + agg without a gap)
            meta = c.execute("SELECT agg_until, thin_until FROM agg_meta WHERE game_id=?", (gid,)).fetchone()
            agg_until = meta["agg_until"] if meta else 0
            last_closed = int(now // 60) * 60 - 60  # the current minute is still open
            if agg_until == 0:
                first = c.execute("SELECT MIN(real_time) t FROM snapshot WHERE game_id=?", (gid,)).fetchone()["t"]
                if first is None:
                    continue
                agg_until = int(_epoch(first) // 60) * 60 - 60
            if last_closed > agg_until:
                lo, hi = agg_until + 60, last_closed + 60  # buckets in [lo, hi)
                stats["agg_minutes"] += self._aggregate_range(gid, lo, hi)
                c.execute("INSERT INTO agg_meta(game_id, agg_until) VALUES (?,?) ON CONFLICT(game_id) DO UPDATE SET agg_until=excluded.agg_until", (gid, last_closed))
            # 2) delete detail snapshots older than detail_hours (CASCADE removes vehicle_state, finance, alert...)
            #    only if their minute has been aggregated. Slow-section rows ride on snapshots too, so keep the
            #    snapshot row itself when it carries slow data (thinned in step 3): we delete only the heavy
            #    children instead. A slow snapshot is one with a company row (what step 3 keys on) or line rows:
            #    a save without lines has no line_state at all, and its town / company history must survive too.
            cutoff = iso(now - detail_hours * 3600)
            cutoff_min = int((now - detail_hours * 3600) // 60) * 60
            if cutoff_min - 60 <= last_closed:
                old = [r["snapshot_id"] for r in c.execute(
                    "SELECT snapshot_id FROM snapshot WHERE game_id=? AND real_time < ? AND snapshot_id NOT IN (SELECT snapshot_id FROM line_state)"
                    " AND snapshot_id NOT IN (SELECT snapshot_id FROM company)",
                    (gid, cutoff)).fetchall()]
                if old:
                    for chunk in _chunks(old, 500):
                        marks = ",".join("?" * len(chunk))
                        c.execute(f"DELETE FROM snapshot WHERE snapshot_id IN ({marks})", chunk)
                    stats["deleted_snapshots"] += len(old)
                # snapshots that carry slow sections: drop their heavy fast children, keep the row
                c.execute("""DELETE FROM vehicle_state WHERE snapshot_id IN
                             (SELECT snapshot_id FROM snapshot WHERE game_id=? AND real_time < ?)""", (gid, cutoff))
                c.execute("""DELETE FROM alert WHERE snapshot_id IN
                             (SELECT snapshot_id FROM snapshot WHERE game_id=? AND real_time < ?)""", (gid, cutoff))
            # 3) thin slow sections older than detail_hours: of each game day (year, month, day of the snapshot)
            #    keep the latest snapshot of the whole game and delete the older ones in the window (CASCADE drops
            #    their line/town/station/industry/depot rows). Processed incrementally from thin_until, rounded to
            #    the minute, so each pass touches a bounded range; the game day in progress keeps its newest point.
            thin_cut = iso(int((now - detail_hours * 3600) // 60) * 60)
            thin_from = meta["thin_until"] if meta and meta["thin_until"] else None
            if thin_from is None or thin_from < thin_cut:
                # the game day straddling thin_until got a newer point since: re-scan the window's last day
                # too (cheap, it holds at most a handful of rows).
                lo = iso(_epoch(thin_from) - 86400) if thin_from else None
                lo_clause, lo_args = ("AND real_time >= ?", (lo,)) if lo else ("", ())
                cur = c.execute(f"""DELETE FROM snapshot WHERE snapshot_id IN (
                        SELECT snapshot_id FROM snapshot WHERE game_id=? AND real_time < ? {lo_clause}
                          AND snapshot_id NOT IN (SELECT MAX(snapshot_id) FROM snapshot WHERE game_id=?
                                                  AND snapshot_id IN (SELECT snapshot_id FROM company) GROUP BY year, month, day))""",
                    (gid, thin_cut, *lo_args, gid))
                stats["thinned_slow"] += cur.rowcount or 0
                c.execute("INSERT INTO agg_meta(game_id, agg_until, thin_until) VALUES (?,0,?) ON CONFLICT(game_id) DO UPDATE SET thin_until=excluded.thin_until",
                          (gid, thin_cut))
            # 4) per-vehicle minutes older than vehicle_days (the fleet minutes stay)
            if vehicle_days > 0:
                cur = c.execute("DELETE FROM agg_vehicle_min WHERE game_id=? AND bucket < ?", (gid, int(now - vehicle_days * 86400)))
                stats["vehicle_minutes"] += cur.rowcount or 0
        c.commit()
        if (stats["deleted_snapshots"] or stats["thinned_slow"] or stats["vehicle_minutes"]) and say:
            say(f"rollup: +{stats['agg_minutes']} min aggregated, {stats['deleted_snapshots']} detail snapshots folded, "
                f"{stats['thinned_slow']} slow snapshots thinned to one per game day, {stats['vehicle_minutes']} vehicle minutes dropped")
        return stats

    # ------------------------------------------------------------ housekeeping (space)
    # Deleted rows only move pages to SQLite's freelist; the file never shrinks on its own and the WAL grows
    # while readers (the server) hold snapshots open. Once in a while: checkpoint and truncate the WAL, and
    # when the freelist is a large share of the file, VACUUM (rewrites the file: seconds for ~100 MB, done
    # at most once per `every_s`, and only when it pays off).
    def compact(self, say=None, min_free_ratio: float = 0.25, min_free_pages: int = 2500) -> dict:
        c = self.con
        out = {"wal": None, "vacuum": False, "free_pages": 0, "page_count": 0}
        try:
            r = c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            out["wal"] = tuple(r) if r else None  # (busy, log, checkpointed)
        except sqlite3.Error:
            pass
        out["page_count"] = c.execute("PRAGMA page_count").fetchone()[0]
        out["free_pages"] = c.execute("PRAGMA freelist_count").fetchone()[0]
        if out["free_pages"] >= min_free_pages and out["free_pages"] >= out["page_count"] * min_free_ratio:
            t0 = time.time()
            page = c.execute("PRAGMA page_size").fetchone()[0]
            before = out["page_count"] * page
            c.execute("VACUUM")
            out["vacuum"] = True
            try:
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # the rewrite went through the WAL: fold it in
            except sqlite3.Error:
                pass
            after = c.execute("PRAGMA page_count").fetchone()[0] * page
            if say:
                say(f"database compacted: {before / 1e6:.0f} MB -> {after / 1e6:.0f} MB in {time.time() - t0:.1f} s", "ok")
        return out

    def _aggregate_range(self, gid: int, lo: int, hi: int) -> int:
        """Build agg rows for buckets in [lo, hi) from detail rows. Returns number of fleet buckets written."""
        c = self.con
        # SQLite has no epoch column: compute it from the ISO real_time (local time, as written by iso())
        # strftime('%s') treats the string as UTC, so correct with the local offset at that instant.
        off = _local_offset()
        bucket = f"(CAST(strftime('%s', s.real_time) AS INTEGER) - {off}) / 60 * 60"
        where = f"s.game_id=? AND {bucket} >= ? AND {bucket} < ?"
        c.execute(f"""
            INSERT OR REPLACE INTO agg_fleet_min(game_id, bucket, n, game_time_ms, year, month, day, en_route, at_terminal, in_depot,
                                                 load, capacity, avg_speed, maint)
            SELECT ?, b, COUNT(*), MAX(game_time_ms), MAX(year), MAX(month), MAX(day), AVG(en_route), AVG(at_terminal), AVG(in_depot),
                   AVG(load), AVG(capacity), AVG(avg_speed), AVG(maint)
            FROM (
              SELECT {bucket} b, s.game_time_ms, s.year, s.month, s.day,
                     SUM(vs.state='EN_ROUTE') en_route, SUM(vs.state='AT_TERMINAL') at_terminal, SUM(vs.state='IN_DEPOT') in_depot,
                     SUM(vs.load) load, SUM(v.capacity) capacity, AVG(CASE WHEN vs.state='EN_ROUTE' THEN vs.speed_ms END) avg_speed, AVG(vs.maintenance) maint
              FROM snapshot s JOIN vehicle_state vs USING(snapshot_id) JOIN vehicle v ON v.game_id=s.game_id AND v.vehicle_id=vs.vehicle_id
              WHERE {where} GROUP BY s.snapshot_id)
            GROUP BY b""", (gid, gid, lo, hi))
        n = c.execute("SELECT changes()").fetchone()[0]
        c.execute(f"""
            INSERT OR REPLACE INTO agg_vehicle_min(game_id, vehicle_id, bucket, n, game_time_ms, year, month, day, state, speed_ms, load, maintenance, line_id, stop_index)
            SELECT s.game_id, vs.vehicle_id, {bucket} b, COUNT(*), MAX(s.game_time_ms), MAX(s.year), MAX(s.month), MAX(s.day),
                   (SELECT state FROM vehicle_state q JOIN snapshot sq USING(snapshot_id) WHERE q.vehicle_id=vs.vehicle_id AND sq.game_id=s.game_id
                      AND (CAST(strftime('%s', sq.real_time) AS INTEGER) - {off}) / 60 * 60 = {bucket} GROUP BY state ORDER BY COUNT(*) DESC LIMIT 1),
                   AVG(vs.speed_ms), AVG(vs.load), AVG(vs.maintenance), MAX(vs.line_id), MAX(vs.stop_index)
            FROM snapshot s JOIN vehicle_state vs USING(snapshot_id)
            WHERE {where} GROUP BY vs.vehicle_id, b""", (gid, lo, hi))
        c.execute(f"""
            INSERT OR REPLACE INTO agg_finance_min(game_id, bucket, n, game_time_ms, year, month, day, passengers_transported, cargo_transported)
            SELECT s.game_id, {bucket} b, COUNT(*), MAX(s.game_time_ms), MAX(s.year), MAX(s.month), MAX(s.day),
                   MAX(f.passengers_transported), MAX(f.cargo_transported)
            FROM snapshot s JOIN finance f USING(snapshot_id)
            WHERE {where} GROUP BY b""", (gid, lo, hi))
        return n

    # ------------------------------------------------------------ status
    def games(self) -> list[sqlite3.Row]:
        return self.con.execute("""SELECT g.game_id, g.key, g.first_seen, g.last_seen, g.lang,
                                          (SELECT COUNT(*) FROM snapshot s WHERE s.game_id=g.game_id) snapshots,
                                          (SELECT COUNT(*) FROM line l WHERE l.game_id=g.game_id AND l.gone IS NULL) lines,
                                          (SELECT COUNT(*) FROM vehicle v WHERE v.game_id=g.game_id) vehicles,
                                          (SELECT name FROM town t WHERE t.game_id=g.game_id ORDER BY town_id LIMIT 1) a_town
                                   FROM game g ORDER BY g.game_id""").fetchall()

    def forget_game(self, gid: int) -> dict:
        """Delete everything recorded for one game (another save). snapshot children cascade; the
        per-game catalogue tables are deleted explicitly."""
        c = self.con
        stats = {}
        stats["snapshots"] = c.execute("DELETE FROM snapshot WHERE game_id=?", (gid,)).rowcount
        # every table with a game_id column (found in the live schema, so a new table cannot be forgotten here and
        # trip the FOREIGN KEY on `game` - geo / finance_journal / line_path did exactly that in 0.6.3)
        tables = [r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('game', 'snapshot')")]
        for tbl in tables:
            if any(col["name"] == "game_id" for col in c.execute(f"PRAGMA table_info({tbl})")):
                stats[tbl] = c.execute(f"DELETE FROM {tbl} WHERE game_id=?", (gid,)).rowcount
        stats["game"] = c.execute("DELETE FROM game WHERE game_id=?", (gid,)).rowcount
        c.commit()
        self._game_cache = {k: v for k, v in self._game_cache.items() if v != gid}
        self._last_slow_seq.pop(gid, None)
        self._last_features.pop(gid, None)
        return stats

    def apply_forget_requests(self, say=None) -> bool:
        """The dashboard cannot write the database (read-only connection): it stages db/forget_pending.json =
        {"keys": [...]} and the collector, owner of the file, does the deletion on its next loop pass."""
        pending = self.db_path.parent / "forget_pending.json"
        if not pending.exists():
            return False
        try:
            req = json.loads(pending.read_text(encoding="utf-8"))
            keys = [str(k) for k in (req.get("keys") or [])]
        except (OSError, ValueError):
            keys = []
        try:
            pending.unlink()
        except OSError:
            pass
        done = False
        for key in keys:
            r = self.con.execute("SELECT game_id FROM game WHERE key=?", (key,)).fetchone()
            if not r:
                continue
            try:
                st = self.forget_game(r["game_id"])
            except sqlite3.Error as e:
                self.con.rollback()
                if say:
                    say(f"could not forget save {key}: {e}", "error")
                continue
            done = True
            if say:
                say(f"forgot save {key} on request of the dashboard: {st['snapshots']} snapshots", "ok")
        if done:
            self.compact(say=say, min_free_pages=0, min_free_ratio=0.0)
        return done

    def status(self) -> str:
        c = self.con
        out = []
        n = c.execute("SELECT COUNT(*) FROM snapshot").fetchone()[0]
        out.append(f"snapshots: {n}")
        for row in c.execute("SELECT game_id, key, first_seen, last_seen FROM game"):
            out.append(f"game {row['game_id']} ({row['key']}): {row['first_seen']} -> {row['last_seen']}")
        last = c.execute("SELECT * FROM v_latest_snapshot").fetchone()
        if last:
            f = c.execute("SELECT * FROM finance WHERE snapshot_id=?", (last["snapshot_id"],)).fetchone()
            out.append(f"latest: seq {last['seq']} at {last['real_time']} game {last['year']}-{last['month']}-{last['day']} speed {last['speed']} errors {last['n_errors']}")
            if f:
                out.append(f"  balance {f['balance']} loan {f['loan']} earnings_ytd {f['earnings_ytd']} pax {f['passengers_transported']} cargo {f['cargo_transported']}")
            for tbl in ("vehicle_state", "line_state", "station_state", "town_state", "industry_state", "depot_state", "alert"):
                k = c.execute(f"SELECT COUNT(*) FROM {tbl} WHERE snapshot_id=?", (last["snapshot_id"],)).fetchone()[0]
                out.append(f"  {tbl}: {k}")
        for tbl in ("vehicle_state", "agg_fleet_min", "agg_vehicle_min", "agg_finance_min"):
            out.append(f"rows {tbl}: {c.execute(f'SELECT COUNT(*) FROM {tbl}').fetchone()[0]}")
            for row in c.execute("SELECT section, error FROM snapshot_error WHERE snapshot_id=?", (last["snapshot_id"],)):
                out.append(f"  ERROR {row['section']}: {row['error']}")
        size = c.execute("SELECT page_count * page_size FROM pragma_page_count(), pragma_page_size()").fetchone()[0]
        out.append(f"db size: {size / 1024 / 1024:.1f} MB")
        return "\n".join(out)


def read_live(path: Path, retries: int = 5, delay: float = 0.2) -> dict | None:
    """Read and parse the live file, tolerating a partially written file."""
    for _ in range(retries):
        try:
            data = luatable.load(str(path))
            if isinstance(data, dict) and "seq" in data:
                return data
        except (luatable.LuaParseError, OSError, ValueError):
            pass
        time.sleep(delay)
    return None


# Mod schema 4: live.lua only holds the fast part (time, finance, alerts, moving vehicle fields). The slow
# sections are in slow_<section>.lua next to it, each tagged with the slow_seq of the cycle it belongs to. The mod
# writes them one per frame and only then lets live.lua point at the new slow_seq, so when live.lua says slow_seq N
# every slow_*.lua is either already N or about to be re-read. SlowFiles re-reads a file when its mtime changes and
# assembles a schema-3-shaped snapshot (everything in one dict) so that Store.ingest did not have to change.
SLOW_SECTIONS = ("company", "cargo_types", "lines", "stations", "towns", "industries", "depots", "vehicles")
# static vehicle fields moved to slow_vehicles.lua in schema 4
VEHICLE_STATIC = ("name", "carrier", "capacity", "icon_type", "model", "model_key", "parts", "running_cost", "value", "top_speed", "purchase_time", "lifespan", "purchase_date")


class SlowFiles:
    def __init__(self, live: Path):
        self.dir = live.parent
        self.prefix = tf3paths.prefix_for(self.dir)  # tf3dash_ (heightmaps, towns_industries) or none (legacy folder)
        self.mtime: dict[str, float] = {}
        # section -> {slow_seq: items}; the two most recent cycles are kept because the mod may already be
        # writing cycle N+1 while live.lua still refers to N
        self.data: dict[str, dict[Any, Any]] = {}

    def refresh(self) -> None:
        for name in SLOW_SECTIONS:
            p = self.dir / f"{self.prefix}slow_{name}.lua"
            try:
                m = os.path.getmtime(p)
            except OSError:
                continue
            if m == self.mtime.get(name):
                continue
            for _ in range(3):
                try:
                    d = luatable.load(str(p))
                    if isinstance(d, dict) and "slow_seq" in d:
                        # keep the two most recently *read* cycles (dict order = insertion order); not the two
                        # highest: slow_seq restarts at 1 when a save is (re)loaded
                        versions = self.data.setdefault(name, {})
                        versions.pop(d["slow_seq"], None)
                        versions[d["slow_seq"]] = d.get("items")
                        while len(versions) > 2:
                            del versions[next(iter(versions))]
                        self.mtime[name] = m
                        break
                except (luatable.LuaParseError, OSError, ValueError):
                    pass
                time.sleep(0.1)

    def complete_for(self, slow_seq: Any) -> bool:
        return all(slow_seq in self.data.get(n, {}) for n in SLOW_SECTIONS)

    def _changed_file(self, name: str, must_have: str) -> dict | None:
        """Parse <prefix><name>.lua when its mtime changed since the last call, else None (big, rare files)."""
        p = self.dir / f"{self.prefix}{name}.lua"
        try:
            m = os.path.getmtime(p)
        except OSError:
            return None
        if m == self.mtime.get(name):
            return None
        for _ in range(3):
            try:
                d = luatable.load(str(p))
                if isinstance(d, dict) and must_have in d:
                    self.mtime[name] = m
                    return d
            except (luatable.LuaParseError, OSError, ValueError):
                pass
            time.sleep(0.1)
        return None

    def geo(self) -> dict | None:
        """tf3dash_geo.lua: the map's bounds, water and network."""
        return self._changed_file("geo", "edges")

    def line_paths(self) -> dict | None:
        """tf3dash_line_paths.lua: the network edges each line leg runs on."""
        return self._changed_file("line_paths", "items")

    def line_detail(self) -> dict | None:
        """tf3dash_line_detail.lua: the detail of the line opened on the dashboard (mod rev 30+)."""
        return self._changed_file("line_detail", "item")

    def models(self) -> dict | None:
        """tf3dash_models.lua: the vehicle model catalogue (once per game year)."""
        return self._changed_file("models", "items")

    def journal(self) -> dict | None:
        """tf3dash_journal.lua: the game's accounting journal since the start of the game."""
        return self._changed_file("journal", "journal")

    def height_bands(self) -> list[dict]:
        """tf3dash_height_<k>.lua: the bands of the full-resolution heightmap that changed since last read."""
        # in writing order, not by name: after a collector restart every file is "changed", and the folder still holds
        # the bands of the previous map (more bands than the new one has) - the newest export must come last so the
        # assembler keeps it, not the leftovers
        out = []
        paths = list(self.dir.glob(f"{self.prefix}height_*.lua"))
        times = {p: (os.path.getmtime(p) if p.exists() else 0) for p in paths}
        newest = max(times.values(), default=0)
        for p in sorted(paths, key=lambda q: (times[q], q.name)):
            name = p.stem[len(self.prefix):]
            if times[p] < newest - heightmap.EXPORT_GAP_S and self.mtime.get(name) is None:
                # leftover of an older export (bigger maps leave more bands; rev 27 removes them, older revs did not):
                # the assembler would ignore it anyway, so do not spend a second decoding it - delete it (ours, and
                # useless: the picture of that map is already in db/) and forget it. Decoding forty leftovers blocked
                # the snapshots for half a minute right when the mod was writing the fresh bands
                self._delete(p, name)
                continue
            d = self._changed_file(name, "tiles")
            if d is not None:
                d["_mtime"] = self.mtime.get(name) or 0  # the assembler tells the exports apart by their file times
                out.append(d)
        return out

    def drop_height_bands(self) -> int:
        """The assembled picture is in db/height_<game>.png: the band files (~1 MB each, 10-40 of them) are no longer
        needed, delete them so that the game's folder only keeps small files. The mod writes them again on the next
        load or terrain change. Returns how many were removed."""
        n = 0
        for p in list(self.dir.glob(f"{self.prefix}height_*.lua")):
            if self._delete(p, p.stem[len(self.prefix):]):
                n += 1
        return n

    def _delete(self, p: Path, name: str) -> bool:
        try:
            p.unlink()
        except OSError:
            return False
        self.mtime.pop(name, None)
        return True

    def forget_height_bands(self) -> None:
        """Make every band file 'changed' again: the next height_bands() re-reads them all (safety net)."""
        for name in [n for n in self.mtime if n.startswith("height_")]:
            del self.mtime[name]

    def merge(self, snap: dict) -> dict:
        """Return a schema-3-shaped snapshot: slow sections inlined, vehicle static fields merged back."""
        ss = snap.get("slow_seq")
        out = dict(snap)
        errors = list(as_list(snap.get("errors")))
        errors.extend(as_list(snap.get("slow_errors")))
        out["errors"] = errors
        for name in SLOW_SECTIONS:
            if name == "vehicles":
                continue
            out[name] = self.data.get(name, {}).get(ss)
        static = {g(v, "id"): v for v in as_list(self.data.get("vehicles", {}).get(ss)) if isinstance(v, dict)}
        merged = []
        for v in as_list(snap.get("vehicles")):
            if not isinstance(v, dict):
                continue
            s = static.get(v.get("id"))
            if s:
                v = dict(v)
                for k in VEHICLE_STATIC:
                    if k in s and k not in v:
                        v[k] = s[k]
            merged.append(v)
        out["vehicles"] = merged
        return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", type=Path, default=None, help="path to the live file written by the mod (tf3dash_live.lua) (default: auto-detect Steam userdata / config.json)")
    ap.add_argument("--db", type=Path, default=None, help="SQLite database path (default: db/tf3_dashboard.db)")
    ap.add_argument("--once", action="store_true", help="import once and exit")
    ap.add_argument("--status", action="store_true", help="print database summary and exit")
    ap.add_argument("--poll", type=float, default=0.5, help="seconds between file checks")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--detail-hours", type=float, default=2.0, help="keep per-snapshot detail (vehicles, alerts, finance) for this many hours; older data is rolled up per minute, and lines/towns/stations/industries to one point per game day, kept forever (0 = never)")
    ap.add_argument("--vehicle-days", type=float, default=7.0, help="keep per-vehicle minute history for this many days (0 = forever)")
    ap.add_argument("--rollup", action="store_true", help="run the retention roll-up and the compaction once and exit")
    ap.add_argument("--list-games", action="store_true", help="list the saves (games) recorded in the database and exit")
    ap.add_argument("--forget-game", type=int, metavar="GAME_ID", help="delete everything recorded for this game id (another save) and exit")
    args = ap.parse_args(argv)
    args.db = tf3paths.db_path(args.db)
    args.db.parent.mkdir(parents=True, exist_ok=True)
    # auto mode (no --live, no config.json/env): the collector may switch to another export folder later
    args.live_auto = args.live is None and not tf3paths.load_config().get("export_dir") and not os.environ.get("TF3_EXPORT_DIR")
    args.live = tf3paths.live_path(args.live)

    # a restore requested from the dashboard (db/restore_pending.db staged by server.py): swap it in before opening
    tf3paths.apply_pending_restore(args.db)

    store = Store(args.db)
    height_asm = heightmap.HeightAssembler()
    height_retry = -1  # export_no whose band files were re-read once because bands stayed missing
    if args.status:
        print(store.status())
        return 0
    if args.rollup:
        st = store.rollup(args.detail_hours or 1e9, args.vehicle_days, say=print)
        print(st); print(store.compact(say=lambda m, *_: print(m), min_free_pages=0, min_free_ratio=0.0)); print(store.status())
        return 0
    if args.list_games:
        for r in store.games():
            print(f"game {r['game_id']}: {r['key']}  {r['first_seen']} -> {r['last_seen']}  lang={r['lang']}  "
                  f"snapshots={r['snapshots']} lines={r['lines']} vehicles={r['vehicles']}  e.g. town: {r['a_town']}")
        return 0
    if args.forget_game is not None:
        st = store.forget_game(args.forget_game)
        store.compact(say=lambda m, *_: print(m), min_free_pages=0, min_free_ratio=0.0)
        print(f"game {args.forget_game} forgotten: {st}")
        return 0

    def say(msg: str, level: str = "info"):
        if not args.quiet:
            console.say(msg, level)

    # one collector per database: a second launcher (a new map started without closing the first window) would make
    # both write the same file and one of them hit "database is locked" every few snapshots. Exit code 2 = "busy":
    # launch.py retries every 5 s without counting it as a crash
    other = acquire_instance_lock(args.db)
    if other is not None:
        if not os.environ.get("TF3_SUPERVISED"):  # under launch.py the launcher says it once instead of us every 5 s
            say(f"another collector is already running on this database (PID {other}): close the other TF3 Dashboard "
                f"window first.", "error")
        return 2
    if not args.quiet:
        console.banner(f"TF3 Dashboard collector {VERSION}", f"database: {args.db}")
    for w in tf3paths.sync_warning(args.db):
        say(w, "warn")
    if store.added_columns:
        say("database upgraded: added " + ", ".join(f"{t}.{c}" for t, c in store.added_columns), "ok")
    if ERROR_LOG.exists() and time.time() - ERROR_LOG.stat().st_mtime < 86400:
        say(f"{ERROR_LOG.name} was written in the last 24 h ({ERROR_LOG.stat().st_size // 1024} KB): something failed, "
            f"have a look (or delete the file if the cause is fixed)", "warn")
    # the game does not always create the export folder itself (saveUserdata then fails with "directory not
    # available"): make sure it exists wherever the game may write
    for d in tf3paths.ensure_export_dir(args.live.parent if args.live else None):
        say(f"created {d} for the game to write into", "ok")
    if args.live is None:
        say(tf3paths.not_found_hint(), "error")
        if args.once:
            return 1
        say("waiting for the game to create it...", "wait")
    else:
        dg = tf3paths.diag(args.live.parent)
        say(f"watching: {args.live}  ({dg['store'] or 'configured'} userdata folder)", "ok")
        if not dg["live_exists"]:
            say(f"{args.live.name} is not there yet: start the game and enable 'Second Screen Dashboard' in the Mods menu of your "
                "savegame (subscribing in the Mod Hub is not enough), the file appears a few seconds after the map is loaded",
                "wait")
        elif (dg.get("live_age_s") or 0) > 120:
            # the game is closed (or paused for long): say so at once, with what the dashboard will show meanwhile
            last = store.con.execute("""SELECT g.label, g.key, s.year, s.month, s.day, s.real_time FROM snapshot s JOIN game g USING(game_id)
                                         ORDER BY s.snapshot_id DESC LIMIT 1""").fetchone()
            age = dg["live_age_s"]
            ago = f"{age / 60:.0f} min" if age < 5400 else f"{age / 3600:.1f} h" if age < 172800 else f"{age / 86400:.0f} d"
            if last:
                say(f"game closed (last export {ago} ago): the dashboard shows the last recorded situation of "
                    f"'{last['label'] or last['key']}' ({last['year']}-{last['month']:02d}-{last['day']:02d}) until the game writes again", "wait")
            else:
                say(f"game closed (last export {ago} ago) and nothing recorded yet: start the game with the mod enabled", "wait")
    last_log_sig = None

    def report_game_log():
        # what the game itself says (crash_dump/stdout.txt): its userdata folder, whether the mod ran, write errors.
        # Printed once per log change, only while nothing is coming in
        nonlocal last_log_sig
        info = tf3paths.game_log(args.live.parent if args.live else None)
        sig = (info["log"], int(info["log_mtime"])) if info else None
        if sig == last_log_sig:
            return
        last_log_sig = sig
        for level, line in tf3paths.game_log_lines(info, args.live.parent if args.live else None):
            say(line, level)

    report_game_log()
    last_mtime = -1.0
    imported = 0
    next_rollup = 0.0
    next_compact = time.time() + 120  # first pass two minutes after start, then hourly
    next_detect = 0.0
    next_wait_msg = time.time() + 30
    slow_files: SlowFiles | None = None
    warned_incomplete = False
    # console compaction: the first few snapshots in full, then one summary line per minute; anything unusual
    # (error, new game, import resuming after a gap) is shown in full at once
    FULL_LINES = 5
    minute: dict = {"n": 0, "since": time.time(), "last": None}
    last_import_at = 0.0
    last_game_key = None

    def flush_minute():
        if minute["n"] and minute["last"]:
            say(f"{minute['n']} snapshots in the last minute, last: {minute['last']}", "ok")
        minute["n"], minute["since"] = 0, time.time()

    try:
        while True:
            if args.live is None or (last_mtime < 0 and not args.live.exists()):
                # nothing yet: re-run detection every few seconds (first start, other Steam account, game not launched)
                if time.time() >= next_detect:
                    next_detect = time.time() + 5
                    for d in tf3paths.ensure_export_dir():  # the game may have been started meanwhile
                        say(f"created {d} for the game to write into", "ok")
                    found = tf3paths.live_path()
                    if found is not None and found.exists() and found != args.live:
                        args.live = found
                        say(f"watching: {args.live}", "ok")
                if time.time() >= next_wait_msg:
                    next_wait_msg = time.time() + 30
                    if args.live is None:
                        say("still no Transport Fever 3 userdata folder found (is the game installed on this PC?)", "wait")
                    else:
                        say(f"still waiting for {args.live} (mod enabled in the savegame? map loaded?)", "wait")
                    report_game_log()
                if args.live is None:
                    if args.once:
                        return 1
                    time.sleep(args.poll)
                    continue
            if args.detail_hours > 0 and time.time() >= next_rollup:
                try:
                    store.rollup(args.detail_hours, args.vehicle_days, say=say)
                except sqlite3.Error as e:
                    say(f"rollup failed: {e}", "error")
                next_rollup = time.time() + 60
            try:
                store.apply_forget_requests(say=say)
            except sqlite3.Error as e:
                say(f"forget failed: {e}", "error")
            if time.time() >= next_compact:
                try:
                    store.compact(say=say)
                except sqlite3.Error as e:
                    say(f"compaction failed: {e}", "error")
                next_compact = time.time() + 3600
            if minute["n"] and time.time() - minute["since"] >= 60:
                flush_minute()
            try:
                mtime = os.path.getmtime(args.live)
            except OSError:
                mtime = -1.0
            # The export may move: mod rev 27 writes to heightmaps/tf3dash_live.lua, revs 9-26 to towns_industries,
            # rev 8 to dashboard_export/live.lua (game build 40420 closed that folder). When the watched file has been silent
            # for a while and another candidate is fresher, follow it (no explicit --live / config given).
            if args.live_auto and mtime > 0 and time.time() - mtime > 20 and time.time() >= next_detect:
                next_detect = time.time() + 10
                found = tf3paths.live_path()
                if found is not None and found != args.live:
                    try:
                        if os.path.getmtime(found) > mtime:
                            args.live, last_mtime, slow_files = found, -1.0, None
                            flush_minute()
                            say(f"the mod now writes to {found}: following it", "ok")
                            continue
                    except OSError:
                        pass
            if mtime != last_mtime and mtime > 0:
                last_mtime = mtime
                snap = read_live(args.live)
                if snap is None:
                    say(f"could not parse {args.live.name} (will retry)", "error")
                else:
                    schema = snap.get("schema") or 1
                    if schema >= 4:
                        # slow sections in slow_*.lua; wait until the set matching live.lua is complete
                        if slow_files is None:
                            slow_files = SlowFiles(args.live)
                            # the mod writes to heightmaps (rev 27+): what older revisions left elsewhere goes
                            old = tf3paths.cleanup_old_exports(args.live.parent)
                            if old:
                                say(f"removed {len(old)} file(s) left by older mod revisions (towns_industries, dashboard_export)", "info")
                        slow_files.refresh()
                        if not slow_files.complete_for(snap.get("slow_seq")):
                            if not warned_incomplete or time.time() >= warned_incomplete:
                                have = {n: sorted(v) for n, v in slow_files.data.items()}
                                say(f"waiting for the mod's {slow_files.prefix}slow_*.lua files to reach slow_seq {snap.get('slow_seq')} "
                                    f"(normal for a few seconds after loading a save); have: {have}", "wait")
                                warned_incomplete = time.time() + 30
                            # re-check the live file on the next loop even if its mtime did not change
                            last_mtime = -1.0
                            time.sleep(args.poll)
                            continue
                        warned_incomplete = False
                        snap = slow_files.merge(snap)
                    try:
                        sid = store.ingest(snap)
                        if store.note:
                            flush_minute()
                            say(store.note, "warn")
                            store.note = None
                    except Exception as e:  # noqa: BLE001 - one bad snapshot must not kill the collector
                        import traceback
                        store.con.rollback()
                        tb = traceback.format_exc()
                        flush_minute()
                        say(f"ingest failed (seq={snap.get('seq')}): {e!r} -- see {ERROR_LOG}", "error")
                        with open(ERROR_LOG, "a", encoding="utf-8") as fh:
                            fh.write(f"\n===== {iso()} seq={snap.get('seq')} slow_seq={snap.get('slow_seq')}\n{tb}")
                        sid = None
                    if sid is not None and slow_files is not None:
                        # map geography: one file, re-read only when the mod rewrote it
                        try:
                            geo = slow_files.geo()
                            if geo is not None and store.ingest_geo(snap, geo):
                                say(f"map geography: {len(as_list(geo.get('edges')))} network edges, "
                                    f"{len(as_list(geo.get('water')))} water contours", "ok")
                        except Exception as e:  # noqa: BLE001
                            store.con.rollback()
                            say(f"geo ingest failed: {e!r}", "error")
                        try:
                            lp = slow_files.line_paths()
                            if lp is not None:
                                n = store.ingest_line_paths(snap, lp)
                                say(f"line paths: {len(as_list(lp.get('items')))} lines, {n} legs", "ok")
                        except Exception as e:  # noqa: BLE001
                            store.con.rollback()
                            say(f"line paths ingest failed: {e!r}", "error")
                        try:
                            ld = slow_files.line_detail()
                            if ld is not None:
                                store.ingest_line_detail(snap, ld)
                        except Exception as e:  # noqa: BLE001
                            store.con.rollback()
                            say(f"line detail ingest failed: {e!r}", "error")
                        try:
                            jf = slow_files.journal()
                            if jf is not None:
                                n = store.ingest_journal(snap, jf)
                                say(f"finance journal: {n} periods", "ok")
                        except Exception as e:  # noqa: BLE001
                            store.con.rollback()
                            say(f"journal ingest failed: {e!r}", "error")
                        try:
                            mf = slow_files.models()
                            if mf is not None:
                                n = store.ingest_models(snap, mf)
                                say(f"vehicle catalogue: {n} models (year {mf.get('year')})", "ok")
                        except Exception as e:  # noqa: BLE001
                            store.con.rollback()
                            say(f"models ingest failed: {e!r}", "error")
                        # full-resolution heightmap: band files -> db/height_<game>.png once complete
                        try:
                            # written band by band (every 3, and at the end): a new map's relief grows on the dashboard
                            # instead of appearing all at once after a minute
                            bands_in = 0
                            export_before = height_asm.export_no
                            for band in slow_files.height_bands():
                                height_asm.add(band)
                                bands_in += 1
                            if (not bands_in and height_asm.total > 0 and not height_asm.complete
                                    and time.time() - height_asm.t_last > 60 and height_retry != height_asm.export_no):
                                # bands missing a minute after the last one arrived: re-read every band file once for
                                # this export - the mod wrote them all (its log says so), whatever was dropped on the
                                # way is on disk
                                height_retry = height_asm.export_no
                                slow_files.forget_height_bands()
                                say(f"heightmap: {height_asm.n_done}/{height_asm.total} bands, re-reading the files", "info")
                            if bands_in and height_asm.export_no != export_before:
                                # a new terrain export began: whatever picture sits under this game's name is from
                                # another map (same player id reused by the game) - drop it, the bands replace it
                                gid = store.game_id(snap, iso())
                                for suf in (".png", ".json"):
                                    try:
                                        (args.db.parent / f"height_{gid}{suf}").unlink()
                                    except OSError:
                                        pass
                            if bands_in and height_asm.should_write():
                                gid = store.game_id(snap, iso())
                                meta = height_asm.write_png(args.db.parent / f"height_{gid}.png")
                                if meta["complete"]:
                                    dropped = slow_files.drop_height_bands()
                                    say(f"heightmap: {meta['width']}x{meta['height']} px at {meta['step']:.0f} m, {meta['bytes'] / 1e6:.1f} MB"
                                        + (f" ({dropped} band files removed from the game's folder)" if dropped else ""), "ok")
                                else:
                                    say(f"heightmap: {meta['bands_done']}/{meta['bands_total']} bands", "info")
                        except Exception as e:  # noqa: BLE001
                            say(f"heightmap failed: {e!r}", "error")
                    if sid is not None:
                        imported += 1
                        t = snap.get("time") or {}
                        f = snap.get("finance") or {}
                        n_err = len(as_list(snap.get("errors")))
                        desc = (f"seq={snap.get('seq')} {t.get('year')}-{t.get('month'):0>2}-{t.get('day'):0>2} "
                                f"speed={t.get('speed')} balance={f.get('balance')} vehicles={len(as_list(snap.get('vehicles')))}"
                                + (f" errors={n_err}" if n_err else ""))
                        now = time.time()
                        game_key = snap.get("player")  # same key Store.game_id() uses to tell saves apart
                        resumed = now - last_import_at > 120 and last_import_at > 0
                        # a live.lua left over from a previous session is imported too (it is data); say so, else
                        # the player believes the game is exporting right now
                        written = snap.get("real_time")
                        stale_min = int((now - written) // 60) if isinstance(written, (int, float)) and now - written > 120 else 0
                        if imported <= FULL_LINES or resumed or n_err or stale_min or (game_key and game_key != last_game_key):
                            flush_minute()
                            if resumed:
                                say(f"export resumed after {int((now - last_import_at) // 60)} min", "ok")
                            say(f"snapshot #{sid} {desc}", "ok" if not (n_err or stale_min) else "warn")
                            if stale_min:
                                say(f"this export was written by the game {stale_min} min ago (left over from an earlier session); "
                                    f"nothing new until the game runs with the mod enabled", "wait")
                            if imported == FULL_LINES:
                                say("from now on: one summary line per minute (errors are always shown)", "info")
                        else:
                            minute["n"] += 1
                            minute["last"] = desc
                        last_import_at = now
                        last_game_key = game_key or last_game_key
            if args.once:
                if mtime <= 0:
                    say(f"{args.live.name} not found", "error")
                    return 1
                break
            time.sleep(args.poll)
    except KeyboardInterrupt:
        pass
    flush_minute()
    say(f"done, {imported} snapshot(s) imported", "info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
