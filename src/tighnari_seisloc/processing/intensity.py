"""P-Alert station intensity from 1 Hz real-time PGA, gated by the located event.

The P-Alert stream carries PGA only, so every level, 5弱 and above included, is a
PGA conversion of the CWA 2020 scale (which uses PGV from 5弱 up). Results are
labelled as such wherever they are shown.
"""

from bisect import bisect_right
import math

import numpy as np

# CWA 2020 PGA thresholds in gal; level i covers [THRESHOLDS[i-1], THRESHOLDS[i]).
THRESHOLDS = (0.8, 2.5, 8.0, 25.0, 80.0, 140.0, 250.0, 440.0, 800.0)
LABELS = ("0", "1", "2", "3", "4", "5弱", "5強", "6弱", "6強", "7")
SCALE = "CWA-2020-PGA"

VP_KM_S = 6.0
VS_KM_S = 3.5
PRE_ONSET_S = 5.0
NOISE_WINDOW_S = 60.0
NEIGHBOR_KM = 20.0
# A neighbour confirms a reading only if it is itself at level 1 and above its own
# background. In dense networks (city school clusters) two unrelated noise bursts often
# coincide, so a station with many neighbours needs more than one confirmation.
DENSE_NEIGHBORS = 10
DENSE_CONFIRMATIONS = 2
# The same wave reaches neighbours within seconds: a confirming neighbour's peak must
# lie within this many seconds (plus the S travel-time difference) of the station's.
# Larger events shake longer, so the tolerance grows with the shaking window.
PEAK_SYNC_S = 5.0
PEAK_SYNC_FRACTION = 0.2
# Shaking decays with distance: a station is not felt when, among at least
# NEARER_MIN_STATIONS stations within NEARER_DISTANCE_RATIO of its epicentral distance,
# the NEARER_PERCENTILE-th PGA stays below NEARER_PGA_RATIO of its own (site
# amplification explains some of that, not most stations being quieter). A percentile,
# not the maximum, because one noisy station among hundreds would excuse anything.
# Only beyond NEARER_MIN_KM: closer in, location error swamps the distance ratio.
NEARER_MIN_KM = 50.0
NEARER_DISTANCE_RATIO = 0.67
NEARER_MIN_STATIONS = 5
NEARER_PERCENTILE = 75
NEARER_PGA_RATIO = 0.5
ISOLATED_MIN_PGA = THRESHOLDS[1]
MIN_FELT_STATIONS = 3
MAX_NEAREST_KM = 300.0
MIN_COVERAGE = 0.6
NOISE_FACTOR = 2.0
# Sequences: an event's window ends this long before a later event's P arrival, and a
# station needs this much of its own S wave before the cut to keep a reading.
CUT_BEFORE_P_S = 1.0
MIN_AFTER_S_S = 3.0
# An earlier event this much smaller cannot dominate a later event's peaks.
CLEARLY_SMALLER = 0.5
OVERLAP_SEARCH_S = 600.0
# Shaking after the S arrival: 60 s at M5, +30 s per unit above, -20 s per unit below,
# never under MIN_SHAKING_S. Small events' long windows mostly collect cultural noise.
MIN_SHAKING_S = 15.0

# North-to-south-to-east order used by CWA county lists.
COUNTY_ORDER = (
    "基隆市", "臺北市", "新北市", "桃園市", "新竹縣", "新竹市", "苗栗縣", "臺中市",
    "彰化縣", "南投縣", "雲林縣", "嘉義縣", "嘉義市", "臺南市", "高雄市", "屏東縣",
    "宜蘭縣", "花蓮縣", "臺東縣", "澎湖縣", "金門縣", "連江縣",
)


def intensity_index(pga):
    return bisect_right(THRESHOLDS, pga) if pga is not None and math.isfinite(pga) else -1


def label(index):
    return LABELS[index] if 0 <= index < len(LABELS) else "—"


def distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def shaking_after_s(magnitude):
    """Seconds after the S arrival in which a peak still belongs to the event."""
    if magnitude is None or not math.isfinite(magnitude):
        return 60.0
    if magnitude >= 5.0:
        return min(180.0, 60.0 + 30.0 * (magnitude - 5.0))
    return max(MIN_SHAKING_S, 60.0 - 20.0 * (5.0 - magnitude))


def station_window(event, station):
    """(start, end) epoch seconds in which the station's peak may belong to the event."""
    depth = max(0.0, float(event.get("depth_km") or 0.0))
    epicentral = distance_km(event["lat"], event["lon"], station["lat"], station["lon"])
    hypocentral = math.hypot(epicentral, depth)
    start = event["origin"] + hypocentral / VP_KM_S - PRE_ONSET_S
    end = event["origin"] + hypocentral / VS_KM_S + shaking_after_s(event.get("magnitude"))
    return start, end, epicentral


def event_span(event, stations):
    """Earliest noise start and latest window end over stations in range of the event."""
    ends = [
        station_window(event, s)[1]
        for s in stations.values()
        if distance_km(event["lat"], event["lon"], s["lat"], s["lon"]) <= MAX_NEAREST_KM + 200
    ]
    return event["origin"] - NOISE_WINDOW_S, max(ends, default=event["origin"])


def s_arrival(event, station):
    depth = max(0.0, float(event.get("depth_km") or 0.0))
    epicentral = distance_km(event["lat"], event["lon"], station["lat"], station["lon"])
    return event["origin"] + math.hypot(epicentral, depth) / VS_KM_S


def clearly_smaller(first, second):
    """True when ``first`` is known to be at least CLEARLY_SMALLER below ``second``."""
    a, b = first.get("magnitude"), second.get("magnitude")
    return (
        isinstance(a, (int, float))
        and isinstance(b, (int, float))
        and math.isfinite(a)
        and math.isfinite(b)
        and a <= b - CLEARLY_SMALLER
    )


def station_overlap(event, station, others):
    """(window end, excluded intervals for the background, reason or None, truncated).

    A later event ends this event's window just before its P wave reaches the station;
    an earlier event that is not clearly smaller leaves the station's peak ambiguous.
    """
    start, end, _ = station_window(event, station)
    cut, truncated, reason, busy = end, False, None, []
    for other in others:
        o_start, o_end, _ = station_window(other, station)
        busy.append((o_start, o_end))
        if other["origin"] > event["origin"]:
            limit = o_start + PRE_ONSET_S - CUT_BEFORE_P_S
            if limit < cut:
                cut, truncated = limit, True
        elif o_end > start and not clearly_smaller(other, event):
            reason = "overlapped_by_earlier_event"
    if reason is None and cut < s_arrival(event, station) + MIN_AFTER_S_S:
        reason = "overlapped_by_later_event"
    return cut, busy, reason, truncated


def overlapping(event, candidates):
    """Other located events close enough in time to share P-Alert shaking windows."""
    return [
        other
        for other in candidates
        if other is not event
        and (event.get("id") is None or other.get("id") != event.get("id"))
        and abs(other["origin"] - event["origin"]) < OVERLAP_SEARCH_S
    ]


def coverage(event, stations, times):
    """Fraction of the event span's seconds that have a frame."""
    first, last = event_span(event, stations)
    times = np.asarray(times, dtype=float)
    seen = np.unique(np.floor(times[(times >= first) & (times <= last)]))
    return min(1.0, len(seen) / max(1.0, last - first + 1))


