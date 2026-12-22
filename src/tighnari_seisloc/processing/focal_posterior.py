"""Research DC posterior, with common-scale marginalisation and held-out sectors.

The reported mass is conditional on the error model and a 10 degree grid. It
is not a calibrated probability that a mechanism is correct.
"""

from collections import defaultdict
from functools import lru_cache
import numpy as np
from scipy.special import ndtr, softmax

from .focal import grid
from .cmt import kagan
from .regional_focal import rays


def site(row):
    return ".".join(row["id"].split(".")[:2])


def unique(rows):
    by_site = {}
    for r in rows:
        by_site.setdefault(site(r), r)
    return list(by_site.values())


def radiation(moments, rows, phase="p"):
    direction = rays(
        [r.get("s_azimuth", r["azimuth"]) if phase == "s" else r["azimuth"] for r in rows],
        [r["s_takeoff" if phase == "s" else "takeoff"] for r in rows],
    )
    traction = np.einsum("kij,nj->kni", moments, direction)
    radial = np.einsum("kni,ni->kn", traction, direction)
    return radial, traction - radial[:, :, None] * direction


def log_ratio(moments, rows, kind):
    p, _ = radiation(moments, rows)
    _, shear = radiation(moments, rows, "s")
    if kind == "joint_sh":
        az = np.radians([r.get("s_azimuth", r["azimuth"]) for r in rows])
        s = abs(-shear[:, :, 0] * np.sin(az) + shear[:, :, 1] * np.cos(az))
    elif kind == "vertical":
        az = np.radians([r["azimuth"] for r in rows])
        theta = np.radians([r["s_takeoff"] for r in rows])
        sv = np.column_stack(
            [np.cos(theta) * np.cos(az), np.cos(theta) * np.sin(az), -np.sin(theta)]
        )
        s = abs(np.einsum("kni,ni->kn", shear, sv))
    elif kind == "joint":
        s = np.linalg.norm(shear, axis=2)
    else:
        raise ValueError("Unsupported amplitude type")
    return np.log10(np.maximum(s, 0.01) / np.maximum(abs(p), 0.01))


def calibrate(training):
    """Fit instrument-specific residuals from training events only, shrunk toward zero."""
    offsets = defaultdict(list)
    for regional, mt in training:
        mt = np.asarray(mt, float)
        values, axes = np.linalg.eigh(mt)
        if min(np.diff(values)) <= 1e-8 * max(abs(values)):
            continue
        dc = axes @ np.diag([-1.0, 0.0, 1.0]) @ axes.T
        for kind in ("joint", "joint_sh"):
            rows = unique((regional.get(kind) or {}).get("observations", []))
            if len(rows) < 3:
                continue
            residual = np.array([r["log_sp"] for r in rows]) - log_ratio(dc[None], rows, kind)[0]
            for row, value in zip(rows, residual - np.median(residual)):
                offsets[kind, row["id"]].append(value)
    result = {"joint": {}, "joint_sh": {}}
    for (kind, key), values in offsets.items():
        n = len(values)
        if n >= 3:
            result[kind][key] = dict(
                events=n, offset=float(np.clip(np.median(values), -0.5, 0.5) * n / (n + 5))
            )
    return result


def corrected(rows, controls):
    return [dict(r, log_sp=r["log_sp"] - controls.get(r["id"], {}).get("offset", 0)) for r in rows]


@lru_cache(maxsize=1)
def frames():
    _, axes = np.linalg.eigh(grid()[1])
    axes[np.linalg.det(axes) < 0, :, 1] *= -1
    return axes


def angles(index):
    diag = np.einsum("nij,ij->nj", frames(), frames()[index])
    traces = diag.sum(1)
    return np.degrees(
        np.arccos(np.clip((np.maximum(traces, 2 * diag.max(1) - traces) - 1) / 2, -1, 1))
    )


