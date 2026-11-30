# Autocarros Fantasma Lisboa

Ghost buses for the Lisbon area: how many trips the timetable promises never
show up in the operators' live vehicle feeds. Method adapted from Chi Hack
Night's [Ghost Buses](https://chihacknight.org/projects/2022/11/11/ghost-buses)
project for the CTA.

| Operator | Schedule (GTFS) | Live vehicles |
|---|---|---|
| Carris Metropolitana (TML) | `api.carrismetropolitana.pt/v2/gtfs` | `api.carrismetropolitana.pt/v2/vehicles` (JSON) |
| Carris | `gateway.carris.pt/gateway/gtfs/api/v2.11/GTFS` | `…/GTFS/realtime/vehiclepositions` (GTFS-RT) |

In both, the live `trip_id` matches `trips.txt` in the schedule, so a trip can
be checked directly instead of inferred from positions.

## How it runs (GitHub Actions)

Three workflows do everything; nothing needs a server.

| Workflow | When | What |
|---|---|---|
| `collect.yml` | continuously, 30 min per run | polls both live feeds every minute, then rebuilds the page |
| `schedule.yml` | four times a day | snapshots today's and tomorrow's timetable, the operator's own figures and passenger numbers |
| `report.yml` | after every collect run (about every 25 min) | rebuilds the last 90 days and publishes the page to GitHub Pages |

GitHub's scheduler is unreliable (late by an hour or more, sometimes skipping
runs), so collection does not depend on it: each collect run starts its own
successor five minutes before it ends, starts the timetable snapshot at its
hours, and rebuilds the page once its own data is saved. The page (in
European Portuguese) is therefore at most about half an hour behind, and an
open page reloads itself when a newer one is published. The `schedule:` triggers remain only as a safety net that
restarts the chain if a run dies. A run that finds a younger run already
collecting exits at once, so the two mechanisms never pile up.

Collected data lives on a separate `data` branch as small gzipped CSV files
(layout in `ghostbuses/archive.py`), written by `scripts/data-branch.sh`.

Setup, once:

1. Push this repository to GitHub as a **public** repository. Collection uses
   about 54,000 Actions minutes a month, which is free only on public repos.
2. Settings → Actions → General → Workflow permissions: **Read and write**.
3. Settings → Pages → Source: **GitHub Actions**.
4. Actions tab: run *Snapshot timetables* and *Collect vehicle positions* once
   by hand to check they pass. After that they run on their own.

The timetable snapshot matters: operators replace their GTFS often (Carris
publishes only about two weeks ahead) and trip IDs change between versions, so
the timetable for a day has to be captured on that day.

## Run it locally

Needs Python 3.10+ and `pip install -r requirements.txt`.

```sh
python -m ghostbuses collect --loop 60   # polls both feeds every minute into data/ghostbuses.sqlite
python -m ghostbuses schedule            # snapshot today's + tomorrow's timetable
python -m ghostbuses report              # writes out/index.html, report.json and ghost_trips.csv
```

To analyse what Actions has collected: check out the `data` branch somewhere,
then `python -m ghostbuses --db all.sqlite build --archive <that dir>` and
`python -m ghostbuses --db all.sqlite report`.

## Method

- **Scheduled**: every trip whose service is active on the date, with its first
  departure and last arrival from `stop_times.txt`.
- **Evaluable**: the collector polled successfully through the trip's whole
  scheduled span (no gap over `--max-gap`, default 5 min). Trips that overlap
  collector downtime are left out, not counted as ghosts.
- **Ran**: the trip's ID appeared live (from 30 min before to 60 min after its
  scheduled span) and the vehicle moved at least 200 m.
- **Never moved**: the ID appeared but the vehicle stayed within 200 m.
- **Didn't finish**: the ID appeared and the vehicle moved, but it left the
  live feed without ever being seen at a stop in the final third of the trip
  (turned back, diverted, taken out of service).
- **Ghost**: the ID never appeared.
- **Trip duration**: per line, the end-to-end time by the timetable (average,
  shortest, longest) and the median observed time from leaving the first stop
  to reaching the last (Carris Metropolitana only).
- **Kilometres**: each trip's route length is measured along its shape in the
  timetable. The report totals scheduled km and km not run (ghost, never
  moved, didn't finish) per line and per operator.
- **Untracked line**: no trip on the line was ever seen moving. The line is
  listed separately and excluded from totals.

## Punctuality grades

The live feeds attach a stop to each vehicle. The moment that stop changes
is, to within one poll, when the vehicle reached a stop. Each
trip that ran is timed at up to three checkpoints: leaving its first stop,
reaching a middle stop, reaching its last stop.

- **On time**: 1 minute early to 5 minutes late (the usual transit standard).
- **Grade** per line = share of on-time timings as a mark from 1 to 20, like
  Portuguese school exams: 20 is every timing on time, 70% on time earns the
  pass mark of 10 (linear on each side). Every line with a timing gets a
  grade; under 20 timings it is marked provisional.
- The report also breaks punctuality and ghost rate down by day of the week.
- A stop is only timed if the collector watched the bus reach it.
- The two feeds mean different things by a vehicle's stop: Carris
  Metropolitana gives the stop ahead, Carris the stop just passed (checked
  against stop coordinates). `Feed.stop_is_next` records this. Carris trips
  are therefore timed at the middle and last stop only.
- Thresholds live at the top of `ghostbuses/punctuality.py`.

On very frequent lines riders care about even gaps between buses more than the
timetable; this grade does not measure that.

## The operator's own count

Carris Metropolitana publishes, per line and day, how many trips were
scheduled and how many it counts as run (`/v2/metrics/service/all`, about two
weeks of history). The timetable workflow archives it, and the report shows its
"not run" share beside ours for the same days as an independent check.

## Passenger weighting and service alerts

Both use Carris Metropolitana data only; Carris publishes neither.

- **Riders affected**: the operator's passengers per line per day
  (`/v2/metrics/demand/by_line`) divided by its trips on the same days gives
  typical riders per trip; each failed trip counts for that many riders.
- **Service alerts**: `/v2/alerts` is polled every 15 minutes while
  collecting. Notices of delays, diversions and reduced or modified service
  are kept; a failed trip is marked when one covered its line at its scheduled
  time.

## Data licence

Carris Metropolitana / TML data is published under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/); credit TML when
reusing anything derived from it. The report page carries the credit.

## Carris trips after midnight

Carris writes the trips that run after midnight as 00:xx on the same service
day, where the standard is 24:xx. Left alone, every night bus looked like a
ghost at the start of the day. The snapshot finds, per line, the trips before
the longest pause in its day (or every trip of a line that only runs before
dawn) and moves them 24 hours later. Checked against one night of sightings:
109 of 110 moved trips between 00:30 and 04:00 were seen at their new time.

## Limits

- A bus with a dead tracker, or one run under a different trip ID, looks like a
  ghost. The numbers are an upper bound on missed service.
- Buses only. Carris trams, funiculars and the Santa Justa lift are left out
  (`exclude_lines` in `ghostbuses/feeds.py`): many trams run without
  reporting their trip, which made them look like ghosts.
- Metro, CP, Fertagus and the ferries are not covered; add them in
  `ghostbuses/feeds.py` if they publish live trip-level data.
