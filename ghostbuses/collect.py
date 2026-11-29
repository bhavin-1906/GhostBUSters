"""Poll live vehicle positions and record which trip_ids actually showed up."""
from __future__ import annotations

import math
import sqlite3
import sys
import time

from .feeds import FEEDS, Feed

STALE_S = 300        # ignore position reports older than this at poll time
NEW_RUN_GAP_S = 7200  # same trip_id reappearing after this long is a new run


def _dist_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    y = math.radians(lat2 - lat1)
    return 6371000 * math.hypot(x, y)


def _record_stop(con: sqlite3.Connection, feed: str, v, first_seen: int) -> None:
    key = (feed, v.trip_id, first_seen)
    last = con.execute(
        "SELECT visit, stop_id FROM visits WHERE feed=? AND trip_id=? AND first_seen=? "
        "ORDER BY visit DESC LIMIT 1", key,
    ).fetchone()
    stopped = v.ts if v.stopped else None
    if last and last[1] == v.stop_id:
        con.execute(
            "UPDATE visits SET t_out=?, stopped_ts=COALESCE(stopped_ts, ?) "
            "WHERE feed=? AND trip_id=? AND first_seen=? AND visit=?",
            (v.ts, stopped, *key, last[0]),
        )
    else:
        con.execute("INSERT INTO visits VALUES (?,?,?,?,?,?,?,?)",
                    (*key, (last[0] + 1) if last else 0, v.stop_id, v.ts, v.ts, stopped))


def poll(con: sqlite3.Connection, feed: Feed) -> int:
    now = int(time.time())
    vehicles = [v for v in feed.vehicles() if now - v.ts <= STALE_S]
    with con:
        for v in vehicles:
            row = con.execute(
                "SELECT first_seen, last_seen, lat0, lon0, max_disp_m FROM sightings "
                "WHERE feed=? AND trip_id=? ORDER BY first_seen DESC LIMIT 1",
                (feed.key, v.trip_id),
            ).fetchone()
            if row and v.ts - row[1] <= NEW_RUN_GAP_S:
                if v.ts <= row[1]:
                    continue  # same report as last poll
                first_seen = row[0]
                disp = max(row[4], _dist_m(row[2], row[3], v.lat, v.lon))
                con.execute(
                    "UPDATE sightings SET last_seen=?, n=n+1, max_disp_m=? "
                    "WHERE feed=? AND trip_id=? AND first_seen=?",
                    (v.ts, disp, feed.key, v.trip_id, row[0]),
                )
            else:
                con.execute(
                    "INSERT OR IGNORE INTO sightings "
                    "(feed, trip_id, first_seen, last_seen, n, route_id, vehicle_id, lat0, lon0) "
                    "VALUES (?,?,?,?,1,?,?,?,?)",
                    (feed.key, v.trip_id, v.ts, v.ts, v.route_id, v.vehicle_id, v.lat, v.lon),
                )
                first_seen = v.ts
            if v.stop_id:
                _record_stop(con, feed.key, v, first_seen)
        # An empty response is treated as a failed poll, not as "no buses running".
        if vehicles:
            con.execute("INSERT OR REPLACE INTO polls VALUES (?,?,?)", (feed.key, now, len(vehicles)))
    return len(vehicles)


ALERTS_EVERY_S = 900


def poll_alerts(con: sqlite3.Connection, feed: Feed) -> None:
    now = int(time.time())
    with con:
        for aid, start, end, cause, effect, header, lines in feed.alerts():
            con.execute(
                "INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT (feed, id) DO UPDATE SET last_seen=excluded.last_seen, end_ts=excluded.end_ts",
                (feed.key, aid, now, now, start, end, cause, effect, header, lines))


def run(con: sqlite3.Connection, feeds: list[str], loop_s: int | None,
        duration_s: int | None = None) -> None:
    deadline = time.time() + duration_s if duration_s else None
    alerts_at = 0.0
    while True:
        t0 = time.time()
        if t0 - alerts_at >= ALERTS_EVERY_S:
            alerts_at = t0
            for key in feeds:
                try:
                    poll_alerts(con, FEEDS[key])
                except Exception as e:
                    print(f"{time.strftime('%F %T')} {key}: alerts FAILED {e!r}", file=sys.stderr, flush=True)
        for key in feeds:
            try:
                n = poll(con, FEEDS[key])
                print(f"{time.strftime('%F %T')} {key}: {n} vehicles", flush=True)
            except Exception as e:  # keep the loop alive through network blips
                print(f"{time.strftime('%F %T')} {key}: FAILED {e!r}", file=sys.stderr, flush=True)
        if not loop_s or (deadline and time.time() + loop_s > deadline):
            return
        time.sleep(max(1.0, loop_s - (time.time() - t0)))