def posterior(observations, ratios=(), kind="joint"):
    obs = unique([r for r in observations if r.get("polarity") in (-1, 1)])
    ratios = unique(ratios)
    out = dict(
        status="shadow",
        method="dc-posterior-v1",
        station_count=len(obs),
        ratio_count=len(ratios),
        kind=kind,
    )
    if len(obs) < 6:
        return dict(out, reasons=["too_few_polarities"])
    planes, moments = grid()
    prior = np.log(np.sin(np.radians(planes[:, 1])))
    # The grid includes vertical planes with both normal directions.
    prior[planes[:, 1] == 90] -= np.log(2)
    rad, _ = radiation(moments, obs)
    signs = np.asarray([r["polarity"] for r in obs])
    errors = np.clip([r.get("error_probability", 0.1) for r in obs], 0.02, 0.49)
    logp = np.log(errors + (1 - 2 * errors) * ndtr(rad * signs / 0.12))
    if ratios:
        delta = np.array([r["log_sp"] for r in ratios]) - log_ratio(moments, ratios, kind)
        # Unknown event amplitude scale, Gaussian log10 errors. Do not stack SH and vector ratios.
        delta /= 0.35

    def weights(excluded):
        score = prior + logp[:, [site(r) not in excluded for r in obs]].sum(1)
        keep = [site(r) not in excluded for r in ratios]
        if sum(keep) >= 3:
            score -= 0.5 * sum(keep) * np.var(delta[:, keep], axis=1)
        return softmax(score)

    w = weights(set())
    best = int(w.argmax())
    distances = angles(best)
    order = np.argsort(distances)
    mass = float(w[distances <= 30].sum())
    p90 = float(distances[order[np.searchsorted(np.cumsum(w[order]), 0.9)]])
    sectors = defaultdict(set)
    for r in [*obs, *ratios]:
        sectors[int(r["azimuth"] % 360 // 60)].add(site(r))
    folds = []
    for key, excluded in sorted(sectors.items()):
        test = [i for i, r in enumerate(obs) if site(r) in excluded]
        if not test or len(obs) - len(test) < 6:
            continue
        fw = weights(excluded)
        i = int(fw.argmax())
        folds.append(
            dict(
                sector=key,
                kagan_deg=kagan(moments[best], moments[i]),
                count=len(test),
                correct=int((rad[i, test] * signs[test] > 0).sum()),
            )
        )
    az = sorted(r["azimuth"] % 360 for r in obs)
    gap = float(np.diff([*az, az[0] + 360]).max())
    total = sum(x["count"] for x in folds)
    accuracy = sum(x["correct"] for x in folds) / total if total else None
    reasons = []
    if len(obs) < 10:
        reasons.append("too_few_polarities")
    if gap > 160:
        reasons.append("azimuth_gap")
    if np.ptp([r["takeoff"] for r in obs]) < 25:
        reasons.append("takeoff_range")
    if mass < 0.75:
        reasons.append("diffuse_posterior")
    if (
        len(folds) < 3
        or total != len(obs)
        or accuracy < 0.8
        or max(x["kagan_deg"] for x in folds) > 35
    ):
        reasons.append("sector_validation")
    return dict(
        out,
        plane=planes[best].tolist(),
        mass_30=mass,
        kagan_p90_deg=p90,
        azimuth_gap_deg=gap,
        held_out_accuracy=accuracy,
        folds=folds,
        reasons=reasons,
    )


# Ray depths integrated over when the located depth is unconstrained (uniform prior).
MARGINAL_DEPTHS_KM = (2, 5, 8, 12, 16, 20, 25, 30, 35)


def depth_marginal(observations, event, depths=MARGINAL_DEPTHS_KM):
    """Polarity-only DC posterior with the hypocentral depth integrated out.

    Offshore events are often located at the surface with an unresolved depth; their
    take-off angles are then wrong for most stations. On the three 2026-11-24..12-02 host
    events with at least 10 polarities and AutoBATS/RMT solutions, the posterior peak
    moved closer to the reference in all five pairs (median 55.5 -> 26.8 deg). With 8
    polarities (2026-11-25 18:17) it moved further away (47 -> 83 deg) and is flagged
    too_few_polarities. Shadow output only.
    """
    from .focal import at_depth

    obs = unique([r for r in observations if r.get("polarity") in (-1, 1)])
    out = dict(
        status="shadow",
        method="dc-posterior-depth-v1",
        station_count=len(obs),
        depths_km=list(depths),
    )
    if len(obs) < 6:
        return dict(out, reasons=["too_few_polarities"])
    planes, moments = grid()
    prior = np.log(np.sin(np.radians(planes[:, 1])))
    prior[planes[:, 1] == 90] -= np.log(2)
    terms = []
    for depth in depths:
        rows = unique(at_depth(obs, event, depth))
        if len(rows) != len(obs):
            return dict(out, reasons=["ray_tracing_failed"])
        rad, _ = radiation(moments, rows)
        signs = np.asarray([r["polarity"] for r in rows])
        errors = np.clip([r.get("error_probability", 0.1) for r in rows], 0.02, 0.49)
        terms.append(np.log(errors + (1 - 2 * errors) * ndtr(rad * signs / 0.12)).sum(1))
    score = prior + np.logaddexp.reduce(np.asarray(terms), axis=0)
    w = softmax(score)
    best = int(w.argmax())
    distances = angles(best)
    order = np.argsort(distances)
    by_depth = [int(t.argmax()) for t in terms]
    az = sorted(r["azimuth"] % 360 for r in obs)
    gap = float(np.diff([*az, az[0] + 360]).max())
    mass = float(w[distances <= 30].sum())
    reasons = []
    if len(obs) < 10:
        reasons.append("too_few_polarities")
    if gap > 160:
        reasons.append("azimuth_gap")
    if mass < 0.75:
        reasons.append("diffuse_posterior")
    return dict(
        out,
        plane=planes[best].tolist(),
        mass_30=mass,
        kagan_p90_deg=float(distances[order[np.searchsorted(np.cumsum(w[order]), 0.9)]]),
        azimuth_gap_deg=gap,
        depth_kagan_max_deg=float(max(distances[i] for i in by_depth)),
        reasons=reasons,
    )


def trials(focal, corrections, event=None):
    regional = focal.get("regional_comparison") or {}
    obs = (regional.get("polarity") or {}).get("observations") or focal.get("observations", [])
    results = {"polarity": posterior(obs)}
    if event is not None and event.get("depth_status") in ("poorly-constrained", "boundary"):
        results["polarity_depth"] = depth_marginal(obs, event)
    for kind in ("joint", "joint_sh"):
        rows = (regional.get(kind) or {}).get("observations", [])
        if len(rows) >= 3:
            results[kind] = posterior(obs, corrected(rows, corrections.get(kind, {})), kind)
    return results
