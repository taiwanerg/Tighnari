"""Offline CAP polarity and cross-method agreement experiment on stored tensors."""

import argparse
import json
from pathlib import Path
from statistics import median

import numpy as np

from compare_mechanisms import candidates, load_events
from tighnari_seisloc.acquisition.fdsn import save_json
from tighnari_seisloc.processing.cmt import kagan
from tighnari_seisloc.processing.focal import tensor
from tighnari_seisloc.services.adaptive_cmt import CONFLICT_ANGLE

# Variants sharing an inversion are a single family, even when several bands agree.
FAMILIES = {
    "iris_cap": "regional",
    "iris_gdms_anchored": "regional",
    "regional_phase_windows": "regional",
    "regional_multiband": "regional",
    "regional_short": "regional",
    "regional_aqua": "aqua",
    "global": "global",
}
AGREEMENT = 30


def direction(row):
    mt = np.asarray(row.get("tensor_ned_nm"), dtype=float)
    if mt.shape == (3, 3) and np.isfinite(mt).all() and kagan(mt, mt) is not None:
        return mt


def consensus(rows):
    """Compare joint CAP with other method families before reading the catalog."""
    solutions = {row["id"]: direction(row) for row in rows}
    evidence = []
    for row in rows:
        name = row["id"]
        if name.split(":")[0] != "regional_cap_joint" or solutions[name] is None:
            continue
        support = set()
        conflicts = []
        comparisons = []
        for other in rows:
            key = other["id"]
            family = FAMILIES.get(key.split(":")[0])
            if not family or solutions[key] is None:
                continue
            angle = kagan(solutions[name], solutions[key])
            qualified = (
                other.get("status") == "experimental"
                and not other.get("reasons")
                and (other.get("first_motion_check") or {}).get("status") != "conflict"
            )
            comparisons.append(
                dict(
                    method=key,
                    family=family,
                    angle=angle,
                    qualified=qualified,
                    reasons=other.get("reasons", []),
                )
            )
            if qualified:
                if angle <= AGREEMENT:
                    support.add(family)
                elif angle > CONFLICT_ANGLE:
                    conflicts.append(key)
        evidence.append(
            dict(
                method=name,
                support=sorted(support),
                conflicts=conflicts,
                status=row["status"],
                reasons=row.get("reasons", []),
                comparisons=comparisons,
            )
        )
    return evidence


def score(key, rows, choice, refs):
    evidence = consensus(rows)
    primary = choice.get("representative")
    # Only propose a review candidate for unselected events, preserving every rejection reason.
    possible = [e["method"] for e in evidence if e["support"] and not e["conflicts"]]
    review = possible[0] if not primary and len(possible) == 1 else None
    solutions = {row["id"]: direction(row) for row in rows}
    scores = {}
    for source, ref in refs.items():
        if source not in ("AutoBATS", "RMT"):
            continue
        scores[source] = {name: kagan(mt, ref) for name, mt in solutions.items() if mt is not None}
    # A close but rejected pair is useful for diagnostics, never a vote for publication.
    weak_pairs = [
        [e["method"], other["method"]]
        for e in evidence
        for other in e["comparisons"]
        if other["angle"] <= AGREEMENT and not other["qualified"]
    ]
    return dict(
        id=key,
        baseline=primary,
        review_only=review,
        weak_pairs=weak_pairs,
        agreement=evidence,
        angles=scores,
    )


def summary(results, source):
    paired = []
    for case in results:
        angles = case["angles"].get(source, {})
        if "regional_cap" in angles and "regional_cap_joint" in angles:
            paired.append((angles["regional_cap"], angles["regional_cap_joint"]))

    def metrics(values):
        return dict(
            n=len(values),
            median_deg=median(values) if values else None,
            within_30=sum(v <= AGREEMENT for v in values),
        )

    return dict(
        cap=metrics([p[0] for p in paired]),
        joint=metrics([p[1] for p in paired]),
        improved=sum(b < a for a, b in paired),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument(
        "--comparison", type=Path, default=Path("runtime/mechanism-comparison.json")
    )
    parser.add_argument("--output", type=Path, default=Path("runtime/cap-consensus.json"))
    args = parser.parse_args()
    historical = []
    for case in json.loads((args.archive / "cases.json").read_text())["cases"]:
        key = case["group"] + "-" + case["key"]
        data = json.loads((args.archive / "out-v5-new" / (key + ".json")).read_text())
        refs = {s: np.asarray(r["tensor"]) for s, r in case["refs"].items()}
        historical.append(score(key, data["candidates"], data["choice"], refs))
    report = json.loads(args.comparison.read_text())
    references = {}
    for match in report["matches"]:
        ref = report["references"][match["reference"]]
        references.setdefault(match["event_id"], {})[ref["source"]] = tensor(*ref["plane"])
    live = []
    for event, jobs in load_events(args.snapshot):
        if event["id"] in references:
            rows, choice = candidates(event, jobs)
            live.append(score(event["id"], rows, choice, references[event["id"]]))
    if len(live) != len(references):
        parser.error("snapshot and comparison event IDs differ")
    stats = {}
    for label, results in (("historical", historical), ("live", live)):
        stats[label] = dict(
            total=len(results),
            baseline=sum(bool(r["baseline"]) for r in results),
            review_only=sum(bool(r["review_only"]) for r in results),
            **{source: summary(results, source) for source in ("RMT", "AutoBATS")},
        )
    save_json(args.output, dict(statistics=stats, historical=historical, live=live))
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