def compute(event, stations, times, ids, values, others=()):
    """Station intensities for one event, or None when no record should be published.

    ``stations`` maps id → dict(lat, lon, name, county, town, floor); ``times`` are frame
    epochs (s), ``ids`` the column station ids and ``values`` the PGA matrix in gal
    (NaN where a station sent nothing). ``others`` are other located events of a
    sequence; their shaking is cut out of this event's windows and background.
    """
    others = overlapping(event, others)
    if not stations or len(times) == 0:
        return None
    times = np.asarray(times, dtype=float)
    values = np.asarray(values, dtype=float)
    nearest = min(
        distance_km(event["lat"], event["lon"], s["lat"], s["lon"]) for s in stations.values()
    )
    if nearest > MAX_NEAREST_KM:
        return None
    covered = coverage(event, stations, times)
    if covered < MIN_COVERAGE:
        return None

    rows = {}
    for column, sid in enumerate(ids):
        station = stations.get(sid)
        if station is None:
            continue
        start, end, epicentral = station_window(event, station)
        end, busy, overlap, truncated = station_overlap(event, station, others)
        series = values[:, column]
        quiet_before = (times >= event["origin"] - NOISE_WINDOW_S) & (times < start)
        for b_start, b_end in busy:  # another event's shaking is not background
            quiet_before &= ~((times >= b_start) & (times <= b_end))
        noise = series[quiet_before]
        noise = noise[np.isfinite(noise) & (noise > 0)]
        inside = (times >= start) & (times <= end) & np.isfinite(series) & (series > 0)
        if not inside.any():
            continue
        peak_at = int(np.flatnonzero(inside)[np.argmax(series[inside])])
        rows[sid] = dict(
            station=station,
            pga=float(series[peak_at]),
            peak_time=float(times[peak_at]),
            noise=float(np.median(noise)) if len(noise) else 0.0,
            distance_km=epicentral,
            overlap=overlap,
            truncated=truncated,
        )
    if not rows:
        return None

    def above_noise(row, factor):
        return row["pga"] >= factor * row["noise"]

    sync_s = max(PEAK_SYNC_S, PEAK_SYNC_FRACTION * shaking_after_s(event.get("magnitude")))

    def in_step(row, other):
        lag = abs(other["distance_km"] - row["distance_km"]) / VS_KM_S
        return abs(other["peak_time"] - row["peak_time"]) <= sync_s + lag

    felt = []
    quiet = []
    for sid, row in rows.items():
        station = row["station"]
        level = intensity_index(row["pga"])
        # Reasons a reading of level 1 or more is not counted as felt.
        reason = row["overlap"]
        if reason is not None:
            pass
        elif level < 1:
            reason = "below_level_1"
        elif not above_noise(row, NOISE_FACTOR):
            reason = "not_above_background"
        else:
            neighbors = [
                other
                for oid, other in rows.items()
                if oid != sid
                and other["overlap"] is None
                and distance_km(
                    station["lat"], station["lon"], other["station"]["lat"], other["station"]["lon"]
                )
                <= NEIGHBOR_KM
            ]
            if neighbors:
                confirmations = sum(
                    1
                    for n in neighbors
                    if intensity_index(n["pga"]) >= 1
                    and above_noise(n, NOISE_FACTOR)
                    and in_step(row, n)
                )
                needed = DENSE_CONFIRMATIONS if len(neighbors) >= DENSE_NEIGHBORS else 1
                if confirmations < needed:
                    reason = "no_neighbor_confirmation"
            elif row["pga"] < ISOLATED_MIN_PGA:
                reason = "isolated_below_level_2"
            if reason is None and row["distance_km"] >= NEARER_MIN_KM:
                nearer = [
                    other["pga"]
                    for other in rows.values()
                    if other["overlap"] is None
                    and other["distance_km"] <= NEARER_DISTANCE_RATIO * row["distance_km"]
                ]
                if (
                    len(nearer) >= NEARER_MIN_STATIONS
                    and np.percentile(nearer, NEARER_PERCENTILE) < NEARER_PGA_RATIO * row["pga"]
                ):
                    reason = "quieter_nearer_stations"
        entry = dict(
            id=sid,
            name=station.get("name") or sid,
            county=station.get("county"),
            town=station.get("town"),
            lat=station["lat"],
            lon=station["lon"],
            floor=station.get("floor"),
            pga_gal=round(row["pga"], 3),
            background_gal=round(row["noise"], 3),
            peak_time=row["peak_time"],
            distance_km=round(row["distance_km"], 1),
        )
        entry.update(intensity=label(level), intensity_index=level)
        if row["truncated"]:
            entry["truncated"] = True
        if reason is None:
            felt.append(entry)
        else:
            quiet.append(dict(entry, reason=reason))
    if len(felt) < MIN_FELT_STATIONS:
        return None
    felt.sort(key=lambda row: (-row["pga_gal"], row["id"]))
    quiet.sort(key=lambda row: (-row["pga_gal"], row["id"]))
    top = felt[0]

    sequence = [
        dict(
            id=other.get("id"),
            origin=other["origin"],
            magnitude=other.get("magnitude"),
            place=other.get("place"),
            relation="later" if other["origin"] > event["origin"] else "earlier",
        )
        for other in sorted(others, key=lambda o: o["origin"])
    ]
    return dict(
        overlapping_events=sequence,
        truncated_count=sum(1 for row in felt if row.get("truncated")),
        overlapped_count=sum(1 for row in quiet if row["reason"].startswith("overlapped")),
        scale=SCALE,
        max_intensity=top["intensity"],
        max_intensity_index=top["intensity_index"],
        max_pga_gal=top["pga_gal"],
        max_station=dict(id=top["id"], name=top["name"], county=top["county"], town=top["town"]),
        felt_count=len(felt),
        station_count=len(rows),
        coverage=round(covered, 3),
        nearest_station_km=round(nearest, 1),
        counties=county_table(felt),
        stations=felt,
        quiet_stations=quiet,
    )


