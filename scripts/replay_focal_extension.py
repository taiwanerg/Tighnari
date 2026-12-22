"""Frozen-input audit for DC posteriors, SKHASH, regional rays and research coverage."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
import numpy as np

from compare_mechanisms import candidates, load_events
from tighnari_seisloc.processing.focal_posterior import calibrate, corrected, trials, posterior
from tighnari_seisloc.processing.focal import tensor
from tighnari_seisloc.processing.cmt import kagan
from tighnari_seisloc.acquisition.fdsn import save_json


def read(path):
    return json.loads(path.read_text())


def metrics(values):
    n = len(values)
    angles = [v for v in values if v is not None]
    hits = sum(v <= 30 for v in angles)
    return dict(
        solve_rate=len(angles) / n if n else None,
        precision30=hits / len(angles) if angles else None,
        n=n,
        solved=len(angles),
        within30=hits,
        yield30=hits / n if n else None,
        median=median(angles) if angles else None,
        over60=sum(v > 60 for v in angles),
    )


def audit(snapshot):
    selected = 0
    status = Counter()
    reason = Counter()
    for event, jobs in load_events(snapshot):
        review = event.get("review") or {}
        if review.get("deleted") or review.get("error") or event.get("status") != "located":
            continue
        rows, choice = candidates(event, jobs)
        selected += int(bool(choice.get("representative")))
        status[choice.get("representative") or choice["status"]] += 1
        reason.update((event.get("focal_mechanism") or {}).get("reasons", []))
    return dict(
        representatives=selected,
        solve_rate=selected / sum(status.values()) if status else None,
        events=sum(status.values()),
        selection=status,
        initial_rejections=reason,
    )


def ray_test(root):
    rows = []
    for p in sorted((root / "rays-6km").glob("*/*.json")):
        q = root / "rays-8km" / p.parent.name / p.name
        if not q.exists():
            continue
        a, b = read(p), read(q)
        groups = [r[key]["observations"] for r, key in [(a, "p_1d"), (a, "p_3d"), (b, "p_3d")]]
        ids = set.intersection(*[{s["id"] for s in g} for g in groups])
        solves = [posterior([s for s in g if s["id"] in ids]) for g in groups]
        angles = []
        for i, j in ((0, 1), (0, 2), (1, 2)):
            angles.append(
                kagan(tensor(*solves[i]["plane"]), tensor(*solves[j]["plane"]))
                if all("plane" in s for s in solves)
                else None
            )
        rows.append(
            dict(
                id=p.parent.name,
                common=len(ids),
                angles_1d6_1d8_68=angles,
                stable=all(v is not None and v <= 30 for v in angles),
                solves=solves,
            )
        )
    return rows


def temporal(cases):
    # Secondary test only. Never include events from this panel in the blind calibration.
    ordered = sorted(
        [c for c in cases if c["group"] == "medium" and "AutoBATS" in c["refs"]],
        key=lambda c: c["event"]["origin"],
    )
    training = ordered[: len(ordered) // 2]
    controls = calibrate(
        [
            (
                (c["event"].get("focal_mechanism") or {}).get("regional_comparison") or {},
                c["refs"]["AutoBATS"]["tensor"],
            )
            for c in training
        ]
    )
    results = {}
    for c in ordered[len(training) :]:
        if any(abs(c["event"]["origin"] - t["event"]["origin"]) < 15 for t in training):
            continue
        scores = {}
        f = c["event"].get("focal_mechanism") or {}
        for name, calibration in (("raw", {}), ("corrected", controls)):
            for kind, row in trials(f, calibration).items():
                if kind == "polarity" or not row.get("plane"):
                    continue
                scores[name + "_" + kind] = kagan(
                    tensor(*row["plane"]), np.asarray(c["refs"]["AutoBATS"]["tensor"])
                )
        results[c["key"]] = scores
    return dict(training=[c["key"] for c in training], controls=controls, angles=results)


def review(scores):
    # A pass only requests a human review. Never issue deployment credentials.
    checks = {}
    for key, values in scores.items():
        if not key.startswith("blind/") or not key.endswith("/fallback"):
            continue
        base = scores[key.split("/")[0] + "/" + key.split("/")[1] + "/baseline"]
        added = values["solved"] - base["solved"]
        hits = values["within30"] - base["within30"]
        checks[key] = dict(
            added=added,
            additional_hits=hits,
            reviewable=added >= 15 and hits >= 0.8 * added and values["over60"] == base["over60"],
        )
    return dict(action="shadow", checks=checks)


def score_trials(held, results, root):
    """Add completed CAP trials before counting denominators, including unsolved events."""
    for key, c in held:
        for mode in ("coverage", "offshore", "deep"):
            path = root / mode / (key + ".json")
            if not path.is_file():
                continue
            for row in read(path)["candidates"]:
                if row.get("status") != "shadow" or not row.get("tensor_ned_nm"):
                    continue
                reasons = list(row.get("reasons", []))
                if row.get("fit_status") != "experimental":
                    reasons.append("unqualified_fit")
                results[key][mode + "_" + row["method"]] = dict(
                    tensor_ned_nm=row["tensor_ned_nm"],
                    reasons=reasons,
                    station_count=row["station_count"],
                )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive", type=Path, default=Path("runtime/mechanism-compare-20261214/cases.json")
    )
    parser.add_argument(
        "--snapshot", type=Path, default=Path("runtime/mech-check-26w51p/host.json")
    )
    parser.add_argument("--out", type=Path, default=Path("runtime/focal-extension"))
    parser.add_argument("--skhash", type=Path)
    args = parser.parse_args()
    root = args.out
    root.mkdir(parents=True, exist_ok=True)
    cases = read(args.archive)["cases"]
    training = [c for c in cases if c["group"] == "cohort-calibration" and "AutoBATS" in c["refs"]]
    controls = calibrate(
        [
            (
                (c["event"].get("focal_mechanism") or {}).get("regional_comparison") or {},
                c["refs"]["AutoBATS"]["tensor"],
            )
            for c in training
        ]
    )
    save_json(root / "corrections.json", controls)
    inputs = root / "skhash-inputs"
    inputs.mkdir(exist_ok=True)
    files = []
    results = {}
    held = []
    for c in cases:
        key = c["group"] + "-" + c["key"]
        if c["group"] == "cohort-calibration" or any(
            abs(c["event"]["origin"] - t["event"]["origin"]) < 15 for t in training
        ):
            continue
        held.append((key, c))
        f = c["event"].get("focal_mechanism") or {}
        regional = f.get("regional_comparison") or {}
        result = trials(f, controls)
        for name, value in trials(f, {}).items():
            if name != "polarity":
                result[name + "_raw"] = value
        results[key] = result
        pol = regional.get("polarity") or f
        if len(pol.get("observations", [])) >= 8:
            rows = corrected(
                (regional.get("joint") or {}).get("observations", []), controls["joint"]
            )
            file = inputs / (key + ".json")
            save_json(file, dict(pol, regional_comparison=dict(joint=dict(observations=rows))))
            files.append(file)
    save_json(root / "posteriors.json", results)
    if args.skhash and files:
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("crosscheck_skhash.py")),
                "--include-sp",
                "--skhash",
                str(args.skhash),
                "--out",
                str(root / "skhash"),
                *map(str, files),
            ],
            check=True,
        )
        sk = read(root / "skhash/summary.json")
        for key in results:
            for mode, rows in sk.get(key, {}).get("modes", {}).items():
                if rows:
                    results[key]["skhash_" + mode] = dict(
                        rows[0],
                        reasons=[]
                        if len(rows) == 1 and rows[0]["quality"] in ("A", "B")
                        else ["quality_or_multiple"],
                    )
    score_trials(held, results, root)
    scores = defaultdict(list)
    methods = sorted(set().union(*(r.keys() for r in results.values())))
    for key, c in held:
        for source in ("AutoBATS", "RMT"):
            if source not in c["refs"]:
                continue
            ref = np.asarray(c["refs"][source]["tensor"])
            original = read(args.archive.parent / "out-v5-new" / (key + ".json"))
            pick = original["choice"].get("representative")
            base = next((r for r in original["candidates"] if r["id"] == pick), {})
            baseline = (
                kagan(np.asarray(base["tensor_ned_nm"]), ref) if base.get("tensor_ned_nm") else None
            )
            prefix = ("blind" if c["group"] == "cohort-blind" else "extra") + "/" + source + "/"
            scores[prefix + "baseline"].append(baseline)
            for method in methods:
                row = results[key].get(method, {})
                moment = tensor(*row["plane"]) if row.get("plane") else row.get("tensor_ned_nm")
                angle = kagan(np.asarray(moment), ref) if moment is not None else None
                scores[prefix + method + "/all"].append(angle)
                scores[prefix + method + "/screened"].append(
                    angle if not row.get("reasons") else None
                )
                scores[prefix + method + "/fallback"].append(
                    baseline if baseline is not None else angle if not row.get("reasons") else None
                )
    output = dict(
        training=len(training),
        holdout=len(held),
        host=audit(args.snapshot),
        rays=ray_test(Path("runtime/focal-plan")),
        scores={k: metrics(v) for k, v in scores.items()},
        events=results,
    )
    output["release"] = review(output["scores"])
    save_json(root / "temporal.json", temporal(cases))
    save_json(root / "report.json", output)
    print(output["host"], flush=True)
    for k, v in output["scores"].items():
        if k.startswith("blind") and not k.endswith("fallback"):
            print(k, v)


if __name__ == "__main__":
    main()
