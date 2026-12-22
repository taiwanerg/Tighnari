"""Offline magnitude-only trial on precomputed AQUA v2 runs. No catalog updates."""

import argparse
from collections import defaultdict
import json
from math import isfinite
from pathlib import Path
from statistics import median, mean


def scalar_trial(row):
    """Exploratory stability limits. Never transfer a tensor or release flag."""
    if (
        row.get("id") != "regional_aqua"
        or row.get("method_version") != "aqua-cmt-tighnari-v2"
        or row.get("status") != "experimental"
        or row.get("reasons")
        or row.get("quality_grade") not in ("A", "B")
        or (row.get("station_count") or 0) < 5
        or row.get("previous_location")
        or row.get("mw") is None
        or not isfinite(row["mw"])
    ):
        return None
    d = row.get("aqua_diagnostics") or {}
    depth = d.get("depth_probe") or {}
    band = d.get("band_probe") or {}
    if depth.get("edge", "missing") is not None or band.get("status") != "tested":
        return None
    if band.get("mw") is None or not abs(row["mw"] - band["mw"]) <= 0.2:
        return None
    for name in ("site", "sector"):
        fold = (d.get("stability") or {}).get(name) or {}
        if not fold.get("completed") or fold["completed"] != fold.get("attempted"):
            return None
        if fold.get("max_delta_mw") is None or not 0 <= fold["max_delta_mw"] <= 0.1:
            return None
    return dict(
        id="regional_aqua", magnitude_only=True, mw=row["mw"], station_count=row["station_count"]
    )


def stats(errors):
    if not errors:
        return dict(n=0)
    absolute = list(map(abs, errors))
    return dict(
        n=len(errors),
        median_bias=median(errors),
        median_absolute=median(absolute),
        mean_absolute=mean(absolute),
        maximum_absolute=max(absolute),
        within_02=sum(e <= 0.2 for e in absolute),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    groups = defaultdict(list)
    rows = []
    for x in json.loads(args.summary.read_text()):
        key = x["key"]
        group = x["set"]
        if group == "archive":
            a = json.loads((args.archive / (key + ".json")).read_text())["candidate"]
        else:
            (path,) = (args.summary.parent / group).glob("*-" + key + ".json")
            a = next(
                r for r in json.loads(path.read_text())["candidates"] if r["id"] == "regional_aqua"
            )
        assert x["mw"] == a.get("mw")
        ref = next((k for k in ("RMT", "AutoBATS", "USGS") if x["ref_mw"].get(k) is not None), None)
        allowed = scalar_trial(a) is not None
        trial = (
            allowed and not x["representative"] and x["selection"] in ("unconstrained", "ambiguous")
        )
        info = dict(
            group=group,
            key=key,
            mw=x["mw"],
            reference=ref,
            ref_mw=x["ref_mw"].get(ref),
            selection=x["selection"],
            pick=x["representative"],
            stable=allowed,
            extra_trial=trial,
        )
        rows.append(info)
        if ref is None or x["mw"] is None:
            continue
        err = x["mw"] - info["ref_mw"]
        info["error"] = err
        for label in [group] + (["blind"] if key.startswith("cohort-blind-") else []):
            for name, include in {
                "all": True,
                "passed": a["status"] == "experimental",
                "failed": a["status"] != "experimental",
                "no_pick": not x["representative"],
                "stable": allowed,
                "extra_trial": trial,
            }.items():
                if include:
                    groups[label + "/" + name].append(err)
    result = {k: stats(v) for k, v in sorted(groups.items())}
    args.out.write_text(json.dumps(dict(summary=result, rows=rows), indent=2, allow_nan=False))
    for k, v in result.items():
        print(k, v["n"], round(v["mean_absolute"], 3), round(v["maximum_absolute"], 3))
    print("extra", [(r["group"], r["key"]) for r in rows if r["extra_trial"]])


if __name__ == "__main__":
    main()
