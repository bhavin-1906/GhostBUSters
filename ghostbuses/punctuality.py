"""Turn the collector's stop visits into observed times at three checkpoints.

The live feeds say which stop a vehicle is heading to. The last moment a
vehicle still reported stop S as its target is, to within one poll, when it
reached S. For each trip we keep that moment for its first stop (departure),
a middle stop and its last stop, and later compare them with the timetable.
"""
from __future__ import annotations

import sqlite3

HALF_POLL_S = 30   # a target change is noticed up to one poll late; split the difference
SETTLE_S = 120     # a visit still open this close to the end of collection is not trusted

EARLY_S, LATE_S = -60, 300          # on time: up to 1 min early, up to 5 min late
PLAUSIBLE = (-30 * 60, 90 * 60)     # anything outside is a mismatch, not a delay
MIN_CHECKPOINTS = 20                # below this a line gets no grade


def classify(delay_s: int) -> str | None:
    if not PLAUSIBLE[0] <= delay_s <= PLAUSIBLE[1]:
        return None
    return "early" if delay_s < EARLY_S else "late" if delay_s > LATE_S else "ontime"


def grade(ontime: int, n: int) -> int | None:
    """Mark out of 20, as in Portuguese school exams: the on-time share scaled to 1-20.

    10 (half of timings on time) is the pass mark; 20 means every timing was on time.
    """
    if n < MIN_CHECKPOINTS:
        return None
    return max(1, round(20 * ontime / n))


def fill_observations(con: sqlite3.Connection,
                      checkpoints: dict[tuple[str, str], tuple[str, str, str]]) -> int:
    """Set sightings.obs_* from the visits table. checkpoints: (feed, trip_id) -> stop ids."""
    end = dict(con.execute("SELECT feed, max(ts) FROM polls GROUP BY feed"))
    visits: dict[tuple, list] = {}
    for feed, trip, fs, stop, t_in, t_out, stopped in con.execute(
        "SELECT feed, trip_id, first_seen, stop_id, t_in, t_out, stopped_ts FROM visits "
        "ORDER BY feed, trip_id, first_seen, visit"
    ):
        visits.setdefault((feed, trip, fs), []).append((stop, t_out, stopped))

    updates = []
    for (feed, trip, fs), vs in visits.items():
        cp = checkpoints.get((feed, trip))
        if not cp:
            continue
        first, mid, last = cp
        horizon = end.get(feed, 0) - SETTLE_S

        def reached(i: int) -> int | None:
            stop, t_out, stopped = vs[i]
            if stopped:
                return stopped
            closed = i < len(vs) - 1 or t_out < horizon
            return t_out + HALF_POLL_S if closed else None

        obs_first = obs_mid = obs_last = None
        # Departure: we must have watched the vehicle sit at the first stop and then leave it.
        if vs[0][0] == first and len(vs) > 1:
            obs_first = vs[0][1] + HALF_POLL_S
        for i in range(len(vs)):
            if vs[i][0] == mid:
                obs_mid = reached(i)
                break
        if len(vs) > 1 and vs[-1][0] == last:
            obs_last = reached(len(vs) - 1)
        if obs_first or obs_mid or obs_last:
            updates.append((obs_first, obs_mid, obs_last, feed, trip, fs))
    with con:
        con.executemany(
            "UPDATE sightings SET obs_first=?, obs_mid=?, obs_last=? "
            "WHERE feed=? AND trip_id=? AND first_seen=?", updates)
    return len(updates)


def checkpoints_from_db(con: sqlite3.Connection) -> dict[tuple[str, str], tuple[str, str, str]]:
    return {
        (feed, trip): (a, b, c)
        for feed, trip, a, b, c in con.execute(
            "SELECT feed, trip_id, stop_first, stop_mid, stop_last FROM scheduled "
            "WHERE stop_first IS NOT NULL ORDER BY service_date")
    }
