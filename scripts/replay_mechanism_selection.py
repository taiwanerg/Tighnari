"""Compare stored picks, consensus and grouped priorities without training on validation events."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median

import numpy as np
from compare_mechanisms import candidates, load_events
from tighnari_seisloc.processing.cmt import kagan
from tighnari_seisloc.processing.focal import tensor
from tighnari_seisloc.processing.mechanism_consensus import assess, family, tensor as moment
from tighnari_seisloc.services.mechanism_plot import public_mechanism
from tighnari_seisloc.acquisition.fdsn import save_json

SOURCES = ("AutoBATS", "RMT")


def case(key, split, event, rows, state, refs):
    consensus = assess(rows, state)
    gaps = [
        r["azimuth_gap_deg"]
        for r in rows
        if r.get("azimuth_gap_deg") is not None and r["id"].split(":")[0] == "regional_cap"
    ]
    gap = gaps[0] if gaps else (event.get("focal_mechanism") or {}).get("azimuth_gap_deg")
    depth = event.get("depth_km")
    mag = event.get("magnitude")
    groups = [
        "all",
        "depth:unknown"
        if depth is None
        else "depth:<30"
        if depth < 30
        else "depth:30-70"
        if depth < 70
        else "depth:70+",
        "M:unknown" if mag is None else "M:<4.5" if mag < 4.5 else "M:4.5-6" if mag < 6 else "M:6+",
        "gap:unknown" if gap is None else "gap:<=160" if gap <= 160 else "gap:>160",
    ]
    baseline = state.get("representative")
    methods = {r["id"]: mt for r in rows if (mt := moment(r)) is not None}
    official = public_mechanism(event)[0]
    # Only compare methods already accepted in the original non-conflicting panel.
    options = {}
    if baseline:
        for k in sorted(state["candidates"]):
            if k in methods:
                options.setdefault(k.split(":")[0], k)
    trial = (
        baseline if family(baseline or "") == "cap" and baseline in consensus["members"] else None
    )
    return dict(
        id=key,
        origin=event["origin"],
        split=split,
        groups=groups,
        baseline=baseline,
        majority=consensus["trial"],
        official=official,
        cap_fallback=official or trial,
        options=options,
        consensus=consensus,
        angles={
            s: {k: kagan(mt, ref) for k, mt in methods.items()}
            for s, ref in refs.items()
            if s in SOURCES
        },
    )


def learn(training):
    changes = defaultdict(list)
    for c in training:
        # One vote per event. Prefer AutoBATS for calibration if both are present.
        angles = c["angles"].get("AutoBATS") or c["angles"].get("RMT") or {}
        current = angles.get(c["baseline"])
        if current is None:
            continue
        for method, key in c["options"].items():
            if angles.get(key) is not None:
                for group in c["groups"][1:]:
                    if "unknown" not in group:
                        changes[group, method].append(angles[key] - current)
    return [
        dict(group=g, method=m, n=len(values), delta=median(values))
        for (g, m), values in changes.items()
        if len(values) >= 5 and median(values) < -3 and sum(values) < 0
    ]


def evaluate(cases):
    result = {}
    for source in SOURCES:
        for group in sorted({g for c in cases for g in c["groups"]}):
            batch = [c for c in cases if group in c["groups"] and source in c["angles"]]
            if not batch:
                continue
            totals = dict(n=len(batch))
            for kind in ("baseline", "majority", "grouped", "official", "cap_fallback"):
                values = [a for c in batch if (a := c["angles"][source].get(c[kind])) is not None]
                totals[kind] = dict(
                    count=len(values),
                    coverage=len(values) / len(batch),
                    median_deg=median(values) if values else None,
                    within_30=sum(a <= 30 for a in values),
                )
            reviews = [
                a
                for c in batch
                for r in c["consensus"]["review"]
                if r["review_only"] and (a := c["angles"][source].get(r["id"])) is not None
            ]
            totals["review_only"] = dict(
                candidates=len(reviews),
                within_30=sum(a <= 30 for a in reviews),
                median_deg=median(reviews) if reviews else None,
            )
            methods = {}
            for name in sorted({m for c in batch for m in c["options"]}):
                values = [
                    a
                    for c in batch
                    if (a := c["angles"][source].get(c["options"].get(name))) is not None
                ]
                methods[name] = dict(
                    count=len(values),
                    coverage=len(values) / len(batch),
                    median_deg=median(values) if values else None,
                    within_30=sum(a <= 30 for a in values),
                )
            totals["methods"] = methods
            result[source + "/" + group] = totals
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=Path("runtime/mechanism-compare-20261214"))
    parser.add_argument(
        "--snapshot", type=Path, default=Path("runtime/mech-check-26w51p/host.json")
    )
    parser.add_argument(
        "--comparison", type=Path, default=Path("runtime/mechanism-comparison.json")
    )
    parser.add_argument("--output", type=Path, default=Path("runtime/mechanism-selection.json"))
    args = parser.parse_args()
    cases = []
    for item in json.loads((args.archive / "cases.json").read_text())["cases"]:
        key = item["group"] + "-" + item["key"]
        data = json.loads((args.archive / "out-v5-new" / (key + ".json")).read_text())
        refs = {s: np.asarray(r["tensor"]) for s, r in item["refs"].items()}
        split = {"cohort-calibration": "training", "cohort-blind": "blind"}.get(
            item["group"], "extra"
        )
        cases.append(case(key, split, item["event"], data["candidates"], data["choice"], refs))
    report = json.loads(args.comparison.read_text())
    refs = defaultdict(dict)
    for match in report["matches"]:
        ref = report["references"][match["reference"]]
        refs[match["event_id"]][ref["source"]] = tensor(*ref["plane"])
    for event, jobs in load_events(args.snapshot):
        if event["id"] in refs:
            rows, state = candidates(event, jobs)
            cases.append(case(event["id"], "host", event, rows, state, refs[event["id"]]))
    training = [c for c in cases if c["split"] == "training"]
    rules = learn(training)
    results = {}
    for c in cases:
        c["overlap"] = any(abs(c["origin"] - r["origin"]) <= 15 for r in training)
        choices = [r for r in rules if r["group"] in c["groups"] and r["method"] in c["options"]]
        c["grouped"] = (
            c["options"][min(choices, key=lambda r: r["delta"])["method"]]
            if choices
            else c["baseline"]
        )
    for split in ("blind", "extra", "host", "historical"):
        batch = [
            c
            for c in cases
            if (
                c["split"] != "host"
                if split == "historical"
                else c["split"] == split and not c["overlap"]
            )
        ]
        results[split] = evaluate(batch)
        print(
            split,
            len(batch),
            "majority changes",
            sum(c["baseline"] != c["majority"] for c in batch),
            "reviews",
            sum(any(r["review_only"] for r in c["consensus"]["review"]) for c in batch),
        )
        for name, metrics in results[split].items():
            if name.endswith("/all"):
                print(name, metrics)
    print("rules", rules)
    save_json(args.output, dict(rules=rules, results=results, cases=cases))


if __name__ == "__main__":
    main()
