"""Independent P/S association, robust inversion, and empirical stability diagnostics."""

import json
from pathlib import Path

import numpy as np
from scipy.optimize import least_squares
from ..legacy.location import distance
from ..location_policy import BOUNDS, SUPPORT_DISTANCE_KM
from .event_identity import ARRIVAL_TOLERANCE_S, arrival_overlap, observations, same_event
from .wavefront import assess, describe

NEAR_DISTANCE_KM = 300.0
SUPPORT_WEIGHT = 0.5
SUPPORT_POLICY_VERSION = "near-first-300-support-600-v1"
SIGMA_MODE = "legacy"
ASSOCIATION_VERSION = "confidence-hypotheses-v2"
# A hypothesis that loses arrivals to a better one is solved again from the arrivals
# no accepted event uses (best-first association with re-search, as QuakeNeko does).
RESEARCH = False
RESEARCH_VERSION = "research-v1"
# A re-searched event needs more stations than a first-pass one: leftover arrivals of a
# busy window readily line up into four- or five-station noise solutions.
RESEARCH_MIN_STATIONS = 6
TRUSTED_SCORE = 0.3
# Outlier gate: "fixed" keeps arrivals within the phase gate of the fit; "mad" also
# drops those farther than GATE_K robust sigmas (1.4826 MAD) from the median residual,
# never under the phase floor, worst first and never below four arrivals.
GATE_MODE = "fixed"
GATE_K = 4.0
GATE_FLOOR_S = {"P": 1.0, "S": 1.5}
GATE_ROUNDS = 4
# Archives longer than live retention (600 s) are associated in 5-min segment
# cores, each extended by one 150 s association window.
LONG_ARCHIVE_S = 900.0
SEGMENT_S = 300.0
SEGMENT_OVERLAP_S = 150.0


def predict(model, lat, lon, depth_km, sta_lat, sta_lon, phase, elevation_m=0):
    """Travel time from a source to stations; a 3-D model adds each station's correction."""
    t = model.times(depth_km, distance(lat, lon, sta_lat, sta_lon), phase, elevation_m)
    if hasattr(model, "delay"):
        t = t + model.delay(lat, lon, depth_km, sta_lat, sta_lon, phase, elevation_m)
    return t


STATION_TERMS_PATH = Path(__file__).resolve().parents[1] / "assets" / "station_terms.json"
# {"version": ..., "model": ..., "P": {"NET.STA": seconds}, "S": {...}}; a term is the
# station's median arrival delay against the model and is added to the prediction.
STATION_TERMS = {}


def configure_station_terms(enabled=True, path=None):
    """Load static station delays for the locator, or clear them; returns the version."""
    global STATION_TERMS
    STATION_TERMS = {}
    if enabled:
        try:
            STATION_TERMS = json.loads(Path(path or STATION_TERMS_PATH).read_text("utf-8"))
        except (OSError, ValueError):
            STATION_TERMS = {}
    return STATION_TERMS.get("version")


def station_key(pick_id):
    return ".".join(str(pick_id).split(".")[:2])


def station_term(pick_id, phase, model=None):
    """Seconds to add to a predicted arrival; zero for unknown stations or another model."""
    if not STATION_TERMS or (model is not None and STATION_TERMS.get("model") != model.name):
        return 0.0
    return float(STATION_TERMS.get(phase, {}).get(station_key(pick_id), 0.0))


def pick_term(pick, model=None):
    return station_term(pick.get("source_id") or pick["id"], pick["phase"], model)


def pick_confidence(pick):
    """A bounded evidence weight, not a calibrated arrival probability.

    Older/manual observations without scores retain their original weight.
    SNR is deliberately excluded: the picker measures it on Z even for S.
    """
    score = float(pick.get("score", 1.0))
    return float(np.clip(score, 0.05, 1.0)) if np.isfinite(score) else 0.05


def configure(*, station_terms=True, gate="fixed", research=False):
    """Apply the locator settings: station delays, outlier gate and association re-search."""
    global GATE_MODE, RESEARCH
    GATE_MODE = "mad" if gate == "mad" else "fixed"
    RESEARCH = bool(research)
    return dict(
        station_terms=configure_station_terms(station_terms), gate=GATE_MODE, research=RESEARCH
    )


def configure_sigma(mode):
    """Select the arrival sigma: "legacy" (default) or "score" (picking.LOCATION_SIGMA)."""
    global SIGMA_MODE
    SIGMA_MODE = "score" if mode == "score" else "legacy"
    return SIGMA_MODE


