"""Compare scheduled trips with what the live feeds showed.

A scheduled trip is *evaluable* only if the collector was polling for its whole
scheduled span (no gap longer than --max-gap). Each evaluable trip is then:
  ran         its trip_id appeared in the live feed and the vehicle moved
  stationary  its trip_id appeared but the vehicle never moved >= 200 m
  unfinished  it appeared and moved, but left the live feed without being seen
              on the final third of its stops
  ghost       its trip_id never appeared
Lines where no trip was ever seen moving are reported as untracked instead.
"""
from __future__ import annotations

import bisect
import csv
import json
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from . import punctuality
from .feeds import FEEDS
from .schedule import TZ

GHOST_LIST_DAYS, GHOST_LIST_MAX = 7, 3000  # what the page embeds; the CSV has everything
EARLY_S, LATE_S = 30 * 60, 60 * 60  # how far outside its scheduled span a trip may be seen
MOVED_M = 200
# Alert effects that mean service was actually disrupted (not timetable notices).
DISRUPTIVE = ("NO_SERVICE", "REDUCED_SERVICE", "SIGNIFICANT_DELAYS", "DETOUR", "MODIFIED_SERVICE")
ALERT_LIST_MAX = 60


def covered_segments(polls: list[int], max_gap: int) -> list[tuple[int, int]]:
    segs: list[tuple[int, int]] = []
    for t in polls:
        if segs and t - segs[-1][1] <= max_gap:
            segs[-1] = (segs[-1][0], t)
        else:
            segs.append((t, t))
    return segs


def _blank() -> dict:
    return {"scheduled": 0, "ran": 0, "unfinished": 0, "stationary": 0, "ghost": 0,
            "km": 0.0, "km_lost": 0.0,  # route km of checked trips, and of those that failed
            "checkpoints": 0, "early": 0, "ontime": 0, "late": 0}


