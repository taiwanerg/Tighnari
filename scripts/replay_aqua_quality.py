"""Replay local AQUA cases through the current production candidate path, without downloads."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import time

import numpy as np
from obspy.geodetics import gps2dist_azimuth

from tighnari_seisloc.processing import aqua

from tighnari_seisloc.acquisition.cmt_greens import GreenStores
from tighnari_seisloc.processing.cmt import kagan
from tighnari_seisloc.services.adaptive_cmt import (
    _shifted,
    aqua_candidate,
    aqua_panel,
    magnitude,
)


def reserved_ids(panels, fold=0):
    """Hash-rank unique IDs, taking one in each group of five across bands."""
    ids = {s["id"] for stations, _ in panels.values() for s in stations}
    return set(sorted(ids, key=lambda key: sha256(key.encode()).digest())[fold::5])


def prediction(row, stations, data, bank, window):
    """Predict once with the training solution, no timing, scale or station refits."""
    mask = aqua.component_mask(stations, data, window)
    n = round(window / aqua.DT)
    i = round(aqua.BEFORE / aqua.DT)
    mt = np.asarray(row["tensor_ned_nm"])
    coefficients = mt[[0, 1, 0, 0, 1], [0, 1, 1, 2, 2]]
    synthetic = aqua._windowed(bank, row["centroid_delay_s"], n)[0] @ coefficients
    observed = data[:, :, i : i + n]
    power, error = 0.0, 0.0
    sites = []
    for j, site in enumerate(stations):
        if not mask[j].any():
            continue
        y = observed[j, mask[j]]
        p = float(np.sum(y**2))
        e = float(np.sum((y - synthetic[j, mask[j]]) ** 2))
        if p <= 0 or not np.isfinite(e):
            raise ValueError("Invalid withheld station energy")
        sites.append(dict(id=site["id"], vr_pct=100 * (1 - e / p)))
        error += e
        power += p
    return dict(stations=sites, vr_pct=100 * (1 - error / power) if power else None)


def holdout(event, stores, paths, fold=0):
    """Split prepared records before the solver chooses the band and centroid.

    Inventory, deduplication and the input hypocentre are shared. Withhold the
    same station across bands. Exclude colocated alternatives from training.
    """
    band, window = aqua.band_and_window(magnitude(event))
    alternate = aqua.HIGHER_BAND if band == aqua.STANDARD_BAND else aqua.STANDARD_BAND
    panels = {b: aqua_panel(event, paths, b, window, {})[:2] for b in [band, alternate]}
    ids = reserved_ids(panels, fold)
    reserved = [s for stations, _ in panels.values() for s in stations if s["id"] in ids]

    def trainable(site):
        return site["id"] not in ids and all(
            gps2dist_azimuth(site["lat"], site["lon"], t["lat"], t["lon"])[0] >= 2000
            for t in reserved
        )

    train = {}
    for b, (stations, data) in panels.items():
        indices = [i for i, s in enumerate(stations) if trainable(s)]
        train[b] = ([stations[i] for i in indices], data[indices], {})
    row = aqua_candidate(event, stores, [], train)
    info = dict(fold=fold, reserved=sorted({s["id"] for s in reserved}), vr_pct=None)
    if row["status"] != "experimental":
        return row, dict(info, status="training_rejected")
    selected = tuple(row["band_hz"])
    stations, data = panels[selected]
    indices = [i for i, s in enumerate(stations) if s["id"] in ids]
    sites = [stations[i] for i in indices]
    if not sites:
        return row, dict(info, status="no_test_sites")
    east, north = row["offset_km"]
    bank = next(
        iter(
            stores.banks(
                _shifted(event, north, east), sites, [row["centroid_depth_km"]], band=selected
            )
        )
    )[1]
    info.update(prediction(row, sites, data[indices], bank, window))
    info["status"] = "tested" if info["stations"] else "no_test_components"
    return row, info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--stores", type=Path, default=Path("runtime/cmt-greens"))
    parser.add_argument("--only", nargs="+")
    parser.add_argument(
        "--holdout",
        action="store_true",
        help="Reserve one site per five unique IDs before inversion",
    )
    parser.add_argument("--fold", type=int, choices=range(5), default=0)
    args = parser.parse_args()
    if args.fold and not args.holdout:
        parser.error("--fold requires --holdout")
    cases = json.loads(args.manifest.read_text())["cases"]
    stores = GreenStores(args.stores, ("taiwan_wu2007_short",))
    args.output.mkdir(parents=True, exist_ok=True)
    for case in cases:
        key = f"{case['group']}-{case['key']}"
        if args.only and key not in args.only:
            continue
        if Path(key).name != key:
            raise ValueError(key)
        paths = [(p, Path(w), Path(x)) for p, w, x in case["inputs"]]
        start = time.monotonic()
        if args.holdout:
            row, validation = holdout(case["event"], stores, paths, args.fold)
        else:
            row = aqua_candidate(case["event"], stores, paths, {})
        angles = {}
        if row.get("tensor_ned_nm"):
            for ref, solution in case.get("refs", {}).items():
                angles[ref] = kagan(np.array(row["tensor_ned_nm"]), np.array(solution["tensor"]))
        record = dict(key=key, candidate=row, kagan_deg=angles, seconds=time.monotonic() - start)
        if args.holdout:
            record["holdout"] = validation
        with (args.output / (key + ".json")).open("x") as file:
            json.dump(record, file, allow_nan=False)
        print(key, row["status"], row.get("quality_grade"), round(record["seconds"], 1), flush=True)


if __name__ == "__main__":
    main()