def calibrated(pick):
    return SIGMA_MODE == "score" and "location_sigma_s" in pick


def location_sigma(pick):
    """Arrival-time sigma for the inversion, seconds.

    In "score" mode, picks carrying a score-calibrated ``location_sigma_s`` use it
    directly. Otherwise the trigger half width with a phase floor is used, to which
    invert() applies the score-squared weight. The calibration is off by default: on
    the 2026-12 benchmark it improved small-event depth but pinned large events near
    the surface (docs/ALGORITHMS.zh-TW.md).
    """
    if calibrated(pick):
        return float(np.clip(pick["location_sigma_s"], 0.1, 3.0))
    return gate_sigma(pick)


def gate_sigma(pick):
    """Sigma for the outlier gate: the phase floor, unchanged by score calibration.

    A weak pick's larger calibrated sigma must not widen the gate, or late phases of
    large events survive it and pull the depth.
    """
    return max(0.3 if pick["phase"] == "P" else 0.6, min(1.0, pick.get("sigma_s", 0.3)))


def mad_gate(residuals, mask, phases):
    """Narrow ``mask`` by a median/MAD residual gate (QuakeNeko qn-locate style)."""
    kept = np.flatnonzero(mask & np.isfinite(residuals))
    if len(kept) < 6:
        return mask
    med = np.median(residuals[kept])
    robust = 1.4826 * np.median(np.abs(residuals[kept] - med))
    floors = np.array([GATE_FLOOR_S.get(ph, 1.5) for ph in phases])
    dev = np.abs(residuals - med)
    out = mask.copy()
    count = int(out.sum())
    for i in sorted(kept, key=lambda i: -dev[i]):
        if count <= 4 or dev[i] <= max(floors[i], GATE_K * robust):
            break
        out[i] = False
        count -= 1
    return out


def independent(picks):
    result, sites = [], []
    for p in sorted(picks, key=lambda x: -x.get("score", 1)):
        # Assign one physical-site identity across both phases and all providers.
        # A vertical-only P and another colocated instrument's S are still one site.
        site = next(
            (q for q in sites if distance(p["lat"], p["lon"], q["lat"], q["lon"]) <= 2),
            None,
        )
        if site is None:
            sites.append(p)
            site = p
        row = dict(p)
        if row["id"] != site["id"]:
            row["source_id"] = row["id"]
            row["id"] = site["id"]
        if not any(
            row["id"] == q["id"] and row["phase"] == q["phase"] and abs(row["time"] - q["time"]) < 1
            for q in result
        ):
            result.append(row)
    return result


