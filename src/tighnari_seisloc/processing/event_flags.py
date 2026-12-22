"""Special-event flags added after location and ML.

Each flag only adds a key under ``event["flags"]``; location, depth, magnitude, grade and
status are never changed, and any failure leaves the flag out. Enabled by
TIGHNARI_EVENT_FLAGS (default off). See docs/ALGORITHMS.zh-TW.md ("特殊事件標記").

Only the overlap flag exists. Explosion and quarry-blast flags were evaluated on
2026-12-18 and not added: no explosion accident formed an event on public data, and
Tighnari does not detect the ML 1-1.5 quarry blasts, so near-site events are mostly
natural (runtime/event-flags-20261218).
"""

import logging
import math

from .magnitude import shin_log_a0

LOG = logging.getLogger(__name__)
VERSION = "event-flags-v1"
ENABLED = False

VP_KM_S, VS_KM_S = 6.0, 3.5

# --- overlapping events -------------------------------------------------------------
# ML reads the peak in S-2 .. S+30 s (processing/magnitude.py). Another event's shaking in
# that window, predicted from its own ML with the same Shin (1993) attenuation, can replace
# the peak. A station counts as affected when the other event is predicted to reach 0.75 of
# the measured amplitude. Set on 812 semi-synthetic pairs (real waveforms of two events
# added with a time shift): 87% of ML shifts >= 0.3 flagged, 6% of shifts < 0.1 flagged.
ML_WINDOW_S = (-2.0, 30.0)
OVERLAP_AMPLITUDE_RATIO = 0.75
P_TO_S_AMPLITUDE = 0.3  # P-wave shaking relative to the S peak
CODA_DECAY = 1.5  # amplitude ~ (t / 10 s) ** -1.5 after the S peak
OVERLAP_MIN_STATIONS = 2
OVERLAP_MIN_FRACTION = 0.3
# Grade D candidates are often splits of the same signal, not separate events.
OTHER_EVENT_GRADES = ("A", "B", "C")
# Another solution of the same earthquake (e.g. a GDMS re-analysis) is not another event.
SAME_EVENT_S, SAME_EVENT_KM = 3.0, 30.0


def configure(*, enabled=False):
    global ENABLED
    ENABLED = bool(enabled)


def _distance_km(lat, lon, la, lo):
    p = math.radians
    x = (p(lo) - p(lon)) * math.cos(p((lat + la) / 2))
    return 6371.0 * math.hypot(x, p(la) - p(lat))


def _hypo(event, lat, lon):
    epi = _distance_km(event["lat"], event["lon"], lat, lon)
    return epi, math.hypot(epi, max(event.get("depth_km") or 0.0, 0.0))


def _peak_mm(event, epi_km):
    """Predicted WA peak (mm) of an event at this distance, from its ML."""
    return 10 ** (event["magnitude"] + shin_log_a0(epi_km, event.get("depth_km") or 0.0))


def _shaking_mm(other, lat, lon, t0, t1):
    """Largest predicted shaking of ``other`` at a site inside [t0, t1]."""
    epi, hypo = _hypo(other, lat, lon)
    tp, ts = other["origin"] + hypo / VP_KM_S, other["origin"] + hypo / VS_KM_S
    if t1 < tp:
        return 0.0
    peak = _peak_mm(other, epi)
    if t0 <= ts + 10 and t1 >= ts:
        return peak
    if t1 < ts:
        return P_TO_S_AMPLITUDE * peak
    return peak * ((t0 - ts) / 10.0) ** -CODA_DECAY


def overlap(event, records, others):
    """Which ML stations may have measured another event instead of this one."""
    ml = (event.get("magnitudes") or [{}])[0]
    used = [row for row in ml.get("stations", []) if row.get("accepted")]
    sites = {r.id: r for r in records}
    candidates = [
        o for o in others
        if o is not event and o.get("quality_grade") in OTHER_EVENT_GRADES
        and o.get("magnitude") is not None and abs(o["origin"] - event["origin"]) < 600
        and not (abs(o["origin"] - event["origin"]) < SAME_EVENT_S
                 and _distance_km(event["lat"], event["lon"], o["lat"], o["lon"]) < SAME_EVENT_KM)
    ]
    affected, sources, ratios = [], {}, {}
    for row in used:
        rec = sites.get(row["id"])
        if rec is None or not row.get("amplitude_mm"):
            continue
        _, hypo = _hypo(event, rec.lat, rec.lon)
        ts = event["origin"] + hypo / VS_KM_S
        t0, t1 = ts + ML_WINDOW_S[0], ts + ML_WINDOW_S[1]
        best, src = 0.0, None
        for o in candidates:
            ratio = _shaking_mm(o, rec.lat, rec.lon, t0, t1) / row["amplitude_mm"]
            if ratio > best:
                best, src = ratio, o
        ratios[row["id"]] = round(best, 3)
        if best >= OVERLAP_AMPLITUDE_RATIO:
            affected.append(row["id"])
            sources[src["origin"]] = src
    flagged = len(affected) >= OVERLAP_MIN_STATIONS and len(affected) >= OVERLAP_MIN_FRACTION * len(used)
    return dict(
        flagged=flagged,
        stations_affected=len(affected),
        stations_used=len(used),
        affected=affected,
        ratios=ratios,
        others=[dict(origin=o["origin"], lat=o["lat"], lon=o["lon"], magnitude=o["magnitude"],
                     quality_grade=o.get("quality_grade")) for o in sources.values()],
    )


def annotate(event, records, others=()):
    """Add event["flags"]; never raises and never alters other fields."""
    flags = {"version": VERSION}
    for name, fn in (("overlap", lambda: overlap(event, records, others)),):
        try:
            flags[name] = fn()
        except Exception:
            LOG.warning("event flag %s skipped for event at %.3f", name, event.get("origin", 0), exc_info=True)
    event["flags"] = flags
    return event
