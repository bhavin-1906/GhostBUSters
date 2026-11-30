"""Snapshot the trips the published GTFS promises for given service dates."""
from __future__ import annotations

import csv
import io
import math
import sqlite3
import tempfile
import urllib.request
import zipfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .feeds import FEEDS, USER_AGENT, Feed

TZ = ZoneInfo("Europe/Lisbon")
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _rows(z: zipfile.ZipFile, name: str):
    if name not in z.namelist():
        return
    with z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))


def _secs(hms: str) -> int:
    h, m, s = hms.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def service_day_start(date: str) -> int:
    """Unix time of 'noon minus 12h' on the service date, as GTFS defines time zero."""
    noon = datetime(int(date[:4]), int(date[4:6]), int(date[6:]), 12, tzinfo=TZ)
    return int(noon.timestamp()) - 12 * 3600


def active_services(z: zipfile.ZipFile, date: str) -> set[str]:
    weekday = WEEKDAYS[datetime.strptime(date, "%Y%m%d").weekday()]
    active = {
        r["service_id"] for r in _rows(z, "calendar.txt")
        if r[weekday] == "1" and r["start_date"] <= date <= r["end_date"]
    }
    for r in _rows(z, "calendar_dates.txt"):
        if r["date"] == date:
            (active.add if r["exception_type"] == "1" else active.discard)(r["service_id"])
    return active


