"""Build the TW-PS-H14 locator assets from a gdms-eq `TWH14` model file.

    python scripts/build_h14_model.py path/to/tw_ps_h14.bin

TW-PS-H14 is Huang et al. (2014), EPSL 392:177, distributed by the IRIS/EarthScope Earth
Model Collaboration as EMC-TW-PS-H14. The
`TWH14` file is the same grid as converted by gdms-eq / QuakeNeko
(https://github.com/ExpTechTW/QuakeNeko, assets/velocity/tw_ps_h14.bin, AGPL-3.0).

Writes into the package assets:
- tw_ps_h14.npz: the Vp/Vs grid, [depth][lat][lon];
- taiwan_h14.npz: the island's slowness-averaged 1-D model for TauP (iasp91 below 410 km);
- taiwan_h14_first_arrival.npz: the locator's 1-D first-arrival table;
- taiwan_h14_rays.npz: first-arrival ray paths of the H14 and Wu (2007) 1-D models,
  resampled to RAY_SAMPLES segment midpoints, for the per-station 3-D corrections.
"""

import json
import struct
import sys
import tempfile
from pathlib import Path

import numpy as np
import obspy.taup
from obspy.taup import TauPyModel
from obspy.taup.taup_create import build_taup_model

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from build_taiwan_rays import PROFILE as WU2007  # noqa: E402
from tighnari_seisloc.processing import travel3d  # noqa: E402

EARTH_KM = travel3d.EARTH_KM


def read_twh14(path):
    raw = Path(path).read_bytes()
    if raw[:5] != b"TWH14":
        raise SystemExit(f"{path}: not a TWH14 model file")
    n = struct.unpack("<I", raw[8:12])[0]
    head = {k.lower(): v for k, v in json.loads(raw[12 : 12 + n]).items()}
    lon, lat, depth = (np.array(head[k], float) for k in ("lon", "lat", "depth"))
    shape = (len(depth), len(lat), len(lon))
    values = np.frombuffer(raw[12 + n :], "<f4")
    if values.size != 2 * np.prod(shape):
        raise SystemExit(f"{path}: {values.size} values for {shape} nodes")
    return dict(
        model=head.get("model", "TW-PS-H14"),
        lon=lon,
        lat=lat,
        depth=depth,
        vp=values[: values.size // 2].reshape(shape),
        vs=values[values.size // 2 :].reshape(shape),
    )


def taup_model(depth, vp, vs, name, out_dir):
    base = np.loadtxt(Path(obspy.taup.__file__).parent / "data/iasp91.tvel", skiprows=2)
    keep = depth >= 0
    rows = [
        (d, a, b, np.interp(d, base[:, 0], base[:, 3]))
        for d, a, b in zip(depth[keep], vp[keep], vs[keep])
    ]
    with tempfile.TemporaryDirectory() as tmp:
        tvel = Path(tmp) / f"{name}.tvel"
        np.savetxt(
            tvel, np.vstack((rows, base[base[:, 0] > 410])), header=f"{name}\nregional", comments=""
        )
        build_taup_model(str(tvel), str(out_dir), verbose=False)


def ray_family(model, phase):
    """Segment-midpoint samples of each first-arrival ray: fraction of the epicentral
    distance from the source, depth, segment length (km) and the 1-D time (s)."""
    shape = (len(travel3d.RAY_DEPTHS), len(travel3d.RAY_DISTANCES))
    f = np.zeros(shape + (travel3d.RAY_SAMPLES,), np.float32)
    z, length, time = f.copy(), np.zeros(shape), np.zeros(shape)
    for i, depth in enumerate(travel3d.RAY_DEPTHS):
        for j, dist in enumerate(travel3d.RAY_DISTANCES):
            arrivals = model.get_ray_paths(
                max(depth, 0.01), max(dist, 0.2) / 111.195, phase_list=[phase.lower(), phase]
            )
            ray = min(arrivals, key=lambda a: a.time)
            h, d = ray.path["dist"] * EARTH_KM, ray.path["depth"]
            s = np.r_[0, np.cumsum(np.hypot(np.diff(h * (EARTH_KM - d) / EARTH_KM), np.diff(d)))]
            q = (np.arange(travel3d.RAY_SAMPLES) + 0.5) / travel3d.RAY_SAMPLES * s[-1]
            f[i, j] = np.interp(q, s, h) / max(h[-1], 1e-9)
            z[i, j] = np.interp(q, s, d)
            length[i, j], time[i, j] = s[-1] / travel3d.RAY_SAMPLES, ray.time
    return f, z, length, time


def main(source):
    assets = travel3d.ASSETS
    grid = read_twh14(source)
    np.savez_compressed(
        travel3d.GRID,
        model=grid["model"],
        lon=grid["lon"],
        lat=grid["lat"],
        depth=grid["depth"],
        vp=grid["vp"].astype(np.float32),
        vs=grid["vs"].astype(np.float32),
    )
    grid = travel3d.load_grid()
    vp1, vs1 = travel3d.average_profile(grid)
    taup_model(grid["depth"], vp1, vs1, "taiwan_h14", assets)
    wu = np.array(WU2007, float)
    wu_vp, wu_vs = (
        np.interp(grid["depth"], wu[:, 0], wu[:, 1]),
        np.interp(grid["depth"], wu[:, 0], wu[:, 1] / wu[:, 2]),
    )
    rays = {}
    for family, model, profile in (
        ("h14", TauPyModel(str(travel3d.TAUP_MODEL)), (vp1, vs1)),
        ("wu2007", TauPyModel(str(assets / "taiwan_wu2007.npz")), (wu_vp, wu_vs)),
    ):
        for phase, v1 in zip("PS", profile):
            print(f"rays {family} {phase}", flush=True)
            f, z, length, time = ray_family(model, phase)
            rays.update(
                {
                    f"{family}_{phase}_f": f,
                    f"{family}_{phase}_z": z,
                    f"{family}_{phase}_l": length,
                    f"{family}_{phase}_t": time,
                    f"{family}_{phase}_v1": v1,
                }
            )
    np.savez_compressed(
        travel3d.RAYS, depth=travel3d.RAY_DEPTHS, distance=travel3d.RAY_DISTANCES, **rays
    )
    travel3d.TABLE.unlink(missing_ok=True)
    print("first-arrival table", flush=True)
    travel3d.TaiwanH14.build(travel3d.TABLE)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
