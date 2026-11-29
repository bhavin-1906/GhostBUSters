"""Flat-file archive, so collection can run in short-lived jobs (GitHub Actions).

Each collector run works in a throwaway SQLite file and exports it here; the
report job rebuilds a database from every file. Runs may overlap in time, and
a file is only ever written by one run, so pushes never conflict.

    runs/YYYYMMDD/<run>.polls.csv.gz        feed, ts, n_vehicles
    runs/YYYYMMDD/<run>.sightings.csv.gz    one row per trip_id seen by that run
    schedule/YYYYMMDD/<feed>.csv.gz         timetable snapshot for that service date
    official/YYYYMMDD/<feed>.csv.gz         the operator's own run/scheduled count per line
    demand/YYYYMMDD/<feed>.csv.gz           passengers per line that day
    runs/YYYYMMDD/<run>.alerts.csv.gz       service alerts seen by that run
"""
from __future__ import annotations

import csv
import gzip
import sqlite3
import time
from pathlib import Path

from . import punctuality
from .collect import NEW_RUN_GAP_S, _dist_m

POLL_COLS = "feed, ts, n_vehicles"
SIGHT_COLS = ("feed, trip_id, first_seen, last_seen, n, route_id, vehicle_id, lat0, lon0, max_disp_m, "
              "obs_first, obs_mid, obs_last, finished")
SCHED_COLS = ("feed, service_date, trip_id, route_id, line, line_name, direction, "
              "start_ts, end_ts, feed_version, stop_first, stop_mid, mid_ts, stop_last, stops_end, km")
OFFICIAL_COLS = "feed, service_date, line, total, passed"
DEMAND_COLS = "feed, service_date, line, qty"
ALERT_COLS = "feed, id, first_seen, last_seen, start_ts, end_ts, cause, effect, header, lines"
N_SIGHT, N_SCHED = 14, 16


