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
    -- observed unix times at the trip's three checkpoints (see punctuality.py)
    obs_first INTEGER, obs_mid INTEGER, obs_last INTEGER,
    -- 1 if the vehicle was seen on the final third of the trip's stops, 0 if the
    -- trip left the feed without getting there, NULL if unknown
    finished INTEGER,
    PRIMARY KEY (feed, trip_id, first_seen)
) WITHOUT ROWID;

-- What the published schedule promised for each service date, snapshotted on
-- the day (GTFS feeds are replaced often and trip_ids change between versions).
CREATE TABLE IF NOT EXISTS scheduled (
    feed TEXT NOT NULL, service_date TEXT NOT NULL, trip_id TEXT NOT NULL,
    route_id TEXT, line TEXT, line_name TEXT, direction TEXT,
    start_ts INTEGER NOT NULL, end_ts INTEGER NOT NULL, feed_version TEXT,
    -- checkpoints for punctuality: first stop (departs start_ts), a middle
    -- stop (due mid_ts) and the last stop (due end_ts)
    stop_first TEXT, stop_mid TEXT, mid_ts INTEGER, stop_last TEXT,
    -- space-separated ids of the stops in the final third of the trip
    stops_end TEXT,
    km REAL,  -- length of the trip's route, measured along its shape
    PRIMARY KEY (feed, service_date, trip_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS scheduled_start ON scheduled (feed, start_ts);

-- The operator's own daily count per line (Carris Metropolitana publishes one).
CREATE TABLE IF NOT EXISTS official (
    feed TEXT NOT NULL, service_date TEXT NOT NULL, line TEXT NOT NULL,
    total INTEGER NOT NULL, passed INTEGER NOT NULL,
    PRIMARY KEY (feed, service_date, line)
) WITHOUT ROWID;

-- Service alerts the operator published, and when we saw them.
CREATE TABLE IF NOT EXISTS alerts (
    feed TEXT NOT NULL, id TEXT NOT NULL, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL,
    start_ts INTEGER, end_ts INTEGER, cause TEXT, effect TEXT, header TEXT, lines TEXT,
    PRIMARY KEY (feed, id)
) WITHOUT ROWID;

-- Passengers (ticket validations) per line per day, as published by the operator.
CREATE TABLE IF NOT EXISTS demand (
    feed TEXT NOT NULL, service_date TEXT NOT NULL, line TEXT NOT NULL, qty INTEGER NOT NULL,
    PRIMARY KEY (feed, service_date, line)
) WITHOUT ROWID;

-- Each stretch during which a trip's vehicle reported the same target stop.
-- Kept only in the collector's working database; never archived.
CREATE TABLE IF NOT EXISTS visits (
    feed TEXT NOT NULL, trip_id TEXT NOT NULL, first_seen INTEGER NOT NULL,
    visit INTEGER NOT NULL, stop_id TEXT NOT NULL,
    t_in INTEGER NOT NULL, t_out INTEGER NOT NULL, stopped_ts INTEGER,
    PRIMARY KEY (feed, trip_id, first_seen, visit)
) WITHOUT ROWID;
"""

# Columns added after the first release, for databases created before them.
MIGRATIONS = {
    "sightings": ["obs_first INTEGER", "obs_mid INTEGER", "obs_last INTEGER", "finished INTEGER"],
    "scheduled": ["stop_first TEXT", "stop_mid TEXT", "mid_ts INTEGER", "stop_last TEXT",
                  "stops_end TEXT", "km REAL"],
}


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for col in cols:
            if col.split()[0] not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    return con
