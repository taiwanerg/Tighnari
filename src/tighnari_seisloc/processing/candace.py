"""Independent, advisory distant P association. No regional picks enter the grid search."""

from functools import lru_cache

import numpy as np
from scipy.signal import butter, sosfilt
from obspy.geodetics import gps2dist_azimuth, locations2degrees
from obspy.signal.trigger import classic_sta_lta, trigger_onset

from .wavefront import plane_wave, wadati_pairs

TAIWAN = (23.7, 121.0)
DEPTH = 30
MIN_SITES = 8


@lru_cache(maxsize=1)
def p_curve():
    from obspy.taup import TauPyModel

    model = TauPyModel("ak135")
    angles = np.arange(5, 99)
    times = [model.get_travel_times(DEPTH, float(deg), phase_list=["P"])[0].time for deg in angles]
    return angles, np.asarray(times)


def triggers(stream, inventory):
    """Collect separated, impulsive vertical onsets from continuous far-station segments."""
    picks = []
    for trace in stream.select(component="Z").split():
        rate = trace.stats.sampling_rate
        if rate < 1 or len(trace) < 90 * rate:
            continue
        try:
            coords = inventory.get_coordinates(trace.id, trace.stats.starttime)
        except Exception:
            continue
        hi = min(2.0, 0.4 * rate)
        data = sosfilt(
            butter(3, (0.08, hi), fs=rate, btype="bandpass", output="sos"),
            trace.data.astype(float) - float(trace.data[0]),
        )
        cf = classic_sta_lta(data, round(3 * rate), round(60 * rate))
        for start, end in trigger_onset(cf, 6, 2):
            if end - start >= rate:
                picks.append(
                    dict(
                        id=".".join(trace.id.split(".")[:2]),
                        time=float(trace.stats.starttime) + start / rate,
                        lat=coords["latitude"],
                        lon=coords["longitude"],
                        strength=float(cf[start : end + 1].max()),
                    )
                )
    return picks


def locate(picks):
    """Back-project arrivals to origin times. Count each site once per source hypothesis."""
    sites = {}
    for p in sorted(picks, key=lambda p: -p.get("strength", 1)):
        bucket = sites.setdefault(p["id"], [])
        if len(bucket) < 4 and all(abs(p["time"] - q["time"]) > 40 for q in bucket):
            bucket.append(p)
    # A fixed five-site threshold produced chance clusters in dense trigger windows.
    required = max(MIN_SITES, (len(sites) + 2) // 3)
    if len(sites) < required:
        return None
    rows = [p for group in sites.values() for p in group]
    lat, lon, times = np.array([(p["lat"], p["lon"], p["time"]) for p in rows]).T
    angles, travel = p_curve()

    def search(points, tolerance):
        # Triggers of one station are separated by more than twice either tolerance.
        distance = locations2degrees(points[:, 0, None], points[:, 1, None], lat, lon)
        origins = times - np.interp(distance, angles, travel, left=np.nan, right=np.nan)
        best = None
        ordered = np.sort(origins, axis=1)
        for count in range(required, len(sites) + 1):
            spans = ordered[:, count - 1 :] - ordered[:, : len(rows) - count + 1]
            valid = np.isfinite(spans) & (spans <= 2 * tolerance)
            if not valid.any():
                break
            i, j = np.unravel_index(np.argmin(np.where(valid, spans, np.inf)), spans.shape)
            origin = float(np.median(ordered[i, j : j + count]))
            mask = (origins[i] >= ordered[i, j]) & (origins[i] <= ordered[i, j + count - 1])
            best = (points[i], origin, mask, origins[i] - origin)
        return best

    coarse = search(np.mgrid[-85:86:3, -180:180:3].reshape(2, -1).T, 18)
    if coarse is None:
        return None
    grid = coarse[0] + np.mgrid[-4:4.1:0.5, -4:4.1:0.5].reshape(2, -1).T
    fine = search(grid[np.abs(grid[:, 0]) <= 90], 5)
    if fine is None:
        return None
    (la, lo), origin, mask, residual = fine
    lo = float((lo + 180) % 360 - 180)
    az = sorted(gps2dist_azimuth(la, lo, a, b)[1] for a, b in zip(lat[mask], lon[mask]))
    gap = float(np.diff([*az, az[0] + 360]).max())
    if gap > 220 or np.sqrt(np.mean(residual[mask] ** 2)) > 3:
        return None
    deg = float(locations2degrees(la, lo, *TAIWAN))
    if not 6 <= deg <= angles[-1]:
        return None
    return dict(
        lat=float(la),
        lon=lo,
        origin=origin,
        fixed_depth_km=DEPTH,
        stations=[r["id"] for r, ok in zip(rows, mask) if ok],
        rms_s=float(np.sqrt(np.mean(residual[mask] ** 2))),
        gap_deg=gap,
        distance_deg=deg,
        p_time=origin + float(np.interp(deg, angles, travel)),
        backazimuth_deg=float(gps2dist_azimuth(*TAIWAN, la, lo)[1]),
    )


def locate_sources(picks):
    """Remove arrivals explained by the first source before searching for a second."""
    first = locate(picks)
    if not first:
        return []
    if len(picks) < 2 * MIN_SITES:
        return [first]
    angles, travel = p_curve()
    remaining = []
    for pick in picks:
        deg = locations2degrees(first["lat"], first["lon"], pick["lat"], pick["lon"])
        if abs(pick["time"] - first["origin"] - np.interp(deg, angles, travel)) > 15:
            remaining.append(pick)
    second = locate(remaining)
    if second and not nearby(first, second, second["origin"]):
        return [first, second]
    return [first]


def nearby(source, other, t0):
    return (
        abs(t0 - source["origin"]) <= 35
        and locations2degrees(source["lat"], source["lon"], other["lat"], other["lon"]) <= 5
    )


def catalogue_match(source, windows):
    matches = [w["id"] for w in windows if nearby(source, w, w["t0"])]
    # A close sequence cannot safely be attributed to a unique catalogue event.
    return matches[0] if len(matches) == 1 else None


def compare(event, source, windows):
    used = [
        p
        for p in event.get("residuals") or []
        if p.get("used")
        and all(p.get(key) is not None for key in ("id", "lat", "lon", "time", "phase"))
    ]
    # A station may stream several co-located instruments. Count it once and
    # pair S with P even when different channels delivered the arrivals.
    used = [dict(p, id=".".join(p["id"].split(".")[:2])) for p in used]
    front = plane_wave(used)
    if not front or not np.isfinite(front["velocity_km_s"]):
        return None
    time = float(np.median([p.get("observed", p["time"]) for p in used if p["phase"] == "P"]))
    delta = time - source["p_time"]
    if abs(delta) > 40:
        return None
    diff = abs((front["backazimuth_deg"] - source["backazimuth_deg"] + 180) % 360 - 180)
    pairs = wadati_pairs(used, event["origin"])
    return dict(
        source=source,
        catalogue_id=catalogue_match(source, windows),
        p_delta_s=delta,
        azimuth_difference_deg=diff,
        local_pairs=pairs,
        front=front,
        consistent=bool(
            pairs == 0
            and diff <= 30
            and front["sites"] >= 4
            and front["rms_s"] <= 1
            and front["velocity_km_s"] >= 10
            and front["aperture_km"] >= 100
        ),
    )