def invert(picks, model, seed=None, diagnose=False):
    if len(picks) < 4 or len({p["id"] for p in picks}) < 3:
        return None
    lats, lons = np.array([p["lat"] for p in picks]), np.array([p["lon"] for p in picks])
    anchor = min(p["time"] for p in picks)
    times = np.array([p["time"] - anchor for p in picks])
    elev = np.array([p.get("elevation_m", 0) for p in picks])
    phases = np.array([p["phase"] for p in picks])
    sigmas = np.array([location_sigma(p) for p in picks])
    terms = np.array([pick_term(p, model) for p in picks])
    gates = np.maximum(1.5, 3 * np.array([gate_sigma(p) for p in picks]))

    # Score evidence and auxiliary half weight do not relax outlier limits. A
    # calibrated location sigma already grows as the score falls.
    fit_sigmas = sigmas / np.sqrt(
        np.array(
            [
                p.get("location_weight", 1.0) * (1.0 if calibrated(p) else pick_confidence(p) ** 2)
                for p in picks
            ]
        )
    )

    # A model with a known travel-time error growing with distance (3-D far-field ray
    # bending) widens each pick's sigma by it, as HYPO71-style distance weighting does.
    model_error = getattr(model, "error_s_per_km", None)
    weights = fit_sigmas / sigmas
    per_km = np.array([model_error[p] for p in phases]) if model_error else None

    def sigma(x):
        if per_km is None:
            return fit_sigmas
        d = distance(x[0], x[1], lats, lons)
        return np.sqrt(sigmas**2 + (per_km * d) ** 2) * weights

    def theory(x):
        out = np.zeros(len(picks))
        for phase in ("P", "S"):
            mask = phases == phase
            out[mask] = predict(model, x[0], x[1], x[2], lats[mask], lons[mask], phase, elev[mask])
        return out + terms

    def residual(x):
        return np.nan_to_num(x[3] + theory(x) - times, nan=1e4)

    seeds = []
    if seed is not None:
        seeds = [np.array([seed["lat"], seed["lon"], seed["depth_km"], seed["origin"] - anchor])]
    else:
        # Entire target region is searched independently of any catalog location.
        la = np.arange(max(20, lats.min() - 0.8), min(27, lats.max() + 0.8) + 0.01, 0.25)
        lo = np.arange(max(117, lons.min() - 0.8), min(125, lons.max() + 0.8) + 0.01, 0.25)
        depths = np.array([1, 5, 10, 20, 35, 60, 100, 180, 300])
        mesh = np.array(np.meshgrid(la, lo, depths, indexing="ij")).reshape(3, -1).T
        tt = np.zeros((len(mesh), len(picks)))
        for phase in ("P", "S"):
            mask = phases == phase
            tt[:, mask] = predict(
                model,
                mesh[:, 0, None],
                mesh[:, 1, None],
                mesh[:, 2, None],
                lats[None, mask],
                lons[None, mask],
                phase,
                elev[None, mask],
            )
        tt += terms[None, :]
        origins = np.median(times[None, :] - tt, axis=1)
        r = (origins[:, None] + tt - times[None, :]) / fit_sigmas[None, :]
        scores = np.mean(np.minimum(r * r, 25), axis=1)
        for i in np.argsort(np.nan_to_num(scores, nan=np.inf))[:80]:
            if not -400 < origins[i] < 10:
                continue
            if all(np.linalg.norm((mesh[i] - s[:3]) * [111, 100, 1]) > 20 for s in seeds):
                seeds.append(np.r_[mesh[i], origins[i]])
            if len(seeds) >= 8:
                break
    fits = []
    for s in seeds:
        try:
            f = least_squares(
                lambda x: residual(x) / sigma(x),
                np.clip(s, np.array(BOUNDS[0]) + 1e-5, np.array(BOUNDS[1]) - 1e-5),
                bounds=BOUNDS,
                loss="soft_l1",
                f_scale=1,
                max_nfev=180,
                diff_step=1e-4,
            )
            fits.append(f)
        except ValueError:
            continue
    if not fits:
        return None
    fit = min(fits, key=lambda f: np.sum(np.minimum((residual(f.x) / sigma(f.x)) ** 2, 16)))
    mask = np.abs(residual(fit.x)) < gates
    if mask.sum() < 4 or len({p["id"] for p, m in zip(picks, mask) if m}) < 3:
        return None
    rounds = 2 if GATE_MODE != "mad" else GATE_ROUNDS
    for _ in range(rounds):
        before = mask
        fit = least_squares(
            lambda x: residual(x)[mask] / sigma(x)[mask],
            fit.x,
            bounds=BOUNDS,
            loss="soft_l1",
            max_nfev=150,
            diff_step=1e-4,
        )
        mask = np.abs(residual(fit.x)) < gates
        if GATE_MODE == "mad":
            mask = mad_gate(residual(fit.x), mask, phases)
            if np.array_equal(mask, before):
                break
    x = fit.x
    used_picks = [p for p, m in zip(picks, mask) if m]
    used = sorted({p["id"] for p in used_picks})
    az = np.sort(
        np.unique(
            np.degrees(
                np.arctan2((lons[mask] - x[1]) * np.cos(np.radians(x[0])), lats[mask] - x[0])
            )
            % 360
        )
    )
    gap = float(np.max(np.diff(np.r_[az, az[0] + 360])))
    pcount = sum(p["phase"] == "P" for p in used_picks)
    scount = sum(p["phase"] == "S" for p in used_picks)
    rms = float(np.sqrt(np.mean(residual(x)[mask] ** 2)))
    published = (
        len(used) >= 4
        and pcount >= 3
        and len(used_picks) >= 6
        and (scount > 0 or len(used) >= 5)
        and rms <= 1.5
    )
    cov = np.linalg.pinv(fit.jac.T @ fit.jac) * max(0.04, rms * rms)
    e = dict(
        lat=float(x[0]),
        lon=float(x[1]),
        depth_km=float(x[2]),
        origin=float(anchor + x[3]),
        rms_s=rms,
        gap_deg=gap,
        count=len(used),
        used=used,
        phase_count=len(used_picks),
        p_count=pcount,
        s_count=scount,
        degrees_of_freedom=max(0, len(used_picks) - 4),
        horizontal_sigma_km=float(np.sqrt(max(0, cov[0, 0] + cov[1, 1])) * 111),
        depth_sigma_km=float(np.sqrt(max(0, cov[2, 2]))),
        travel_model=model.name,
        status="located" if published else "candidate",
        revision=1,
        quality="自動定位" if published else "少站候選",
        quality_grade="C" if published else "D",
        quality_version="2",
        association_version=ASSOCIATION_VERSION,
        quality_reasons=[],
        updated=float(max(p["time"] for p in picks)),
        residuals=[
            dict(
                **p,
                observed=p["time"],
                predicted=float(anchor + x[3] + theory(x)[i]),
                residual_s=float(residual(x)[i]),
                used=bool(mask[i]),
            )
            for i, p in enumerate(picks)
        ],
    )
    if diagnose:
        diagnostics(e, used_picks, model)
    return e


