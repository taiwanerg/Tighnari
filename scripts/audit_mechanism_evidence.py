"""Read-only diagnostics on archived SeisLOC outputs. Never change candidate selection."""

import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median

import numpy as np

from tighnari_seisloc.processing import aqua, cmt, focal


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def signs(rows, tensor):
    """Count matches, nodal rays and mismatches using focal.polarity_agreement conventions.

    Also usable below the normal minimum count, for description only.
    """
    scale = np.linalg.norm(tensor) / np.sqrt(2)
    if not np.isfinite(scale) or scale <= 0:
        raise ValueError("Invalid tensor")
    counts = Counter(match=0, nodal=0, mismatch=0)
    for row in rows:
        a, t = np.radians([row["azimuth"], row["takeoff"]])
        ray = np.array([np.sin(t) * np.cos(a), np.sin(t) * np.sin(a), np.cos(t)])
        value = row["polarity"] * (ray @ tensor @ ray) / scale
        if not np.isfinite(value) or row["polarity"] not in (-1, 1):
            raise ValueError("Invalid polarity or ray")
        counts["nodal" if abs(value) < 0.05 else "match" if value > 0 else "mismatch"] += 1
    return counts


def depth_edge(event, row):
    depths = aqua.search_depths(event["depth_km"])
    z = row["centroid_depth_km"]
    if not depths or z not in depths:
        raise ValueError("Depth outside assumed AQUA grid")
    return "shallow" if z == depths[0] else "deep" if z == depths[-1] else "interior"


def event_report(event, mechanisms, planes):
    if event["revision"] != mechanisms["revision"]:
        raise ValueError("Different event revisions")
    first = event["focal_mechanism"]
    if any(first["location"][k] != event[k] for k in focal.LOCATION_FIELDS):
        raise ValueError("Stale first motions")
    obs = first["observations"]
    diagnostics = first.get("refinement_diagnostics", [])
    reasons = Counter(
        reason for r in diagnostics if r.get("timing_source_id") for reason in r["reasons"]
    )
    tensors = {str(plane): focal.tensor(*plane) for plane in planes}
    out = dict(
        id=event["id"],
        revision=event["revision"],
        picks=len(obs),
        polarity_gap_deg=aqua.azimuth_gap([r["azimuth"] for r in obs]),
        timed_record_reasons=reasons,
    )
    for r in mechanisms["candidates"]:
        if r.get("tensor_ned_nm") is None:
            continue
        mt = np.array(r["tensor_ned_nm"])
        tensors[r["id"]] = mt
        if r["id"] == "regional_aqua":
            out["aqua"] = dict(
                grid=aqua.search_depths(event["depth_km"]),
                edge=depth_edge(event, r),
                dc_fraction=aqua.double_couple_fraction(mt),
                gap_deg=r["azimuth_gap_deg"],
                vr_pct=r["vr_pct"],
            )
    out["stored_rays"] = {name: signs(obs, mt) for name, mt in tensors.items()}
    if planes:
        ref = focal.tensor(*planes[0])
        out["angle_to_first_plane"] = {k: cmt.kagan(v, ref) for k, v in tensors.items()}
        out["depth_sensitivity"] = {}
        for z in sorted(set(event.get("depth_range_km") or [])):
            rays = focal.at_depth(obs, event, z)
            out["depth_sensitivity"][str(z)] = {k: signs(rays, v) for k, v in tensors.items()}
    return out


def snapshot_report(snapshot):
    """Change only the count gate. Use the already de-duplicated stored observations."""
    n = Counter()
    failures = Counter()
    reasons = Counter()
    for e in snapshot["events"].values():
        review = e.get("review") or {}
        if review.get("deleted") or review.get("error") or e["status"] != "located":
            continue
        f = e.get("focal_mechanism") or {}
        obs = f.get("observations", [])
        n["events"] += 1
        n["at_least_10"] += len(obs) >= 10
        for r in f.get("refinement_diagnostics", []):
            if r.get("timing_source_id"):
                reasons.update(r.get("reasons", []))
        if not 8 <= len(obs) < 10:
            continue
        n["new_8_or_9"] += 1
        # Mirror focal.solve through the pre-stability gate, with the same tie breaker.
        planes, grid = focal.grid()
        loss = focal.polarity_losses(obs).mean(axis=1)
        best = focal.representative_best(loss, planes, grid)
        near = grid[loss <= loss[best] + 1 / len(obs)]
        cosine = np.einsum("kij,ij->k", near, grid[best]) / 2
        spread = np.rad2deg(np.arccos(np.clip(cosine, -1, 1))).max()
        checks = {
            "gap": aqua.azimuth_gap([r["azimuth"] for r in obs]) > 160,
            "takeoff": np.ptp([r["takeoff"] for r in obs]) < 25,
            "misfit": loss[best] > 0.15,
            "spread": spread > 35,
            "depth": e.get("depth_status") != "constrained",
        }
        failures.update(k for k, failed in checks.items() if failed)
        n["new_passing_before_stability"] += int(not any(checks.values()))
    return dict(counts=n, overlapping_failures=failures, timed_record_reasons=reasons)


