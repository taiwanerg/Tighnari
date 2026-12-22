"""Annotate a located event as an earthquake or a possible landslide.

Runs after location and ML, reads only the records analysis already holds, and adds
one ``source_type`` dict. It never changes location, depth, magnitude, grade or status.
Any failure leaves the field out. Enabled by TIGHNARI_SOURCE_TYPE (default off).

Landslides give emergent, long, low-frequency signals whose energy peaks well after the
expected S arrival. Distant and large earthquakes can look similar (long coda, attenuated
high frequencies), so the label also needs the source to be on Taiwan land, near a
station, not flagged as teleseismic, and the envelope to fade with distance from the
located point. See docs/ALGORITHMS.zh-TW.md ("山崩分辨").
"""

import logging
import math

import numpy as np
from scipy.signal import butter, sosfiltfilt
from shapely.geometry import Point

from .geography import boundaries

LOG = logging.getLogger(__name__)
VERSION = "source-type-v2"
ENABLED = False

VP_KM_S, VS_KM_S = 6.0, 3.5
MAX_EPI_KM = 120
MIN_SNR = 5
NOISE_WINDOW_S = (-35, -5)  # relative to P
# Record starts are tapered and filters ring there; a noise window inside this margin
# reads far too low and turns ordinary storm noise into "signal".
EDGE_S = 60
# Another located event (grade A-C) arriving inside the peak window ends the search there,
# so its arrivals are not taken for a late, emergent peak. Grade D is left out because one
# landslide is often split into several poorly located D candidates.
OTHER_EVENT_GRADES = ("A", "B", "C")
OTHER_EVENT_GUARD_S = 2.0
MIN_PEAK_WINDOW_AFTER_S_S = 5.0
ENVELOPE_BAND_HZ = (1, 8)
PEAK_AFTER_S_S = 60
DURATION_AFTER_S_S = 240
HF_BAND_HZ, LF_BAND_HZ = (4, 9), (0.5, 2)
# Decision thresholds: set from the 2026-12-17 validation (see module docstring).
MIN_STATIONS = 3
MAX_NEAREST_KM = 40
# Rise is measured beyond the expected rupture time of an earthquake of the event's ML,
# so M6-7 ruptures (15-25 s) are not taken for emergent landslide onsets.
MIN_RISE_EXCESS_S = 12.0
MAX_FREQUENCY_INDEX = -0.5
# Rank correlation of envelope peak with distance; a source elsewhere does not fade outward.
DECAY_MAX_CORR = -0.3
UNKNOWN_ML = 4.0
# Landslides are surface sources; distant quakes misplaced under Taiwan come out deep.
# 30 km leaves room for the depth error of a sparse network.
MAX_DEPTH_KM = 30
# Taiwan's largest recorded landslides read ML 4.6-4.9; above this the coda of a large
# earthquake is the far likelier source, whatever the waveform shape.
MAX_ML = 5.5


def configure(*, enabled=False):
    """Process-wide switch (TIGHNARI_SOURCE_TYPE)."""
    global ENABLED
    ENABLED = bool(enabled)


def _distance_km(lat, lon, la, lo):
    a, b = math.radians(lat), math.radians(la)
    c = math.sin(a) * math.sin(b) + math.cos(a) * math.cos(b) * math.cos(math.radians(lo - lon))
    return 6371.0 * math.acos(max(-1.0, min(1.0, c)))


def _bandpass(x, rate, band):
    lo, hi = band[0], min(band[1], 0.45 * rate)
    sos = butter(4, [lo, hi], btype="band", fs=rate, output="sos")
    return sosfiltfilt(sos, x)


def _smooth(x, n):
    n = max(1, int(round(n)))
    return np.convolve(x, np.ones(n) / n, "same")


def on_taiwan_land(lat, lon):
    _, geom, tree = boundaries()
    p = Point(lon, lat)
    return any(geom[i].covers(p) for i in tree.query(p))


def _other_arrival(record, event, others):
    """Earliest predicted P time at this station of another A-C event after this origin."""
    first = math.inf
    for o in others:
        if o is event or o.get("quality_grade") not in OTHER_EVENT_GRADES:
            continue
        if not o.get("origin", -math.inf) > event["origin"]:
            continue
        hypo = math.hypot(_distance_km(o["lat"], o["lon"], record.lat, record.lon), max(o.get("depth_km") or 0.0, 0.0))
        first = min(first, o["origin"] + hypo / VP_KM_S - OTHER_EVENT_GUARD_S)
    return first