def diagnostics(e, picks, model):
    from scipy.optimize import least_squares

    e["quality_grade"] = "C" if e["status"] == "located" else "D"
    e["quality_version"] = "2"
    # Profile likelihood: other parameters are refitted at each fixed depth.
    depths = sorted(
        set(
            [
                0,
                1,
                3,
                5,
                8,
                10,
                15,
                20,
                25,
                30,
                35,
                50,
                75,
                100,
                150,
                250,
                350,
                round(e["depth_km"], 2),
            ]
        )
    )
    lat = np.array([p["lat"] for p in picks])
    lon = np.array([p["lon"] for p in picks])
    elev = np.array([p.get("elevation_m", 0) for p in picks])
    t = np.array([p["time"] - e["origin"] for p in picks])
    phase = np.array([p["phase"] for p in picks])
    terms = np.array([pick_term(p, model) for p in picks])

    def r(x, z, indices=None):
        pred = terms.copy()
        for ph in ("P", "S"):
            m = phase == ph
            pred[m] += predict(model, x[0], x[1], z, lat[m], lon[m], ph, elev[m])
        val = pred + x[2] - t
        return val if indices is None else val[indices]

    profile = []
    for z in depths:
        f = least_squares(
            lambda x: r(x, z),
            [e["lat"], e["lon"], 0],
            bounds=([20, 117, -30], [27, 125, 30]),
            loss="soft_l1",
            max_nfev=70,
            diff_step=1e-4,
        )
        profile.append(dict(depth_km=z, rms_s=float(np.sqrt(np.mean(r(f.x, z) ** 2)))))
    best = min(v["rms_s"] for v in profile)
    plausible = [v["depth_km"] for v in profile if v["rms_s"] <= best + 0.3]
    bounded = min(plausible) > 0 and max(plausible) < 350 and max(plausible) - min(plausible) <= 40
    e["depth_profile"] = profile
    e["depth_range_km"] = [min(plausible), max(plausible)]
    # Depth trades off with origin time unless a station sits near the epicentre;
    # distant support phases (reduced weight) do not count.
    full = np.array([p.get("location_weight", 1.0) >= 1.0 for p in picks], dtype=bool)
    e["nearest_station_km"] = (
        float(np.min(distance(e["lat"], e["lon"], lat[full], lon[full]))) if full.any() else None
    )
    e["depth_status"] = "constrained" if bounded else "poorly-constrained"
    if e["depth_km"] < 1 or e["depth_km"] > 349:
        e["depth_status"] = "boundary"
    rng = np.random.default_rng(20261107)
    boot = []
    ids = sorted({p["id"] for p in picks})
    for _ in range(24):
        sampled = rng.choice(ids, len(ids), replace=True)
        idx = [i for sid in sampled for i, p in enumerate(picks) if p["id"] == sid]
        if len(set(sampled)) < 3:
            continue

        def rb(x):
            return r([x[0], x[1], x[3]], x[2], idx)

        f = least_squares(
            rb,
            [e["lat"], e["lon"], e["depth_km"], 0],
            bounds=([20, 117, 0, -30], [27, 125, 350, 30]),
            loss="soft_l1",
            max_nfev=100,
            diff_step=1e-4,
        )
        boot.append(dict(lat=float(f.x[0]), lon=float(f.x[1]), depth_km=float(f.x[2])))
    e["bootstrap"] = boot
    spread = (
        float(np.quantile([distance(e["lat"], e["lon"], b["lat"], b["lon"]) for b in boot], 0.9))
        if boot
        else None
    )
    e["horizontal_resampling_p90_km"] = spread
    stable = spread is not None and spread <= 30
    reliable = [p for p in picks if pick_confidence(p) >= TRUSTED_SCORE]
    reliable_sites = len({p["id"] for p in reliable})
    reliable_phases = len(reliable)
    reliable_p = sum(p["phase"] == "P" for p in reliable)
    reliable_s = sum(p["phase"] == "S" for p in reliable)
    e["reliable_station_count"] = reliable_sites
    e["reliable_phase_count"] = reliable_phases
    # A/B require enough reliable evidence; extra weak picks cannot promote C.
    reliable_location = reliable_phases >= 6 and reliable_p >= 3
    if (
        e["status"] == "located"
        and reliable_sites >= 5
        and reliable_location
        and e["gap_deg"] <= 240
        and e["rms_s"] <= 1.2
        and stable
    ):
        e["quality_grade"] = "B"
    if (
        e["status"] == "located"
        and reliable_sites >= 8
        and reliable_location
        and reliable_s > 0
        and e["gap_deg"] <= 180
        and e["rms_s"] <= 0.8
        and spread is not None
        and spread <= 15
        and bounded
    ):
        e["quality_grade"] = "A"
    reasons = []
    if reliable_sites < 5 or not reliable_location:
        reasons.append("高分震相或獨立站址不足，品質最高為 C")
    if e["count"] < 5:
        reasons.append("獨立站址不足五站")
    if e["gap_deg"] > 180:
        reasons.append("測站方位涵蓋不足")
    if not bounded:
        reasons.append("深度約束不足")
    if not stable:
        reasons.append("測站重抽樣水平解不穩定")
    if e["s_count"] == 0:
        reasons.append("缺少 S 波約束")
    e["quality_reasons"] = reasons