def _finish(bucket: dict, delays: list[int] | None = None) -> None:
    bucket["km"], bucket["km_lost"] = round(bucket["km"], 1), round(bucket["km_lost"], 1)
    bucket["grade"] = punctuality.grade(bucket["ontime"], bucket["checkpoints"])
    bucket["provisional"] = bucket["checkpoints"] < punctuality.FIRM_CHECKPOINTS
    if delays:
        bucket["median_delay_s"] = sorted(delays)[len(delays) // 2]


def analyse(con: sqlite3.Connection, feed: str, start: str | None, end: str | None, max_gap: int) -> dict:
    polls = [r[0] for r in con.execute("SELECT ts FROM polls WHERE feed=? ORDER BY ts", (feed,))]
    segs = covered_segments(polls, max_gap)
    seg_starts = [s for s, _ in segs]

    seen: dict[str, list[tuple]] = defaultdict(list)
    for tid, a, b, disp, o1, o2, o3, fin in con.execute(
        "SELECT trip_id, first_seen, last_seen, max_disp_m, obs_first, obs_mid, obs_last, finished "
        "FROM sightings WHERE feed=?", (feed,)
    ):
        seen[tid].append((a, b, disp, o1, o2, o3, fin))

    lines: dict[str, dict] = {}
    trips: list[tuple] = []
    line_delays: dict[str, list[int]] = defaultdict(list)
    line_durations: dict[str, list[int]] = defaultdict(list)  # observed first stop -> last stop
    not_evaluable = 0
    q = "SELECT service_date, trip_id, line, line_name, start_ts, end_ts, mid_ts, direction, km FROM scheduled WHERE feed=?"
    args: list = [feed]
    if start:
        q, args = q + " AND service_date>=?", args + [start]
    if end:
        q, args = q + " AND service_date<=?", args + [end]
    ghosts: list[dict] = []
    skip = re.compile(FEEDS[feed].exclude_lines) if FEEDS[feed].exclude_lines else None
    excluded: set[str] = set()
    for date, tid, line, name, s, e, mid, direction, km in con.execute(q, args):
        if skip and skip.search(line or ""):
            excluded.add(line)
            continue
        i = bisect.bisect_right(seg_starts, s) - 1
        if i < 0 or e > segs[i][1]:
            not_evaluable += 1
            continue
        runs = [r for r in seen.get(tid, ()) if r[0] <= e + LATE_S and r[1] >= s - EARLY_S]
        if not runs:
            status = "ghost"
        elif max(r[2] for r in runs) < MOVED_M:
            status = "stationary"
        elif any(r[6] == 0 for r in runs) and not any(r[6] == 1 for r in runs):
            status = "unfinished"
        else:
            status = "ran"
        ln = lines.setdefault(line, {"line": line, "name": name, **_blank()})
        ln["scheduled"] += 1
        ln[status] += 1
        km = float(km or 0.0)
        lost = km if status != "ran" else 0.0
        ln["km"] += km
        ln["km_lost"] += lost
        if status in ("ghost", "unfinished"):
            ghosts.append({"outcome": status, "date": date, "start": s, "end": e, "line": line, "name": name,
                           "direction": direction, "trip_id": tid})
        # Punctuality: observed minus scheduled time at each checkpoint we caught.
        delays = []
        if status in ("ran", "unfinished"):
            for due, i in ((s, 3), (mid, 4), (e, 5)):
                obs = next((r[i] for r in runs if r[i]), None)
                if obs and due and punctuality.classify(obs - due):
                    delays.append(obs - due)
        if status == "ran":
            dep = next((r[3] for r in runs if r[3]), None)
            arr = next((r[5] for r in runs if r[5]), None)
            if dep and arr and 0 < arr - dep < 4 * 3600:
                line_durations[line].append(arr - dep)
        line_delays[line] += delays
        trips.append((line, datetime.fromtimestamp(s, TZ).hour, date, status, delays, km, lost))

    # A line on which no vehicle was ever seen moving (on any trip, checked or
    # not) is not being tracked at all
    # (e.g. Carris' funiculars and the Santa Justa lift). Calling its whole
    # timetable "ghost" would be wrong, so it is listed separately and left out
    # of every total.
    moving = {line for (line,) in con.execute(
        "SELECT DISTINCT s.line FROM sightings g JOIN scheduled s "
        "ON s.feed=g.feed AND s.trip_id=g.trip_id WHERE g.feed=? AND g.max_disp_m>=?",
        (feed, MOVED_M))}
    for ln in lines.values():
        ln["untracked"] = ln["line"] not in moving
    totals, hours, days = _blank(), defaultdict(_blank), defaultdict(_blank)
    # Service alerts: was a failed trip covered by a published disruption notice?
    by_line: dict[str, list[tuple]] = defaultdict(list)
    disruptive = con.execute(
        f"SELECT start_ts, end_ts, cause, effect, header, lines FROM alerts WHERE feed=? "
        f"AND effect IN ({','.join('?' * len(DISRUPTIVE))}) ORDER BY start_ts", (feed, *DISRUPTIVE)).fetchall()
    for a in disruptive:
        for line in (a[5] or "").split():
            by_line[line].append(a)
    for g in ghosts:
        g["alert"] = next((a[4] for a in by_line.get(g["line"], ())
                           if (a[0] or 0) <= g["start"] <= (a[1] or 1 << 62)), "")
    ghosts = sorted((g for g in ghosts if not lines[g["line"]]["untracked"]),
                    key=lambda g: (g["start"], g["line"]))
    recent_days = sorted({g["date"] for g in ghosts})[-GHOST_LIST_DAYS:]
    recent = [g for g in ghosts if g["date"] in recent_days][-GHOST_LIST_MAX:]
    all_delays: list[int] = []
    weekdays = [_blank() for _ in range(7)]  # Monday first, by service date
    weekday_delays: list[list[int]] = [[] for _ in range(7)]
    for line, hour, date, status, delays, km, lost in trips:
        tracked = not lines[line]["untracked"]
        dow = datetime.strptime(date, "%Y%m%d").weekday()
        for bucket in (lines[line], *((totals, hours[hour], days[date], weekdays[dow]) if tracked else ())):
            if bucket is not lines[line]:
                bucket["scheduled"] += 1
                bucket[status] += 1
                bucket["km"] += km
                bucket["km_lost"] += lost
            for d in delays:
                bucket["checkpoints"] += 1
                bucket[punctuality.classify(d)] += 1
        if tracked:
            all_delays += delays
            weekday_delays[dow] += delays
    for ln in lines.values():
        _finish(ln, line_delays[ln["line"]])
    _finish(totals, all_delays)
    for b, d in zip(weekdays, weekday_delays):
        _finish(b, d)
    for b in (*hours.values(), *days.values()):
        _finish(b)

    # The operator's own count, for the same days we have checked trips on.
    official = None
    ours = sorted(days)
    if ours:
        marks = ",".join("?" * len(ours))
        tot = [0, 0]
        covered = set()
        for line, date, total, passed in con.execute(
            f"SELECT line, service_date, total, passed FROM official "
            f"WHERE feed=? AND service_date IN ({marks})", (feed, *ours)):
            covered.add(date)
            tot[0] += total
            tot[1] += passed
            if line in lines:
                o = lines[line].setdefault("official", {"total": 0, "passed": 0})
                o["total"] += total
                o["passed"] += passed
        if covered:
            official = {"total": tot[0], "passed": tot[1], "from": min(covered), "to": max(covered)}
    if official is None:  # their figures lag a day or two: show their latest day instead
        row = con.execute(
            "SELECT service_date, sum(total), sum(passed) FROM official WHERE feed=? "
            "GROUP BY service_date ORDER BY service_date DESC LIMIT 1", (feed,)).fetchone()
        if row:
            official = {"total": row[1], "passed": row[2], "from": row[0], "to": row[0], "other_days": True}

    # How long one end-to-end trip takes: by the timetable (average, shortest and
    # longest over every scheduled trip) and as observed, where a bus was timed
    # both leaving its first stop and reaching its last.
    for line, avg, lo_s, hi_s in con.execute(
        "SELECT line, avg(end_ts - start_ts), min(end_ts - start_ts), max(end_ts - start_ts) "
        "FROM scheduled WHERE feed=? GROUP BY line", (feed,)):
        if line in lines:
            lines[line]["trip_min"] = round(avg / 60)
            lines[line]["trip_min_range"] = [round(lo_s / 60), round(hi_s / 60)]
    for line, ds in line_durations.items():
        ds.sort()
        lines[line]["trip_min_observed"] = round(ds[len(ds) // 2] / 60)
        lines[line]["trip_observed_n"] = len(ds)

    # Length of one trip on each line. Lines have variants and two directions, so
    # give the average over every scheduled trip plus the shortest and longest.
    for line, avg, lo_km, hi_km in con.execute(
        "SELECT line, avg(km), min(km), max(km) FROM scheduled "
        "WHERE feed=? AND km > 0 GROUP BY line", (feed,)):
        if line in lines:
            lines[line]["route_km"] = round(avg, 1)
            lines[line]["route_km_range"] = [round(lo_km, 1), round(hi_km, 1)]

    # Passenger weighting: typical riders per trip on each line, from the operator's
    # passenger counts and its own trip counts on the same days. A failed trip then
    # counts for as many riders as that line usually carries per trip.
    riders = None
    per_trip = {line: q / t for line, q, t in con.execute(
        "SELECT d.line, sum(d.qty), sum(o.total) FROM demand d JOIN official o "
        "ON o.feed=d.feed AND o.service_date=d.service_date AND o.line=d.line "
        "WHERE d.feed=? GROUP BY d.line HAVING sum(o.total) > 0", (feed,))}
    if per_trip:
        affected = carried = 0.0
        for ln in lines.values():
            ppt = per_trip.get(ln["line"])
            if ppt is None or ln["untracked"]:
                continue
            failed = ln["ghost"] + ln["unfinished"] + ln["stationary"]
            ln["riders_per_trip"] = round(ppt, 1)
            ln["riders_affected"] = round(failed * ppt)
            affected += failed * ppt
            carried += ln["scheduled"] * ppt
        riders = {"affected": round(affected), "expected": round(carried)}

    lo, hi = (segs[0][0], segs[-1][1]) if segs else (0, 0)
    alerts = [{"start": a[0], "end": a[1], "cause": a[2], "effect": a[3], "header": a[4],
               "lines": (a[5] or "").split()}
              for a in disruptive if (a[0] or 0) <= hi and (a[1] or 1 << 62) >= lo]
    failed_listed = [g for g in ghosts]
    return {
        "name": FEEDS[feed].name,
        "excluded_lines": sorted(excluded),
        "excluded_reason": FEEDS[feed].exclude_reason,
        "official": official,
        "riders": riders,
        "alerts": alerts[-ALERT_LIST_MAX:],
        "alerts_total": len(alerts),
        "failed_with_alert": sum(1 for g in failed_listed if g["alert"]),
        "failed_total": len(failed_listed),
        "polls": len(polls),
        "covered": [{"from": a, "to": b} for a, b in segs],
        "not_evaluable": not_evaluable,
        "totals": totals,
        "lines": sorted(lines.values(), key=lambda l: l["line"]),
        "hours": [{"hour": h, **v} for h, v in sorted(hours.items())],
        "ghost_trips": [[g["date"], g["start"], g["end"], g["line"], g["direction"], g["trip_id"], g["outcome"],
                         g["alert"]]
                        for g in recent],
        "_all_ghosts": ghosts,
        "weekdays": [{"weekday": i, **v} for i, v in enumerate(weekdays)],
        "days": [{"date": d, **v} for d, v in sorted(days.items())],
    }


def run(con: sqlite3.Connection, feeds: list[str], start: str | None, end: str | None,
        max_gap: int, out_dir: str) -> None:
    if con.execute("SELECT 1 FROM visits LIMIT 1").fetchone():  # a collector's own database
        punctuality.fill_observations(con, punctuality.checkpoints_from_db(con))
    data = {
        "generated": int(time.time()),
        "max_gap_s": max_gap,
        "feeds": {f: analyse(con, f, start, end, max_gap) for f in feeds},
    }
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "ghost_trips.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["operator", "outcome", "service_date", "line", "route", "direction",
                    "scheduled_departure", "scheduled_arrival", "trip_id", "service_alert"])
        for feed in data["feeds"].values():
            for g in feed.pop("_all_ghosts"):
                hm = lambda t: datetime.fromtimestamp(t, TZ).strftime("%Y-%m-%d %H:%M")
                w.writerow([feed["name"], g["outcome"], g["date"], g["line"], g["name"], g["direction"],
                            hm(g["start"]), hm(g["end"]), g["trip_id"], g["alert"]])
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    (out / "report.json").write_text(payload, encoding="utf-8")
    template = (Path(__file__).parent / "report_template.html").read_text(encoding="utf-8")
    (out / "index.html").write_text(
        "<!doctype html>\n<html lang=\"pt-PT\">\n" + template.replace("/*__DATA__*/null", payload.replace("</", "<\\/")), encoding="utf-8"
    )
    for f, d in data["feeds"].items():
        t = d["totals"]
        pct = 100 * t["ghost"] / t["scheduled"] if t["scheduled"] else 0
        ot = 100 * t["ontime"] / t["checkpoints"] if t["checkpoints"] else 0
        print(f"{d['name']}: {t['scheduled']} evaluable trips, {t['ran']} ran, "
              f"{t['unfinished']} unfinished, {t['stationary']} stationary, {t['ghost']} ghost ({pct:.1f}%); "
              f"{d['not_evaluable']} not evaluable; on time at {t['ontime']}/{t['checkpoints']} "
              f"checkpoints ({ot:.1f}%)")
    print(f"wrote {out/'report.json'}, {out/'ghost_trips.csv'} and {out/'index.html'}")
