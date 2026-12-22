"""Re-fit regional stations with a coverage-first panel or extended QSEIS stores."""

import argparse
import json
from pathlib import Path
import numpy as np

from tighnari_seisloc.acquisition.cmt_greens import (
    GreenStores,
    SHORT_MODELS,
    DEEP_MODELS,
    OFFSHORE_MODELS,
)
from tighnari_seisloc.acquisition.fdsn import save_json
from tighnari_seisloc.processing.cmt import kagan
from tighnari_seisloc.services.adaptive_cmt import cap_trial, candidate_view


def cases(mode, manifest=None):
    if manifest:
        for c in json.loads(manifest.read_text())["cases"]:
            key = c["key"]
            if not key or Path(key).name != key or key in (".", ".."):
                raise ValueError("Invalid case key")
            yield (
                key,
                c["event"],
                [(s, Path(w), Path(x)) for s, w, x in c["inputs"]],
                c.get("refs", {}),
            )
        return
    if mode == "deep":
        for c in json.loads(Path("runtime/quakeneko-compare-20261214/cases.json").read_text())[
            "cases"
        ]:
            e = c["ref"] or {}
            if e.get("depth_km", 0) > 100:
                yield (
                    c["event"],
                    dict(e, magnitude=e["ml"]),
                    [("earthscope", Path(a), Path(b)) for a, b in c["pairs"]],
                    {},
                )
    else:
        for c in json.loads(Path("runtime/mechanism-compare-20261214/cases.json").read_text())[
            "cases"
        ]:
            yield (
                c["group"] + "-" + c["key"],
                c["event"],
                [(s, Path(w), Path(x)) for s, w, x in c["inputs"]],
                c["refs"],
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["coverage", "deep", "offshore"])
    parser.add_argument("keys", nargs="*")
    parser.add_argument("--root", type=Path, default=Path("runtime/focal-extension"))
    parser.add_argument(
        "--manifest", type=Path, help="Local cases with key, event, inputs and optional refs"
    )
    args = parser.parse_args()
    models = dict(coverage=SHORT_MODELS, deep=DEEP_MODELS, offshore=OFFSHORE_MODELS)[args.mode]
    greens = GreenStores(
        "runtime/cmt-greens" if args.mode == "coverage" else args.root / "greens/fine", models
    )
    samples = list(cases(args.mode, args.manifest))
    missing = set(args.keys) - {row[0] for row in samples}
    if missing:
        parser.error(f"Unknown events: {sorted(missing)}")
    for key, event, inputs, refs in samples:
        if args.keys and key not in args.keys:
            continue
        rows, audit = cap_trial(event, greens, inputs, args.mode)
        for row in rows:
            if row.get("tensor_ned_nm"):
                row["comparison"] = {
                    s: kagan(np.array(row["tensor_ned_nm"]), np.asarray(ref["tensor"]))
                    for s, ref in refs.items()
                }
        path = args.root / args.mode / (key + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        save_json(
            path,
            dict(
                id=key,
                candidates=[
                    dict(
                        candidate_view(r),
                        comparison=r.get("comparison"),
                        fit_status=r["fit_status"],
                    )
                    for r in rows
                ],
                audit=audit,
            ),
        )
        print(
            key,
            [
                (r["station_count"], r["fit_status"], r.get("reasons"), r.get("comparison"))
                for r in rows
            ],
            flush=True,
        )


if __name__ == "__main__":
    main()