def raw_pick(pick):
    return {
        k: v for k, v in pick.items() if k not in ("observed", "predicted", "residual_s", "used")
    }


def select_arrivals(picks, event, model, max_distance=NEAR_DISTANCE_KM):
    candidates = {}
    for p in picks:
        delta = float(distance(event["lat"], event["lon"], p["lat"], p["lon"]))
        if delta > max_distance:
            continue
        tt = float(
            predict(
                model,
                event["lat"],
                event["lon"],
                event["depth_km"],
                p["lat"],
                p["lon"],
                p["phase"],
                p.get("elevation_m", 0),
            )
        ) + pick_term(p, model)
        residual = abs(p["time"] - event["origin"] - tt)
        # Arrival compatibility remains mandatory; confidence only breaks the
        # competition between plausible onsets instead of widening the gate.
        merit = residual + 0.6 * -np.log(pick_confidence(p))
        key = (p["id"], p["phase"])
        if np.isfinite(residual) and residual < 3:
            candidates.setdefault(key, []).append((merit, p, tt))
    chosen = {key: min(rows, key=lambda row: row[0]) for key, rows in candidates.items()}
    for key, rows in candidates.items():
        if key[1] != "S" or (key[0], "P") not in chosen:
            continue
        _, pp, tp = chosen[(key[0], "P")]
        consistent = [
            row
            for row in rows
            if row[1]["time"] > pp["time"]
            and abs((row[1]["time"] - pp["time"]) - (row[2] - tp)) < 3
        ]
        if consistent:
            chosen[key] = min(consistent, key=lambda row: row[0])
        else:
            del chosen[key]
    return [raw_pick(v[1]) for v in chosen.values()]


