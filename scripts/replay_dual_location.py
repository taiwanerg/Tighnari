"""Compare H14 and AK135 on the same H14-associated observations, offline."""

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from statistics import median

from tighnari_seisloc.acquisition.fdsn import calibrated_records, save_json
from tighnari_seisloc.processing import location
from tighnari_seisloc.processing.intensity import distance_km
from tighnari_seisloc.processing.pipeline import analyze
from tighnari_seisloc.processing.travel import Ak135, locator_model


def cases(manifest, yaeyama):
    data = json.loads(manifest.read_text())
    yield from data["cases"]
    if yaeyama:
        for ref in data["catalog"]:
            if ref["lon"] < 122.8 or ref["lat"] > 25.6:
                continue
            key = datetime.fromtimestamp(ref["origin"], timezone.utc).strftime("%Y%m%d%H%M%S")
            raw = yaeyama / key / "raw"
            pairs = [
                (wave, wave.with_suffix(".xml"))
                for wave in sorted(raw.glob("*.mseed"))
                if wave.with_suffix(".xml").exists()
            ]
            yield dict(id=key, group="yaeyama", ref=ref, pairs=pairs)


def extract(case, model):
    from obspy import read, read_inventory

    records = []
    for wave, xml in case["pairs"]:
        batch, _ = calibrated_records(read(str(wave)), read_inventory(str(xml)), "archive")
        records.extend(batch)
    report = analyze(records, model, "phasenet") if records else {"events": []}
    return [
        dict(
            origin=e["origin"],
            status=e["status"],
            picks=[location.raw_pick(p) for p in e["residuals"]],
        )
        for e in report["events"]
    ]


def fit(picks, model, ref):
    event = location.invert(picks, model)
    if not event:
        return {"status": "failed"}
    result = {
        key: event[key]
        for key in ("lat", "lon", "depth_km", "origin", "count", "phase_count", "rms_s", "status")
    }
    result["horizontal_km"] = distance_km(event["lat"], event["lon"], ref["lat"], ref["lon"])
    result["depth_bias_km"] = event["depth_km"] - ref["depth_km"]
    result["depth_error_km"] = abs(result["depth_bias_km"])
    return result


def holdout(picks, models):
    # Hold both phases and all colocated instruments out together. Refit without a full-data seed.
    sites = sorted({p["id"] for p in picks})
    errors = []
    if len(sites) < 6:
        return errors
    for fold in range(3):
        excluded = set(sites[fold::3])
        train = [p for p in picks if p["id"] not in excluded]
        solutions = {key: location.invert(train, model) for key, model in models.items()}
        if not all(solutions.values()):
            continue
        for pick in picks:
            if pick["id"] not in excluded:
                continue
            row = dict(site=pick["id"], phase=pick["phase"])
            for key, model in models.items():
                e = solutions[key]
                time = location.predict(
                    model,
                    e["lat"],
                    e["lon"],
                    e["depth_km"],
                    pick["lat"],
                    pick["lon"],
                    pick["phase"],
                    pick.get("elevation_m", 0),
                )
                row[key] = float(
                    pick["time"] - e["origin"] - time - location.pick_term(pick, model)
                )
            if all(math.isfinite(row[key]) for key in models):
                errors.append(row)
    return errors


def evaluate(case, events, models):
    row = dict(id=case["id"], group=case["group"], reference=case["ref"])
    ref = case["ref"]
    if not ref:
        return dict(row, status="no_reference")
    matches = [
        e for e in events if e["status"] == "located" and abs(e["origin"] - ref["origin"]) <= 15
    ]
    if len(matches) != 1:
        return dict(row, status="ambiguous" if matches else "unmatched")
    picks = matches[0]["picks"]
    fits = {name: fit(picks, model, ref) for name, model in models.items()}
    errors = holdout(picks, models)
    for name, solution in fits.items():
        if errors:
            solution["holdout_mae_s"] = sum(abs(r[name]) for r in errors) / len(errors)
    paired = all(s["status"] == "located" for s in fits.values())
    # Catalog errors are evaluation outputs only. Ties keep the current locator.
    shadow = None
    if paired and len(errors) == len(picks):
        shadow = min(fits, key=lambda name: fits[name]["holdout_mae_s"])
    return dict(
        row,
        status="paired" if paired else "incomplete",
        shadow=shadow,
        solutions=fits,
        phase_count=len(picks),
        held_out=errors,
    )


def summarize(rows, models):
    paired = [r for r in rows if r["status"] == "paired"]
    validated = [r for r in paired if len(r["held_out"]) == r["phase_count"]]
    stats = dict(total=len(rows), paired=len(paired), validated=len(validated))
    stats["ak135_selected"] = sum(r["shadow"] == "ak135" for r in validated)
    if validated:
        for strategy in ("h14", "ak135", "shadow"):
            selected = [
                r["solutions"][r["shadow"] if strategy == "shadow" else strategy] for r in validated
            ]
            stats.setdefault("validated_medians", {})[strategy] = {
                field: median(s[field] for s in selected)
                for field in ("horizontal_km", "depth_error_km")
            }
    for key in models:
        stats[key] = {}
        for field in ("horizontal_km", "depth_error_km", "depth_bias_km", "holdout_mae_s"):
            sample = validated if field == "holdout_mae_s" else paired
            if sample:
                stats[key][field] = median(r["solutions"][key][field] for r in sample)
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--yaeyama", type=Path)
    parser.add_argument("--output", type=Path, default=Path("runtime/dual-location"))
    parser.add_argument("--extract", action="store_true", help="prepare observations only")
    parser.add_argument(
        "--reuse", action="store_true", help="reuse previously extracted observations"
    )
    args = parser.parse_args()
    config = location.configure(station_terms=True, research=True)
    if not config["station_terms"]:
        parser.error("missing station terms")
    model = locator_model()
    models = {"h14": model}
    if not args.extract:
        models["ak135"] = Ak135(args.output.parent / "ak135.npz")
    rows = []
    for i, case in enumerate(cases(args.manifest, args.yaeyama)):
        path = args.output / "observations" / (case["id"].replace("/", "__") + ".json")
        if args.reuse and path.exists():
            saved = json.loads(path.read_text())
            if saved["model"] != model.name or saved["config"] != config:
                parser.error(f"stale observations: {path}")
            events = saved["events"]
        else:
            events = extract(case, model)
            save_json(path, dict(events=events, config=config, model=model.name))
        if not args.extract:
            rows.append(evaluate(case, events, models))
        print(i + 1, case["id"], len(events), flush=True)
    if rows:
        groups = {"all": rows}
        for row in rows:
            groups.setdefault(row["group"], []).append(row)
        stats = {key: summarize(group, models) for key, group in groups.items()}
        save_json(
            args.output / "results.json",
            dict(
                config=config,
                models={k: m.name for k, m in models.items()},
                statistics=stats,
                cases=rows,
            ),
        )
        print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
