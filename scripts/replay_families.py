"""Replay calibrated vertical windows in chronological order into a fresh local database."""

import argparse
import numpy as np
from tighnari_seisloc.processing.cmt import kagan
from tighnari_seisloc.processing.focal import tensor
import json
from pathlib import Path
import tempfile

from tighnari_seisloc.processing.focal_family import features, analyze, extract
from tighnari_seisloc.services.waveforms import load_records
from tighnari_seisloc.acquisition.fdsn import save_json


def samples(root, host):
    if host:
        for line in host.read_text().splitlines():
            event = json.loads(line)
            rows = {}
            for r in event.pop("windows"):
                vector = features(r.pop("z"), r["rate"])
                if vector is not None:
                    rows[r["id"]] = dict(r, vector=vector)
            yield event, rows
    for f in sorted((root / "archived").glob("*/measurements.npz")):
        name = f.parent.name
        event = json.loads(f.with_name("event.json").read_text())
        focal = json.loads((root / "regression" / name / "with_gdms.json").read_text())
        event["id"] = name
        yield event, extract(event, load_records(f), focal)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=Path)
    parser.add_argument("--archive", type=Path, default=Path("runtime/focal-plan"))
    parser.add_argument("--out", type=Path, default=Path("runtime/focal-extension/families.json"))
    parser.add_argument("--references", type=Path)
    args = parser.parse_args()
    results = {}
    with tempfile.TemporaryDirectory() as work:
        for event, rows in sorted(
            samples(args.archive, args.host), key=lambda pair: pair[0]["origin"]
        ):
            results[event["id"]] = analyze(Path(work) / "family.db", event, rows)
    if args.references:
        for case in json.loads(args.references.read_text())["cases"]:
            row = results.get(case["key"])
            if not row:
                continue
            for key in ("individual", "vertical", "joint"):
                fit = row.get(key)
                if fit and fit.get("plane"):
                    fit["comparison"] = {
                        name: kagan(tensor(*fit["plane"]), np.asarray(ref["tensor"]))
                        for name, ref in case["refs"].items()
                    }
    args.out.parent.mkdir(exist_ok=True, parents=True)
    save_json(args.out, results)
    for k, r in results.items():
        print(
            k[:10],
            r["stations"],
            r["anchors"],
            len(r["links"]),
            r["checked"],
            r["agree"],
            len(r["added"]),
            len(r["vertical_ratios"]),
        )