def archive_report(root):
    """One reference per earthquake, in the order used by the original archive scorer."""
    cases = read(root / "cases.json")["cases"]
    rows = []
    inactive = {}
    for case in cases:
        path = root / "out-aqua-taiwan_wu2007_short" / f"{case['group']}-{case['key']}.json"
        row = read(path)
        # _station_fits uses -inf when masked observed energy is zero.
        stations = row.get("stations", [])
        active = [s for s in stations if s["vr"] is not None and np.isfinite(s["vr"])]
        if len(active) < len(stations):
            inactive[path.stem] = dict(
                quality=row["quality"],
                counted=len(stations),
                finite_vr=len(active),
                gap_deg=aqua.azimuth_gap([s["azimuth"] for s in active]),
            )
        if row["status"] != "published":
            continue
        event = case["event"]
        ref = next(case["refs"][k] for k in ("RMT", "AutoBATS", "USGS") if k in case["refs"])
        angle = cmt.kagan(np.asarray(row["tensor_ned_nm"]), np.asarray(ref["tensor"]))
        if angle is None:
            raise ValueError("Undefined Kagan angle")
        rows.append((depth_edge(event, row), angle, event["magnitude"], row["dc"]))

    def stats(group):
        return dict(
            n=len(group),
            within30=sum(r[1] <= 30 for r in group),
            over60=sum(r[1] > 60 for r in group),
            median_deg=median(r[1] for r in group) if group else None,
        )

    return dict(
        cases=len(cases),
        input_below4=sum(
            c["event"].get("magnitude") is not None and c["event"]["magnitude"] < 4 for c in cases
        ),
        nonfinite_station_vr=inactive,
        accepted=stats(rows),
        below4=stats([r for r in rows if r[2] is not None and r[2] < 4]),
        edge=stats([r for r in rows if r[0] != "interior"]),
        interior=stats([r for r in rows if r[0] == "interior"]),
        dc_below_half=stats([r for r in rows if r[3] < 0.5]),
    )


def mask_probe():
    """Synthetic unit check: three informative sites plus two noise-only sites."""
    rng = np.random.default_rng(17)
    stations = [
        dict(id=f"TEST.{i}", distance_km=60, azimuth=az)
        for i, az in enumerate([0, 20, 40, 150, 250])
    ]
    duration = int((cmt.BEFORE + cmt.AFTER) / cmt.DT)
    design = np.zeros((5, 3, duration, 5))
    start = int((cmt.BEFORE + 15) / cmt.DT)
    design[:, :, start : start + 24] = rng.normal(size=(5, 3, 24, 5)) * 1e-16
    data = rng.normal(scale=0.01, size=design.shape[:-1])
    data[:3] += design[:3] @ (np.array([1, -1, 0, 0, 0]) * 1e16)

    def bank(north, east, depths):
        return np.broadcast_to(design, (len(depths), *design.shape))

    active = aqua.component_mask(stations, data, 60).any(axis=1)
    fit = aqua.invert(dict(depth_km=14), stations, data, bank, band=aqua.STANDARD_BAND, window_s=60)
    gap = aqua.azimuth_gap([s["azimuth"] for s, ok in zip(stations, active) if ok])
    return dict(
        active_sites=int(active.sum()),
        reported_sites=fit["station_count"],
        active_gap_deg=gap,
        reported_gap_deg=fit["azimuth_gap_deg"],
        reported_quality=fit["quality"],
        active_quality=aqua.grade(int(active.sum()), fit["vr"], gap),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--mask-probe", action="store_true")
    parser.add_argument("--event", type=Path, help="Public event JSON with sibling .mech JSON")
    parser.add_argument("--plane", type=float, nargs=3, action="append", default=[])
    args = parser.parse_args()
    if not (args.event or args.snapshot or args.archive or args.mask_probe) or (
        args.plane and not args.event
    ):
        parser.error("Provide a data source. --plane requires --event.")
    result = {}
    if args.mask_probe:
        result["mask_probe"] = mask_probe()
    if args.snapshot:
        result["snapshot"] = snapshot_report(read(args.snapshot))
    if args.archive:
        result["archive"] = archive_report(args.archive)
    if args.event:
        result["event"] = event_report(
            read(args.event), read(args.event.with_suffix(".mech")), args.plane
        )
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
