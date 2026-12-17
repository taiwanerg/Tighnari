"""Distinguish a teleseismic plane wave from a local point source.

A distant earthquake's P wave crosses the network as a nearly plane front at
10-25 km/s and has no local S wave behind it. The regional inversion can still
fit those arrivals with a false source at the edge of its search volume.
Three independent conditions must all hold before an event is suspected:

1. a plane wave explains the P arrivals at least as well as the point source;
2. the plane wave is faster than any crustal or Pn phase;
3. no P/S pair shows the S-P time that grows with travel time (Wadati).

The third condition protects real earthquakes, including deep slab events
beneath the network, whose P fronts can also be fast: a genuine source always
produces S-P times proportional to its P travel times.
"""

import numpy as np

WAVEFRONT_VERSION = "plane-wave-wadati-v1"
# Four sites leave too little redundancy: a real offshore event was once
# indistinguishable from a plane wave with four (2026-11-21, ML 2.8).
MIN_P_SITES = 5
MIN_APERTURE_KM = 100.0
MIN_VELOCITY_KM_S = 10.0
MAX_PLANE_RMS_S = 1.0
# The plane may be this much worse than the point source and still win.
PLANE_TOLERANCE_S = 0.15
# (S-P)/(P-origin) is vp/vs - 1, about 0.73; allow wide pick and model error.
WADATI_RANGE = (0.4, 1.3)
# A station above the source has almost no P travel time: judge S-P alone.
NEAR_P_TRAVEL_S = 1.0
NEAR_MAX_SP_S = 3.0
# Every confirmed teleseismic false event had none; real ones had several.
MAX_WADATI_PAIRS = 0


def plane_wave(picks):
    """Least-squares plane wave t = t0 + s.x over P picks; None when underdetermined."""
    sites = {}
    for p in picks:
        if p["phase"] == "P":
            sites.setdefault(p["id"], p)
    rows = list(sites.values())
    if len(rows) < 3:
        return None
    lat = np.array([p["lat"] for p in rows])
    lon = np.array([p["lon"] for p in rows])
    t = np.array([p.get("observed", p["time"]) for p in rows], dtype=float)
    lat0, lon0 = float(np.mean(lat)), float(np.mean(lon))
    x = (lon - lon0) * 111.195 * np.cos(np.radians(lat0))
    y = (lat - lat0) * 111.195
    design = np.c_[x, y, np.ones(len(rows))]
    if np.linalg.matrix_rank(design) < 3:
        return None
    solution, *_ = np.linalg.lstsq(design, t - t.min(), rcond=None)
    residual = t - t.min() - design @ solution
    slowness = float(np.hypot(solution[0], solution[1]))
    points = np.c_[x, y]
    aperture = float(np.max(np.linalg.norm(points[:, None] - points[None, :], axis=-1)))
    return dict(
        sites=len(rows),
        aperture_km=aperture,
        velocity_km_s=float(1 / slowness) if slowness > 0 else float("inf"),
        # The wave arrives from the direction opposite its propagation.
        backazimuth_deg=float(np.degrees(np.arctan2(-solution[0], -solution[1])) % 360),
        rms_s=float(np.sqrt(np.mean(residual**2))),
    )


def wadati_pairs(picks, origin):
    """Count sites whose S-P time is consistent with their P travel time."""
    by_site = {}
    for p in picks:
        by_site.setdefault(p["id"], {}).setdefault(p["phase"], p)
    count = 0
    for phases in by_site.values():
        if "P" not in phases or "S" not in phases:
            continue
        tp = phases["P"].get("observed", phases["P"]["time"])
        ts = phases["S"].get("observed", phases["S"]["time"])
        sp, travel = ts - tp, tp - origin
        if sp <= 0:
            continue
        if travel < NEAR_P_TRAVEL_S:
            count += sp <= NEAR_MAX_SP_S
        elif WADATI_RANGE[0] <= sp / travel <= WADATI_RANGE[1]:
            count += 1
    return count


def assess(event):
    """Return the wavefront diagnosis of an event's adopted arrivals."""
    used = [p for p in event.get("residuals", []) if p.get("used")]
    result = dict(version=WAVEFRONT_VERSION, suspected_teleseismic=False)
    plane = plane_wave(used)
    pairs = wadati_pairs(used, event["origin"])
    result["wadati_pairs"] = pairs
    if plane is None:
        result["reason"] = "insufficient-p-sites"
        return result
    point = [p["residual_s"] for p in used if p["phase"] == "P"]
    point_rms = float(np.sqrt(np.mean(np.square(point)))) if point else float("inf")
    result.update(plane=plane, point_p_rms_s=point_rms)
    if plane["sites"] < MIN_P_SITES or plane["aperture_km"] < MIN_APERTURE_KM:
        result["reason"] = "aperture-too-small"
    elif plane["velocity_km_s"] < MIN_VELOCITY_KM_S:
        result["reason"] = "local-apparent-velocity"
    elif plane["rms_s"] > min(MAX_PLANE_RMS_S, point_rms + PLANE_TOLERANCE_S):
        result["reason"] = "curved-wavefront"
    elif pairs > MAX_WADATI_PAIRS:
        result["reason"] = "local-s-p-times"
    else:
        result.update(suspected_teleseismic=True, reason="plane-wave-without-local-s")
    return result


def describe(result):
    plane = result["plane"]
    return (
        f"P 波前近似平面波（視速度 {plane['velocity_km_s']:.1f} km/s，"
        f"來向 {plane['backazimuth_deg']:.0f}°）且缺乏合理 S−P，疑似遠地地震"
    )


def supports_cancellation(announced, event):
    """Whether a teleseismic revision may withdraw an announced located event.

    The announced revision itself passed this module's checks when it was
    published, so it cannot be re-judged alone. Instead, the new diagnosis
    must rest on strictly more P sites, reuse most announced arrivals, and
    the announced arrivals must lack the local S-P times every real
    earthquake, however large, produces.
    """
    from .event_identity import arrival_overlap

    evidence = event.get("wavefront") or {}
    if not evidence.get("suspected_teleseismic"):
        return False
    used = [p for p in announced.get("residuals", []) if p.get("used")]
    announced_sites = len({p["id"] for p in used if p["phase"] == "P"})
    return bool(
        evidence["plane"]["sites"] > announced_sites
        and wadati_pairs(used, announced["origin"]) <= MAX_WADATI_PAIRS
        and arrival_overlap(announced, event)["fraction"] >= 0.5
    )