def support_location(near, picks, model):
    """A distant observation can neither establish nor rescue a local solution."""
    result = dict(near)
    result["near_solution"] = {
        k: near.get(k)
        for k in (
            "lat",
            "lon",
            "depth_km",
            "origin",
            "status",
            "count",
            "phase_count",
            "p_count",
            "s_count",
            "rms_s",
            "gap_deg",
        )
    }
    result["support_policy"] = dict(
        version=SUPPORT_POLICY_VERSION,
        near_km=NEAR_DISTANCE_KM,
        support_km=SUPPORT_DISTANCE_KM,
        weight=SUPPORT_WEIGHT,
    )
    result["support_decisions"] = []
    # Inspect far observations, even when the local solution remains a candidate.
    candidates = select_arrivals(
        picks, near, model, max_distance=getattr(model, "max_distance", 2000)
    )
    indexed = {(p["id"], p["phase"]): p for p in candidates}
    additions = []
    for p in candidates:
        delta = float(distance(near["lat"], near["lon"], p["lat"], p["lon"]))
        if delta <= NEAR_DISTANCE_KM:
            continue
        reason = None
        if near["status"] != "located":
            reason = "near-solution-not-qualified"
        elif delta > SUPPORT_DISTANCE_KM:
            reason = "beyond-support-distance-corroboration-only"
        elif p.get("score", 0) < 0.25:
            reason = "low-support-phase-score"
        elif p["phase"] == "S":
            pp = indexed.get((p["id"], "P"))
            if pp is None or pp.get("score", 0) < 0.25 or pp["time"] >= p["time"]:
                reason = "support-S-without-matching-P"
            else:
                tp, ts = (
                    float(
                        predict(
                            model,
                            near["lat"],
                            near["lon"],
                            near["depth_km"],
                            p["lat"],
                            p["lon"],
                            phase,
                            p.get("elevation_m", 0),
                        )
                    )
                    for phase in ("P", "S")
                )
                if abs((p["time"] - pp["time"]) - (ts - tp)) >= 3:
                    reason = "inconsistent-support-SP-interval"
        result["support_decisions"].append(
            dict(
                id=p["id"],
                phase=p["phase"],
                time=p["time"],
                distance_km=delta,
                accepted=reason is None,
                reason=reason or "support-candidate",
            )
        )
        if reason is None:
            additions.append(dict(p, location_weight=SUPPORT_WEIGHT))
    if not additions:
        return result
    local = [raw_pick(p) for p in near["residuals"] if p["used"]]
    refined = invert(local + additions, model, seed=near)
    good_local = (
        []
        if not refined
        else [
            p
            for p in refined["residuals"]
            if p["used"]
            and distance(refined["lat"], refined["lon"], p["lat"], p["lon"]) <= NEAR_DISTANCE_KM
        ]
    )
    retained = bool(
        refined
        and refined["status"] == "located"
        and len(good_local) >= near["phase_count"]
        and len({p["id"] for p in good_local}) >= near["count"]
        and np.sqrt(np.mean([p["residual_s"] ** 2 for p in good_local])) <= 1.5
        and distance(near["lat"], near["lon"], refined["lat"], refined["lon"]) <= 15
        and abs(near["depth_km"] - refined["depth_km"]) <= 20
        and abs(near["origin"] - refined["origin"]) <= 3
    )
    if retained:
        refined.update(
            {k: result[k] for k in ("near_solution", "support_policy", "support_decisions")}
        )
        adopted = {(p["id"], p["phase"]) for p in refined["residuals"] if p["used"]}
        for decision in refined["support_decisions"]:
            if decision["accepted"] and (decision["id"], decision["phase"]) not in adopted:
                decision.update(accepted=False, reason="support-outlier")
        return refined
    for decision in result["support_decisions"]:
        if decision["accepted"]:
            decision.update(accepted=False, reason="support-fit-degraded-near-solution")
    return result


def solution_rank(event):
    """Prefer reliable evidence over a larger collection of weak arrivals."""
    near = event.get("near_solution", event)
    adopted = [p for p in event.get("residuals", []) if p["used"]]
    evidence = sum(pick_confidence(p) ** 2 * p.get("location_weight", 1.0) for p in adopted)
    return (
        event["status"] == "located",
        evidence,
        near["phase_count"] + SUPPORT_WEIGHT * (event["phase_count"] - near["phase_count"]),
        near["count"] + SUPPORT_WEIGHT * (event["count"] - near["count"]),
        -event["rms_s"],
    )


def association_hypotheses(remaining):
    """Search confident and inclusive pools independently, with bounded work.

    The inclusive pool preserves weak-event sensitivity. The confident pool
    prevents an early noise onset from hiding a later, coherent P/S solution.
    Refinement must stay in its pool until hypotheses compete by evidence.
    """
    trusted = [p for p in remaining if pick_confidence(p) >= TRUSTED_SCORE]
    seen = set()
    pools = (trusted, remaining) if len(trusted) != len(remaining) else (remaining,)
    for pool in pools:
        windows = 0
        for seed in pool:
            if seed["phase"] != "P" or pick_confidence(seed) < 0.25:
                continue
            unique = {}
            for p in pool:
                if 0 <= p["time"] - seed["time"] <= 150:
                    unique.setdefault((p["id"], p["phase"]), p)
            regional = [
                p for p in unique.values() if 20 <= p["lat"] <= 27 and 117 <= p["lon"] <= 125
            ]
            if len(regional) < 4 or len({p["id"] for p in regional}) < 3:
                continue
            signature = tuple((p["id"], p["phase"], p["time"]) for p in regional)
            # The same initial window can refine differently in the two pools.
            key = (pool is remaining, signature)
            if key in seen:
                continue
            seen.add(key)
            yield regional, pool
            windows += 1
            if windows >= 60:
                break