def _write(path: Path, header: str, rows) -> int:
    rows = list(rows)
    if rows:
        path.parent.mkdir(parents=True, exist_ok=True)
        # mtime=0 keeps re-exports of identical data byte-identical (no noise commits)
        with open(path, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
            import io
            with io.TextIOWrapper(gz, encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow([c.strip() for c in header.split(",")])
                w.writerows(rows)
    return len(rows)


def _read(path: Path, width: int = 0):
    """Rows of an archive file; files written before a column existed are padded with None."""
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        next(reader, None)
        for row in reader:
            row = [v if v != "" else None for v in row] if width else row
            yield row + [None] * (width - len(row))


def _archived_checkpoints(root: Path, days: set[str]) -> dict:
    cp = {}
    for day in sorted(days):
        for f in sorted((root / "schedule" / day).glob("*.csv.gz")):
            for r in _read(f, N_SCHED):
                if r[10]:
                    cp[(r[0], r[2])] = punctuality.checkpoint(r[10], r[11], r[13], r[14])
    return cp


def export(con: sqlite3.Connection, archive: str, run_id: str) -> None:
    root = Path(archive)
    first = con.execute("SELECT min(ts) FROM polls").fetchone()[0]
    if first:
        # Punctuality needs the timetable's checkpoint stops: take them from the
        # snapshots already archived around this run, plus any in this database.
        near = {time.strftime("%Y%m%d", time.gmtime(first + d * 86400)) for d in (-1, 0, 1)}
        cp = _archived_checkpoints(root, near)
        cp.update(punctuality.checkpoints_from_db(con))
        timed = punctuality.fill_observations(con, cp)
        day = root / "runs" / time.strftime("%Y%m%d", time.gmtime(first))
        n = _write(day / f"{run_id}.polls.csv.gz", POLL_COLS,
                   con.execute(f"SELECT {POLL_COLS} FROM polls ORDER BY feed, ts"))
        m = _write(day / f"{run_id}.sightings.csv.gz", SIGHT_COLS,
                   con.execute(f"SELECT {SIGHT_COLS} FROM sightings ORDER BY feed, trip_id, first_seen"))
        k = _write(day / f"{run_id}.alerts.csv.gz", ALERT_COLS,
                   con.execute(f"SELECT {ALERT_COLS} FROM alerts ORDER BY feed, id"))
        print(f"exported run {run_id}: {n} polls, {m} sightings ({timed} timed at a checkpoint), {k} alerts")
    for feed, date in con.execute("SELECT DISTINCT feed, service_date FROM scheduled").fetchall():
        n = _write(root / "schedule" / date / f"{feed}.csv.gz", SCHED_COLS, con.execute(
            f"SELECT {SCHED_COLS} FROM scheduled WHERE feed=? AND service_date=? ORDER BY trip_id",
            (feed, date)))
        print(f"exported schedule {feed} {date}: {n} trips")


    for feed, date in con.execute("SELECT DISTINCT feed, service_date FROM official").fetchall():
        _write(root / "official" / date / f"{feed}.csv.gz", OFFICIAL_COLS, con.execute(
            f"SELECT {OFFICIAL_COLS} FROM official WHERE feed=? AND service_date=? ORDER BY line",
            (feed, date)))
    for feed, date in con.execute("SELECT DISTINCT feed, service_date FROM demand").fetchall():
        _write(root / "demand" / date / f"{feed}.csv.gz", DEMAND_COLS, con.execute(
            f"SELECT {DEMAND_COLS} FROM demand WHERE feed=? AND service_date=? ORDER BY line",
            (feed, date)))


def build(con: sqlite3.Connection, archive: str, since: str | None) -> None:
    """Load the archive into an (empty) database, stitching overlapping runs together."""
    root = Path(archive)

    def days(sub: str):
        for d in sorted((root / sub).glob("*")):
            if d.is_dir() and (not since or d.name >= since):
                yield d

    sightings = []
    with con:
        for d in days("runs"):
            for f in sorted(d.glob("*.polls.csv.gz")):
                con.executemany("INSERT OR IGNORE INTO polls VALUES (?,?,?)", _read(f))
            for f in sorted(d.glob("*.alerts.csv.gz")):
                con.executemany(
                    "INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT (feed, id) DO UPDATE SET "
                    "first_seen=min(first_seen, excluded.first_seen), "
                    "last_seen=max(last_seen, excluded.last_seen), end_ts=excluded.end_ts",
                    _read(f, 10))
            for f in sorted(d.glob("*.sightings.csv.gz")):
                for feed, trip, a, b, n, route, veh, lat, lon, disp, o1, o2, o3, fin in _read(f, N_SIGHT):
                    sightings.append([feed, trip, int(a), int(b), int(n), route, veh,
                                      float(lat), float(lon), float(disp),
                                      *(int(o) if o else None for o in (o1, o2, o3)),
                                      int(fin) if fin is not None else None])
        # Overlapping runs each saw part of the same trip: merge those rows.
        sightings.sort(key=lambda r: (r[0], r[1], r[2]))
        merged: list[list] = []
        for r in sightings:
            m = merged[-1] if merged else None
            if m and m[0] == r[0] and m[1] == r[1] and r[2] - m[3] <= NEW_RUN_GAP_S:
                m[9] = max(m[9], r[9], _dist_m(m[7], m[8], r[7], r[8]))
                m[3] = max(m[3], r[3])
                m[4] += r[4]
                for i in (10, 11, 12):  # checkpoint times: keep whichever run observed them
                    if r[i] is not None and (m[i] is None or r[i] < m[i]):
                        m[i] = r[i]
                if r[13] is not None:  # finished if any run saw it near the end
                    m[13] = max(m[13] or 0, r[13])
            else:
                merged.append(r)
        con.executemany("INSERT OR REPLACE INTO sightings VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", merged)
        for d in days("schedule"):
            for f in sorted(d.glob("*.csv.gz")):
                con.executemany(
                    "INSERT OR REPLACE INTO scheduled VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _read(f, N_SCHED))
    with con:
        for sub, sql in (("official", "INSERT OR REPLACE INTO official VALUES (?,?,?,?,?)"),
                         ("demand", "INSERT OR REPLACE INTO demand VALUES (?,?,?,?)")):
            if (root / sub).is_dir():
                for d in days(sub):
                    for f in sorted(d.glob("*.csv.gz")):
                        con.executemany(sql, _read(f))
    c = lambda t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
    print(f"built: {c('polls')} polls, {c('sightings')} sightings, {c('scheduled')} scheduled trips")
