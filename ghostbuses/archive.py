"""Flat-file archive, so collection can run in short-lived jobs (GitHub Actions).

Each collector run works in a throwaway SQLite file and exports it here; the
report job rebuilds a database from every file. Runs may overlap in time, and
a file is only ever written by one run, so pushes never conflict.

    runs/YYYYMMDD/<run>.polls.csv.gz        feed, ts, n_vehicles
    runs/YYYYMMDD/<run>.sightings.csv.gz    one row per trip_id seen by that run
    schedule/YYYYMMDD/<feed>.csv.gz         timetable snapshot for that service date
"""
from __future__ import annotations

import csv
import gzip
import sqlite3
import time
from pathlib import Path

from .collect import NEW_RUN_GAP_S, _dist_m

POLL_COLS = "feed, ts, n_vehicles"
SIGHT_COLS = "feed, trip_id, first_seen, last_seen, n, route_id, vehicle_id, lat0, lon0, max_disp_m"
SCHED_COLS = ("feed, service_date, trip_id, route_id, line, line_name, direction, "
              "start_ts, end_ts, feed_version")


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


def _read(path: Path):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        next(reader, None)
        yield from reader


def export(con: sqlite3.Connection, archive: str, run_id: str) -> None:
    root = Path(archive)
    first = con.execute("SELECT min(ts) FROM polls").fetchone()[0]
    if first:
        day = root / "runs" / time.strftime("%Y%m%d", time.gmtime(first))
        n = _write(day / f"{run_id}.polls.csv.gz", POLL_COLS,
                   con.execute(f"SELECT {POLL_COLS} FROM polls ORDER BY feed, ts"))
        m = _write(day / f"{run_id}.sightings.csv.gz", SIGHT_COLS,
                   con.execute(f"SELECT {SIGHT_COLS} FROM sightings ORDER BY feed, trip_id, first_seen"))
        print(f"exported run {run_id}: {n} polls, {m} sightings")
    for feed, date in con.execute("SELECT DISTINCT feed, service_date FROM scheduled").fetchall():
        n = _write(root / "schedule" / date / f"{feed}.csv.gz", SCHED_COLS, con.execute(
            f"SELECT {SCHED_COLS} FROM scheduled WHERE feed=? AND service_date=? ORDER BY trip_id",
            (feed, date)))
        print(f"exported schedule {feed} {date}: {n} trips")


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
            for f in sorted(d.glob("*.sightings.csv.gz")):
                for feed, trip, a, b, n, route, veh, lat, lon, disp in _read(f):
                    sightings.append([feed, trip, int(a), int(b), int(n), route, veh,
                                      float(lat), float(lon), float(disp)])
        # Overlapping runs each saw part of the same trip: merge those rows.
        sightings.sort(key=lambda r: (r[0], r[1], r[2]))
        merged: list[list] = []
        for r in sightings:
            m = merged[-1] if merged else None
            if m and m[0] == r[0] and m[1] == r[1] and r[2] - m[3] <= NEW_RUN_GAP_S:
                m[9] = max(m[9], r[9], _dist_m(m[7], m[8], r[7], r[8]))
                m[3] = max(m[3], r[3])
                m[4] += r[4]
            else:
                merged.append(r)
        con.executemany("INSERT OR REPLACE INTO sightings VALUES (?,?,?,?,?,?,?,?,?,?)", merged)
        for d in days("schedule"):
            for f in sorted(d.glob("*.csv.gz")):
                con.executemany("INSERT OR REPLACE INTO scheduled VALUES (?,?,?,?,?,?,?,?,?,?)", _read(f))
    c = lambda t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
    print(f"built: {c('polls')} polls, {c('sightings')} sightings, {c('scheduled')} scheduled trips")