def associate(picks, model, diagnose=True):
    """Associate picks; long archives are split so hypothesis limits apply per segment.

    association_hypotheses() tries at most 60 seed windows per pool. That bounds
    a live window, but on an hour of aftershocks it exhausts within the first
    minutes and every later event is silently dropped. Each segment keeps only
    events whose origin falls in its own core, and its picks extend one
    association window past the core, so an event near a boundary is solved
    whole by exactly one segment.
    """
    if not picks:
        return []
    times = [p["time"] for p in picks]
    first, last = min(times), max(times)
    if last - first <= LONG_ARCHIVE_S:
        return _associate_window(picks, model, diagnose)
    events = []
    start = first
    while start <= last:
        core_lo = -np.inf if start == first else start
        core_hi = np.inf if start + SEGMENT_S > last else start + SEGMENT_S
        window = [p for p in picks if start <= p["time"] < start + SEGMENT_S + SEGMENT_OVERLAP_S]
        for e in _associate_window(window, model, diagnose) if window else ():
            if core_lo <= e["origin"] < core_hi:
                events.append(e)
        start += SEGMENT_S
    # Neighbouring segments may place one event on either side of a boundary.
    accepted = []
    for e in sorted(events, key=solution_rank, reverse=True):
        if any(same_event(old, e, origin_window_s=15) for old in accepted):
            continue
        accepted.append(e)
    return sorted(accepted, key=lambda e: e["origin"])


def _solve(e, pool, model):
    """Refine a starting solution against its pick pool, then admit support phases."""
    if e is None:
        return None
    for _ in range(2):
        chosen = select_arrivals(pool, e, model)
        refined = invert(chosen, model, seed=e)
        if refined:
            e = refined
    # Recheck the radius at the final location before admitting any support.
    local = [
        raw_pick(p)
        for p in e["residuals"]
        if p["used"] and distance(e["lat"], e["lon"], p["lat"], p["lon"]) <= NEAR_DISTANCE_KM
    ]
    e = invert(local, model, seed=e)
    return None if e is None else support_location(e, pool, model)


def _conflicts(e, accepted):
    return any(
        (shared := arrival_overlap(e, old))["count"] >= 2 and shared["fraction"] >= 0.25
        for old in accepted
    )


def _unclaimed(pool, accepted):
    claimed = [p for old in accepted for p in observations(old)]
    return [
        p
        for p in pool
        if not any(
            p["phase"] == q["phase"]
            and p["id"] == q["id"]
            and abs(p["time"] - q.get("observed", q["time"])) <= ARRIVAL_TOLERANCE_S
            for q in claimed
        )
    ]


def _in_coda(e, accepted, model, share=0.5):
    """Whether most arrivals of ``e`` fall inside an accepted event's shaking.

    At every station of ``e`` an accepted event's predicted P to its S plus twice
    S-P (at least 10 s past P) is its shaking; leftover late phases and coda onsets
    of a large event can otherwise assemble into a phantom.
    """
    used = observations(e)
    if not used or not accepted:
        return False
    lat = np.array([p["lat"] for p in used])
    lon = np.array([p["lon"] for p in used])
    elev = np.array([p.get("elevation_m", 0) for p in used])
    t = np.array([p.get("observed", p["time"]) for p in used])
    inside = np.zeros(len(used), bool)
    for old in accepted:
        tp, ts = (
            old["origin"]
            + predict(model, old["lat"], old["lon"], old["depth_km"], lat, lon, ph, elev)
            for ph in ("P", "S")
        )
        end = np.maximum(ts + 2 * (ts - tp), tp + 10)
        inside |= (t >= tp - 1) & (t <= end)
    return bool(inside.sum() >= share * len(used))