def county_table(felt):
    """Strongest felt station of each county, north to south."""
    counties = {}
    for row in felt:
        county = row["county"] or "其他"
        if county not in counties or row["pga_gal"] > counties[county]["pga_gal"]:
            counties[county] = dict(
                county=county,
                intensity=row["intensity"],
                intensity_index=row["intensity_index"],
                pga_gal=row["pga_gal"],
                station=row["name"],
                station_id=row["id"],
            )
    order = {name: i for i, name in enumerate(COUNTY_ORDER)}
    return sorted(counties.values(), key=lambda c: order.get(c["county"], len(order)))


def without_stations(record, excluded):
    """``record`` with the stations in ``excluded`` (ids) removed and its figures redone.

    Returns None when fewer felt stations remain than a computed record needs."""
    excluded = set(excluded)
    stations = record.get("stations") or []
    quiet = record.get("quiet_stations") or []
    felt = [row for row in stations if row["id"] not in excluded]
    kept_quiet = [row for row in quiet if row["id"] not in excluded]
    removed = len(stations) + len(quiet) - len(felt) - len(kept_quiet)
    if not removed:
        return dict(record)
    if len(felt) < MIN_FELT_STATIONS:
        return None
    top = sorted(felt, key=lambda row: (-row["pga_gal"], row["id"]))[0]
    return dict(
        record,
        truncated_count=sum(1 for row in felt if row.get("truncated")),
        overlapped_count=sum(
            1 for row in kept_quiet if str(row.get("reason", "")).startswith("overlapped")
        ),
        max_intensity=top["intensity"],
        max_intensity_index=top["intensity_index"],
        max_pga_gal=top["pga_gal"],
        max_station=dict(id=top["id"], name=top["name"], county=top["county"], town=top["town"]),
        felt_count=len(felt),
        station_count=max(0, (record.get("station_count") or 0) - removed),
        counties=county_table(felt),
        stations=felt,
        quiet_stations=kept_quiet,
    )


def summary(record):
    """Small public digest of a stored record, for event payloads."""
    if not record:
        return None
    return {
        key: record.get(key)
        for key in (
            "scale",
            "max_intensity",
            "max_intensity_index",
            "max_pga_gal",
            "max_station",
            "felt_count",
            "station_count",
            "overlapping_events",
            "computed_at",
            "revision",
            "manual_exclusions",
        )
    }