def station_features(record, event, others=()):
    """Envelope timing, duration and spectral balance of one station's vertical trace."""
    z = np.asarray(record.velocity[:, 0], float)
    if record.rate < 20 or not np.isfinite(z).all():
        return None
    epi = _distance_km(event["lat"], event["lon"], record.lat, record.lon)
    if epi > MAX_EPI_KM:
        return None
    hypo = math.hypot(epi, max(event.get("depth_km") or 0.0, 0.0))
    tp = event["origin"] + hypo / VP_KM_S
    ts = event["origin"] + hypo / VS_KM_S
    site = record.id.rsplit(".", 1)[0]
    for p in event.get("residuals", []):
        if p.get("phase") == "P" and p.get("used") and p["id"].rsplit(".", 1)[0] == site:
            tp = p.get("observed", p["time"])
            break
    t = record.start + np.arange(len(z)) / record.rate
    if t[0] > tp + NOISE_WINDOW_S[0] - EDGE_S or t[-1] < ts + PEAK_AFTER_S_S:
        return None
    stop = min(ts + PEAK_AFTER_S_S, _other_arrival(record, event, others))
    z = z - z.mean()
    env = _smooth(np.abs(_bandpass(z, record.rate, ENVELOPE_BAND_HZ)), 2 * record.rate)
    noise = float(np.median(env[(t > tp + NOISE_WINDOW_S[0]) & (t < tp + NOISE_WINDOW_S[1])]))
    if not noise > 0:
        return None
    # Peak search stops shortly after S so a later aftershock cannot take the peak.
    w = (t >= tp - 10) & (t <= stop)
    tw, ew = t[w], env[w]
    snr = float(ew.max() / noise) if len(ew) else 0.0
    row = dict(id=record.id, epi_km=round(epi, 2), snr=round(snr, 1))
    if stop < ts + MIN_PEAK_WINDOW_AFTER_S_S:
        return row | dict(usable=False, overlapped=True)
    if snr < MIN_SNR:
        return row | dict(usable=False)
    onset = float(tw[np.argmax(ew > 3 * noise)])
    ipk = int(ew.argmax())
    peak = float(tw[ipk])
    tail = (t >= peak) & (t <= min(ts + DURATION_AFTER_S_S, stop if stop < ts + PEAK_AFTER_S_S else math.inf))
    slow = _smooth(env[tail], 10 * record.rate)
    below = np.flatnonzero(slow < 3 * noise)
    end = float(t[tail][below[0]]) if len(below) else float(t[tail][-1])
    sel = (t >= onset) & (t <= max(end, onset + 5))
    hf = np.sqrt(np.mean(_bandpass(z, record.rate, HF_BAND_HZ)[sel] ** 2))
    lf = np.sqrt(np.mean(_bandpass(z, record.rate, LF_BAND_HZ)[sel] ** 2))
    return row | dict(
        usable=True,
        rise_excess_s=round((peak - onset) - (ts - tp), 2),
        duration_s=round(end - onset, 2),
        frequency_index=round(float(np.log10(hf / lf)), 3),
        peak_amplitude=float(ew.max()),
    )


def features(event, records, others=()):
    rows, seen = [], set()
    # One trace per site, preferring broadband HH over BH/EH/HN.
    order = {"HH": 0, "BH": 1, "EH": 2, "SH": 2}
    for r in sorted(records, key=lambda r: order.get(r.family, 3)):
        site = r.id.split(".")[1]
        if site in seen:
            continue
        f = station_features(r, event, others)
        if f is not None:
            seen.add(site)
            rows.append(f)
    good = [f for f in rows if f["usable"]]
    summary = dict(stations=len(good))
    for key in ("rise_excess_s", "duration_s", "frequency_index"):
        summary[key] = round(float(np.median([f[key] for f in good])), 3) if good else None
    return summary, rows


def amplitude_decay(rows):
    """Rank correlation of envelope peak with distance; landslide sources are local."""
    good = [r for r in rows if r.get("usable")]
    if len(good) < MIN_STATIONS:
        return None
    d = np.argsort(np.argsort([r["epi_km"] for r in good]))
    a = np.argsort(np.argsort([r["peak_amplitude"] for r in good]))
    if np.std(d) == 0 or np.std(a) == 0:
        return None
    return round(float(np.corrcoef(d, a)[0, 1]), 3)


def expected_rupture_s(ml):
    """Typical rupture duration of an earthquake of this ML (≈1 s at 4.6, ≈16 s at 7)."""
    ml = UNKNOWN_ML if ml is None else ml
    return 10 ** (0.5 * ml - 2.3)


def classify(event, records, others=()):
    summary, rows = features(event, records, others)
    near = [r["epi_km"] for r in rows if r.get("usable")]
    decay = amplitude_decay(rows)
    rupture_s = expected_rupture_s(event.get("magnitude"))
    checks = dict(
        on_land=on_taiwan_land(event["lat"], event["lon"]),
        not_teleseismic=not (event.get("wavefront") or {}).get("suspected_teleseismic"),
        shallow=(event.get("depth_km") or 0.0) <= MAX_DEPTH_KM,
        moderate_size=event.get("magnitude") is None or event["magnitude"] <= MAX_ML,
        enough_stations=summary["stations"] >= MIN_STATIONS,
        near_station=bool(near) and min(near) <= MAX_NEAREST_KM,
        local_decay=decay is not None and decay <= DECAY_MAX_CORR,
    )
    if summary["stations"]:
        checks.update(
            emergent=summary["rise_excess_s"] - rupture_s >= MIN_RISE_EXCESS_S,
            low_frequency=summary["frequency_index"] <= MAX_FREQUENCY_INDEX,
        )
    label = "possible_landslide" if len(checks) == 9 and all(checks.values()) else "earthquake"
    return dict(
        version=VERSION,
        label=label,
        checks=checks,
        amplitude_decay=decay,
        expected_rupture_s=round(rupture_s, 1),
        **summary,
    )


def annotate(event, records, others=()):
    """Add event["source_type"]; never raises and never alters other fields.

    ``others`` are the other events of the same analysis (see OTHER_EVENT_GRADES).
    """
    try:
        event["source_type"] = classify(event, records, others)
    except Exception:
        LOG.warning("source type skipped for event at %.3f", event.get("origin", 0), exc_info=True)
    return event