def _admissible(r, accepted, model):
    """A re-searched solution: published, distinct, and not built from an accepted event."""
    return not (
        r is None
        or r["status"] != "located"
        or r["count"] < RESEARCH_MIN_STATIONS
        or _conflicts(r, accepted)
        or any(
            abs(r["origin"] - old["origin"]) < 15
            and distance(r["lat"], r["lon"], old["lat"], old["lon"]) < 40
            for old in accepted
        )
        or _in_coda(r, accepted, model)
    )


def _search_leftovers(picks, accepted, model, passes=2):
    """Search the arrivals no accepted event uses again (overlapping earthquakes)."""
    accepted = list(accepted)
    for _ in range(passes):
        free = _unclaimed(picks, accepted)
        found = []
        for regional, pool in association_hypotheses(free):
            r = _solve(invert(regional, model), pool, model)
            if _admissible(r, accepted + found, model):
                r["association_research"] = RESEARCH_VERSION
                found.append(r)
        if not found:
            break
        best = max(found, key=solution_rank)  # one per pass: the rest re-search without it
        accepted.append(best)
    return sorted(accepted, key=lambda e: e["origin"])


def _accept(events, model):
    """Accept hypotheses best first; a phase observation supports one earthquake only.

    With RESEARCH a hypothesis that conflicts with an accepted event is solved once
    more from the arrivals still unclaimed. It returns only as a published, distinct
    solution: a near copy of an accepted event (15 s, 40 km) is its leftover phases.
    """
    queue = sorted(events, key=lambda row: solution_rank(row[0]), reverse=True)
    accepted = []
    while queue:
        e, pool = queue.pop(0)
        if not _conflicts(e, accepted):
            accepted.append(e)
            continue
        if not RESEARCH or pool is None:
            continue
        free = _unclaimed(pool, accepted)
        seed = invert(select_arrivals(free, e, model), model, seed=e)
        r = _solve(seed, free, model)
        if not _admissible(r, accepted, model):
            continue
        r["association_research"] = RESEARCH_VERSION
        queue.append((r, None))
        queue.sort(key=lambda row: solution_rank(row[0]), reverse=True)
    return sorted(accepted, key=lambda e: e["origin"])


def _associate_window(picks, model, diagnose=True):
    picks = independent(picks)
    remaining = sorted(picks, key=lambda p: p["time"])
    events = []
    for regional, pool in association_hypotheses(remaining):
        e = _solve(invert(regional, model), pool, model)
        if e is None:
            continue
        duplicate = next(
            (old for old, _ in events if same_event(old, e, origin_window_s=15)),
            None,
        )
        if duplicate is not None:
            if solution_rank(e) > solution_rank(duplicate):
                events = [row for row in events if row[0] is not duplicate]
                events.append((e, pool))
        else:
            events.append((e, pool))
    events = _accept(events, model)
    if RESEARCH:
        events = _search_leftovers(remaining, events, model)
    if diagnose:
        for e in events:
            good = [p for p in e["residuals"] if p["used"]]
            diagnostics(e, good, model)
            # Distant geometry must not improve the quality grade or depth confidence.
            if any(p.get("location_weight", 1) < 1 for p in good):
                near = e["near_solution"]
                local = [
                    p
                    for p in good
                    if distance(near["lat"], near["lon"], p["lat"], p["lon"]) <= NEAR_DISTANCE_KM
                ]
                baseline = dict(near, quality_grade="C")
                diagnostics(baseline, local, model)
                ranks = {"A": 3, "B": 2, "C": 1, "D": 0}
                if ranks[e["quality_grade"]] > ranks[baseline["quality_grade"]]:
                    e["quality_grade"] = baseline["quality_grade"]
                e["near_solution"].update(
                    {
                        k: baseline[k]
                        for k in (
                            "quality_grade",
                            "quality_reasons",
                            "depth_status",
                            "depth_range_km",
                        )
                    }
                )
                e["quality_reasons"] = list(
                    dict.fromkeys(e["quality_reasons"] + baseline["quality_reasons"])
                )
                if baseline["depth_status"] != "constrained":
                    e["depth_status"] = baseline["depth_status"]
    for e in events:
        flag_teleseismic(e)
    return events


def flag_teleseismic(e):
    """Demote a plane-wave solution: the regional search cannot place a distant source."""
    e["wavefront"] = assess(e)
    if e["wavefront"]["suspected_teleseismic"]:
        e.update(status="candidate", quality="疑似遠地地震", quality_grade="D")
        e["quality_reasons"] = [describe(e["wavefront"])] + e.get("quality_reasons", [])
    return e
