"""Post-location rescan: look again at stations a located event did not use.

After association, every record within ``MAX_DISTANCE_KM`` that lacks an adopted P or
S is searched in a window around the predicted arrival (QuakeNeko/gdms-eq rescan):

1. a weak PhaseNet peak (``rescan_only`` picks, score 0.05–0.12) for P or S;
2. for P only, Maeda's AIC onset on the vertical high-passed at 4 Hz, kept when
   the first-difference RMS 1 s after over 1 s before reaches ``MIN_AIC_SNR``.

The additions join the adopted picks and the event is relocated, at most ``PASSES``
times. A relocation is kept only if it stays close to the solution it started from
and keeps the picks that solution used, so a rescan can add evidence but cannot
move an event somewhere else. Weak picks never seed or join association.
"""

import numpy as np
from scipy.signal import butter, sosfilt

from ..legacy.location import distance
from .location import (
    NEAR_DISTANCE_KM,
    flag_teleseismic,
    invert,
    predict,
    raw_pick,
    station_term,
    support_location,
)
from .picking import location_sigma
from .polarity import aic_onset

VERSION = "rescan-v1"
MAX_DISTANCE_KM = 200.0
PASSES = 2
TOLERANCE_S = {"P": 1.5, "S": 2.5}
TOLERANCE_PER_TT = 0.03
MIN_AIC_SNR = 3.0
# Retention limits on a relocated solution, as for distant support phases.
MAX_SHIFT_KM, MAX_DEPTH_SHIFT_KM, MAX_ORIGIN_SHIFT_S = 15.0, 20.0, 3.0


def aic_score(snr):
    """A pseudo score for an AIC onset: its location sigma then matches a weak pick."""
    return float(np.clip(0.1 + 0.02 * snr, 0.15, 0.4))


def _rms_diff(x):
    return float(np.sqrt(np.mean(np.diff(x) ** 2))) if len(x) > 2 else 0.0


def aic_pick(record, predicted, tolerance):
    """P onset from the vertical near ``predicted`` (epoch s), or None."""
    rate = record.rate
    z = np.asarray(record.velocity[:, 0], float)
    lo = int(round((predicted - tolerance - 1.5 - record.start) * rate))
    hi = int(round((predicted + tolerance + 0.5 - record.start) * rate))
    if lo < 0 or hi > len(z) or hi - lo < 4 * rate:
        return None
    x = z[lo:hi]
    if not np.isfinite(x).all():
        return None
    x = sosfilt(butter(2, 4.0, btype="highpass", fs=rate, output="sos"), x - x.mean())
    skip = int(0.5 * rate)  # filter start-up
    x = x[skip:]
    k = aic_onset(x, max(10, int(round((1.5 - 0.5) * rate))))
    if k is None:
        return None
    onset = record.start + (lo + skip + k) / rate
    if abs(onset - predicted) > tolerance:
        return None
    w = int(round(rate))
    if k - w < 0 or k + w > len(x):
        return None
    before = _rms_diff(x[k - w : k])
    snr = _rms_diff(x[k : k + w]) / before if before > 0 else np.inf
    if not np.isfinite(snr) or snr < MIN_AIC_SNR:
        return None
    score = aic_score(snr)
    return dict(
        id=record.id,
        lat=record.lat,
        lon=record.lon,
        elevation_m=record.elevation_m,
        time=float(onset),
        phase="P",
        score=score,
        sigma_s=max(1 / rate, 0.1),
        location_sigma_s=location_sigma("P", score),
        method="rescan-AIC-4Hz",
        snr=float(snr),
    )


def _weak_pick(candidates, record_id, phase, predicted, tolerance):
    rows = [
        p
        for p in candidates
        if p["id"] == record_id and p["phase"] == phase and abs(p["time"] - predicted) <= tolerance
    ]
    if not rows:
        return None
    best = max(rows, key=lambda p: p.get("score", 0))
    row = {k: v for k, v in best.items() if k != "rescan_only"}
    row["method"] = row.get("method", "") + "+rescan"
    return row


