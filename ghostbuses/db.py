from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS polls (
    feed TEXT NOT NULL, ts INTEGER NOT NULL, n_vehicles INTEGER NOT NULL,
    PRIMARY KEY (feed, ts)
) WITHOUT ROWID;

-- One row per continuous appearance of a trip_id in the live feed.
CREATE TABLE IF NOT EXISTS sightings (
    feed TEXT NOT NULL, trip_id TEXT NOT NULL, first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL, n INTEGER NOT NULL,
    route_id TEXT, vehicle_id TEXT,
    lat0 REAL, lon0 REAL, max_disp_m REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (feed, trip_id, first_seen)
) WITHOUT ROWID;

-- What the published schedule promised for each service date, snapshotted on
-- the day (GTFS feeds are replaced often and trip_ids change between versions).
CREATE TABLE IF NOT EXISTS scheduled (
    feed TEXT NOT NULL, service_date TEXT NOT NULL, trip_id TEXT NOT NULL,
    route_id TEXT, line TEXT, line_name TEXT, direction TEXT,
    start_ts INTEGER NOT NULL, end_ts INTEGER NOT NULL, feed_version TEXT,
    PRIMARY KEY (feed, service_date, trip_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS scheduled_start ON scheduled (feed, start_ts);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con