def snapshot(con: sqlite3.Connection, feed: Feed, dates: list[str]) -> dict[str, int]:
    with tempfile.TemporaryFile() as tmp:
        req = urllib.request.Request(feed.gtfs_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=600) as r:
            while chunk := r.read(1 << 20):
                tmp.write(chunk)
        z = zipfile.ZipFile(tmp)
        version = next((r.get("feed_version", "") for r in _rows(z, "feed_info.txt")), "")
        routes = {r["route_id"]: r for r in _rows(z, "routes.txt")}
        # Carris Metropolitana renumbered many stops; its live feed still reports the
        # old numbers. Record a stop as "id|old id|..." so either form matches.
        alias = {}
        for r in _rows(z, "stops.txt"):
            ids = dict.fromkeys([r["stop_id"], *filter(None, (r.get("legacy_ids") or "").split("|"))])
            alias[r["stop_id"]] = "|".join(ids)
        aka = lambda sid: alias.get(sid, sid)
        services = {d: active_services(z, d) for d in dates}
        wanted = set().union(*services.values())
        trips = {r["trip_id"]: r for r in _rows(z, "trips.txt") if r["service_id"] in wanted}

        # stop_times is huge (1 GB for Carris Metropolitana): stream it once.
        stops: dict[str, list[tuple[int, str, int, int]]] = {}  # seq, stop_id, arrive, depart
        with z.open("stop_times.txt") as f:
            reader = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))
            head = next(reader)
            i_trip, i_arr, i_dep, i_stop, i_seq = (head.index(c) for c in (
                "trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"))
            for row in reader:
                tid = row[i_trip]
                if tid not in trips:
                    continue
                arr, dep = row[i_arr] or row[i_dep], row[i_dep] or row[i_arr]
                if not arr:
                    continue  # untimed stop
                stops.setdefault(tid, []).append((int(row[i_seq]), row[i_stop], _secs(arr), _secs(dep)))
        for seq in stops.values():
            seq.sort()

        # Route length per shape, measured point to point (the feeds disagree on
        # the unit of their own distance column, so it is not used).
        wanted_shapes = {t.get("shape_id") for t in trips.values()} - {None, ""}
        points: dict[str, list[tuple[int, float, float]]] = {}
        for r in _rows(z, "shapes.txt"):
            if r["shape_id"] in wanted_shapes:
                points.setdefault(r["shape_id"], []).append(
                    (int(r["shape_pt_sequence"]), float(r["shape_pt_lat"]), float(r["shape_pt_lon"])))
        shape_km = {}
        for sid, pts in points.items():
            pts.sort()
            total = 0.0
            for (_, a, b), (_, c, d) in zip(pts, pts[1:]):
                x = math.radians(d - b) * math.cos(math.radians((a + c) / 2))
                total += 6371.0 * math.hypot(x, math.radians(c - a))
            shape_km[sid] = round(total, 2)
        del points

    # Some timetables (Carris) write the trips that run after midnight as 00:xx
    # instead of 24:xx. Find them per line: the trips before the longest pause in
    # a line's day are the tail of its service and really run 24 hours later. A
    # line that only runs before dawn is a night line and wraps entirely.
    wraps: set[str] = set()
    if feed.after_midnight_as_early:
        DAWN = 6 * 3600
        for date in dates:
            by_line: dict[str, list[tuple[int, str]]] = {}
            for tid, t in trips.items():
                if t["service_id"] in services[date] and tid in stops:
                    by_line.setdefault(t["route_id"], []).append((stops[tid][0][3], tid))
            for starts in by_line.values():
                starts.sort()
                if starts[-1][0] < DAWN + 1800:
                    wraps.update(tid for _, tid in starts)
                    continue
                if len(starts) < 2:
                    continue
                gap, cut = max((b[0] - a[0], i) for i, (a, b) in enumerate(zip(starts, starts[1:])))
                if starts[cut][0] < DAWN and gap > 3600:
                    wraps.update(tid for _, tid in starts[:cut + 1])

    counts = {}
    with con:
        for date in dates:
            day0 = service_day_start(date)
            next_day0 = service_day_start(
                (datetime.strptime(date, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d"))
            rows = []
            for tid, t in trips.items():
                if t["service_id"] not in services[date] or tid not in stops:
                    continue
                seq = stops[tid]
                base = day0 if tid not in wraps else next_day0
                first, last = seq[0], seq[-1]
                # Middle checkpoint: the stop nearest the middle that the trip serves
                # only once, so a sighting there cannot be confused with another pass.
                once = {sid for sid in (x[1] for x in seq) if sum(y[1] == sid for y in seq) == 1}
                inner = [x for x in seq[1:-1] if x[1] in once] or [seq[len(seq) // 2]]
                mid = min(inner, key=lambda x: abs(seq.index(x) - len(seq) // 2))
                # Final third of the trip, minus stops also served earlier: being
                # seen at any of these means the vehicle got near the end.
                cut = len(seq) - max(1, len(seq) // 3)
                earlier = {x[1] for x in seq[:cut]}
                tail = [x[1] for x in seq[cut:] if x[1] not in earlier]
                route = routes.get(t["route_id"], {})
                rows.append((
                    feed.key, date, tid, t["route_id"],
                    route.get("route_short_name") or t["route_id"], route.get("route_long_name", ""),
                    t.get("direction_id", ""), base + first[3], base + last[2], version,
                    aka(first[1]), aka(mid[1]), base + mid[2], aka(last[1]),
                    " ".join(dict.fromkeys(aka(s) for s in tail)), shape_km.get(t.get("shape_id")),
                ))
            con.execute("DELETE FROM scheduled WHERE feed=? AND service_date=?", (feed.key, date))
            con.executemany("INSERT INTO scheduled VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            counts[date] = len(rows)
    return counts


def run(con: sqlite3.Connection, feeds: list[str], dates: list[str] | None) -> None:
    if not dates:
        today = datetime.now(TZ).date()
        dates = [(today + timedelta(days=d)).strftime("%Y%m%d") for d in (0, 1)]
    for key in feeds:
        for date, n in snapshot(con, FEEDS[key], dates).items():
            print(f"{key} {date}: {n} scheduled trips", flush=True)
        try:  # the operator only keeps about two weeks, so save it while it is there
            rows = FEEDS[key].official()
        except Exception as e:
            print(f"{key}: operator's own figures unavailable ({e!r})", flush=True)
            continue
        if rows:
            agg: dict[tuple[str, str], list[int]] = {}
            for date, line, total, passed in rows:  # a line can span several operating areas
                t = agg.setdefault((date, line), [0, 0])
                t[0] += total
                t[1] += passed
            with con:
                con.executemany("INSERT OR REPLACE INTO official VALUES (?,?,?,?,?)",
                                [(key, d, l, t, p) for (d, l), (t, p) in agg.items()])
            print(f"{key}: operator's own figures for {len({d for d, _ in agg})} days", flush=True)
        try:
            demand = FEEDS[key].demand()
        except Exception as e:
            print(f"{key}: passenger numbers unavailable ({e!r})", flush=True)
            continue
        if demand:
            with con:
                con.executemany("INSERT OR REPLACE INTO demand VALUES (?,?,?,?)",
                                [(key, d, l, q) for d, l, q in demand])
            print(f"{key}: passenger numbers for {len({d for d, _, _ in demand})} days", flush=True)