def find_additions(event, records, candidates, model):
    """Arrivals near ``event``'s predictions at stations and phases it does not use."""
    used = [p for p in event["residuals"] if p["used"]]
    have = {(p.get("source_id", p["id"]), p["phase"]) for p in used} | {
        (p["id"], p["phase"]) for p in used
    }
    sites = [(p["lat"], p["lon"], p["phase"]) for p in used]
    additions = []
    for record in records:
        delta = float(distance(event["lat"], event["lon"], record.lat, record.lon))
        if delta > MAX_DISTANCE_KM:
            continue
        for phase in ("P", "S"):
            if (record.id, phase) in have:
                continue
            # A colocated instrument already supplying this phase counts as the same site.
            if any(
                ph == phase and distance(lat, lon, record.lat, record.lon) <= 2
                for lat, lon, ph in sites
            ):
                continue
            tt = float(
                predict(
                    model,
                    event["lat"],
                    event["lon"],
                    event["depth_km"],
                    record.lat,
                    record.lon,
                    phase,
                    record.elevation_m,
                )
            ) + station_term(record.id, phase, model)
            if not np.isfinite(tt):
                continue
            predicted = event["origin"] + tt
            if not record.start + 8 <= predicted <= record.end - 2:
                continue
            tolerance = TOLERANCE_S[phase] + TOLERANCE_PER_TT * tt
            found = _weak_pick(candidates, record.id, phase, predicted, tolerance)
            if found is None and phase == "P":
                found = aic_pick(record, predicted, tolerance)
            if found is not None:
                additions.append(found)
    # S must follow the station's own P.
    p_time = {p["id"]: p["time"] for p in used + additions if p["phase"] == "P"}
    return [p for p in additions if p["phase"] == "P" or p["time"] > p_time.get(p["id"], -np.inf)]


def _retained(before, after):
    if not after or (before["status"] == "located" and after["status"] != "located"):
        return False
    kept = {(p["id"], p["phase"]) for p in after["residuals"] if p["used"]}
    original = {(p["id"], p["phase"]) for p in before["residuals"] if p["used"]}
    return (
        len(kept & original) >= len(original)
        and after["rms_s"] <= 1.5
        and distance(before["lat"], before["lon"], after["lat"], after["lon"]) <= MAX_SHIFT_KM
        and abs(before["depth_km"] - after["depth_km"]) <= MAX_DEPTH_SHIFT_KM
        and abs(before["origin"] - after["origin"]) <= MAX_ORIGIN_SHIFT_S
    )


# Keys added after association (pipeline.analyze); a rescan keeps them.
CARRIED = ("place",)


def rescan(event, records, candidates, model):
    """Return ``event`` relocated with rescanned arrivals, or unchanged with a record."""
    report = dict(version=VERSION, passes=0, added=[], tried=0)
    used = [p for p in event.get("residuals", []) if p["used"]]
    # Weak picks and AIC onsets may add evidence to a qualified event, never qualify one.
    if event.get("status") != "located":
        event["rescan"] = dict(report, skipped="not-located")
        return event
    # Solutions leaning on distant support phases keep their own two-stage policy.
    if not used or any(
        p.get("location_weight", 1.0) < 1
        or distance(event["lat"], event["lon"], p["lat"], p["lon"]) > NEAR_DISTANCE_KM
        for p in used
    ):
        event["rescan"] = dict(report, skipped="support-phases")
        return event
    for _ in range(PASSES):
        additions = find_additions(event, records, candidates, model)
        report["tried"] += len(additions)
        if not additions:
            break
        local = [raw_pick(p) for p in event["residuals"] if p["used"]]
        refined = invert(local + additions, model, seed=event, diagnose=True)
        if not _retained(event, refined):
            report["rejected"] = "relocation-not-retained"
            break
        adopted = {(p["id"], p["phase"], p["time"]) for p in refined["residuals"] if p["used"]}
        added = [
            dict(id=p["id"], phase=p["phase"], method=p["method"], score=p["score"])
            for p in additions
            if (p["id"], p["phase"], p["time"]) in adopted
        ]
        if not added:
            break
        # Rebuild the association's bookkeeping for the new (local-only) solution.
        refined = flag_teleseismic(support_location(refined, [], model))
        if refined["status"] != "located":
            report["rejected"] = "relocation-not-retained"
            break
        for key in CARRIED:
            if key in event:
                refined[key] = event[key]
        report["passes"] += 1
        report["added"] += added
        event = refined
    event["rescan"] = report
    return event
