"""Offline replay of roadmap items 6–8 using local archives. Run from the repository root."""

import argparse
import json


def qc():

    from pathlib import Path
    from obspy import read, UTCDateTime
    from types import SimpleNamespace
    from tighnari_seisloc.processing.channel_qc import long_period, interference
    from tighnari_seisloc.acquisition.fdsn import clipped_counts

    root = Path("runtime/source-type-20261217")

    def check(key, files, t0, km):
        records = []
        for f in files:
            for tr in read(str(f)).select(component="Z").split():
                rate = tr.stats.sampling_rate
                for end in range(round(rate * 180), len(tr) + 1, round(rate * 30)):
                    x = tr.data[max(0, end - round(rate * 300)) : end]
                    if long_period(x, rate):
                        records.append(
                            SimpleNamespace(
                                id=tr.id,
                                end=float(tr.stats.starttime) + end / rate,
                                start=float(tr.stats.starttime),
                                metadata={"long_period": True},
                                clipped=clipped_counts(x, rate),
                            )
                        )
        peak = 0
        for time in sorted(set(round(r.end / 30) for r in records)):
            for w in interference(
                [r for r in records if round(r.end / 30) == time],
                [dict(id=key, t0=t0, distance_deg=km / 111.195)],
            ):
                peak = max(peak, len(w["stations"]))
        print(key, peak)
        return peak >= 3

    remote = []
    local = []
    for e in json.loads((root / "cases.json").read_text()):
        if e["kind"] == "teleseismic":
            remote.append(
                check(
                    e["id"],
                    (root / e["id"] / "raw").glob("*.mseed"),
                    float(UTCDateTime(e["origin"])),
                    e["dist_km"],
                )
            )
    for c in json.load(open("runtime/quakeneko-compare-20261214/cases.json"))["cases"][:10]:
        local.append(check(c["id"], [p[0] for p in c["pairs"]], c["start"] - 1000, 4500))
    print("QC remote", sum(remote), len(remote), "local", sum(local), len(local))


def noise():
    import numpy as np
    from tighnari_seisloc.processing.candace import locate_sources

    rng = np.random.default_rng(72)
    stations = [(rng.uniform(-60, 60), rng.uniform(-180, 180)) for i in range(24)]
    for count in [1, 2, 4]:
        print(
            count,
            sum(
                bool(
                    locate_sources(
                        [
                            dict(id=str(i), lat=a, lon=b, time=rng.uniform(0, 1200))
                            for i, (a, b) in enumerate(stations)
                            for _ in range(count)
                        ]
                    )
                )
                for _ in range(100)
            ),
        )


def candace():
    from tighnari_seisloc.processing.candace import (
        locate_sources,
        triggers,
        TAIWAN,
        catalogue_match,
    )
    from obspy.geodetics import locations2degrees
    from obspy import read, UTCDateTime
    from types import SimpleNamespace

    st = read("runtime/candace/seis-far-kamchatka.mseed")
    coords = {}
    for line in open("runtime/candace/seis-far-kamchatka.txt"):
        if line.startswith("#"):
            continue
        net, sta, la, lo, *_ = line.split("|")
        coords[sta] = dict(latitude=float(la), longitude=float(lo))
    inv = SimpleNamespace(get_coordinates=lambda name, t: coords[name.split(".")[1]])
    from obspy import Stream

    names = sorted(set(tr.stats.station for tr in st))
    selected = [names.pop(0)]
    while len(selected) < 24:

        def dist(name):
            return min(
                locations2degrees(*coords[name].values(), *coords[s].values()) for s in selected
            )

        key = max(names, key=dist)
        selected.append(key)
        names.remove(key)
    st = Stream([tr for tr in st if tr.stats.station in selected])

    t0 = float(UTCDateTime("2025-07-29T23:24:52.483Z"))
    windows = [dict(id="us6000qw60", t0=t0, lat=52.4948, lon=160.2395)]
    for subset in [
        st,
        Stream(
            [
                tr
                for tr in st
                if 30 <= locations2degrees(*TAIWAN, *coords[tr.stats.station].values()) <= 90
            ]
        ),
    ]:
        print(len(subset), "BHZ")
        for seconds in [460, 600, 900, 1100]:
            sources = locate_sources(
                triggers(subset.copy().trim(endtime=UTCDateTime(t0 + seconds)), inv)
            )
            assert len(sources) <= 1, "Duplicate Kamchatka source"
            a = sources[0] if sources else None
            print(
                seconds,
                a
                and (
                    catalogue_match(a, windows),
                    a["lat"],
                    a["lon"],
                    len(a["stations"]),
                    a["gap_deg"],
                    a["origin"] - t0,
                    a["p_time"] - t0,
                    a["rms_s"],
                ),
            )


def centroid():
    import pathlib
    from unittest.mock import patch
    from tighnari_seisloc.services.adaptive_cmt import (
        AdaptiveCMT,
        centroid_trial,
        select_with_first_motion,
    )
    from tighnari_seisloc.config import Settings
    from tighnari_seisloc.acquisition.fdsn import save_json

    root = pathlib.Path.cwd()
    base = root / "runtime/global-cmt-taiwan-2022-2026"
    settings = Settings(root, root / "unused", None, wphase_centroid=True)
    worker = AdaptiveCMT(settings, None, None)
    summary = []
    for c in json.load(open(base / "comparison.json"))["cases"]:
        d = base / c["id"]
        out = root / "runtime/wphase-shadow" / c["id"]
        out.mkdir(exist_ok=True, parents=True)
        for f in ("global.xml", "global.mseed"):
            if not (out / f).exists():
                (out / f).symlink_to(d / f)
            if (out / f).resolve() != (d / f).resolve():
                raise ValueError(f"Unexpected waveform source: {out / f}")
        e = dict(c["seed"], magnitude=c["catalog_magnitude"])
        with patch("tighnari_seisloc.acquisition.global_cmt.download"):
            job = worker._global(e, out, 2)
        rows = job["candidates"]
        state = select_with_first_motion(e, rows)
        trial = centroid_trial(rows, state)
        r = next((x for x in rows if x["id"] == "global_centroid"), {})
        ref = (c["results"].get("centroid") or {}).get("comparison") or {}
        row = dict(
            id=c["id"],
            reference=ref.get("mw"),
            fixed_mw=r.get("fixed_depth_mw"),
            mw=r.get("mw"),
            angle=r.get("fixed_depth_kagan_deg"),
            original=state.get("representative"),
            trial=trial,
        )
        print(row, flush=True)
        summary.append(row)
        save_json(root / "runtime/wphase-shadow/summary.json", summary)
    from statistics import median

    pairs = [r for r in summary if all(r[k] is not None for k in ("reference", "fixed_mw", "mw"))]
    for key in ("fixed_mw", "mw"):
        print(key, len(pairs), median(abs(r[key] - r["reference"]) for r in pairs))
    angles = [r["angle"] for r in summary if r["angle"] is not None]
    print("Kagan", len(angles), median(angles))
    print(
        "trial changes",
        sum(bool(r["trial"] and r["trial"]["method"] != r["original"]) for r in summary),
    )


if __name__ == "__main__":
    modes = {"candace": candace, "qc": qc, "noise": noise, "centroid": centroid}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=modes)
    modes[parser.parse_args().mode]()
