"""TW-PS-H14 3-D travel times for the locator.

A source-station time is the first arrival in the TW-PS-H14 Taiwan average 1-D model
(Huang et al. 2014, horizontally averaged in slowness over the island), plus a
per-station 3-D correction. The correction comes from ray perturbation: the 3-D slowness
less the 1-D slowness, integrated along the 1-D ray. By Fermat's principle the error is
second order in the perturbation, and any path's time bounds the first arrival from
above, so the correction takes the earliest of two ray families: the H14 average's rays
and Wu et al. (2007)'s.

Each station's correction is tabulated once, on a grid centred on the station
(azimuthal equidistant, so distance from it is exact), and kept in memory and,
optionally, on disk. Against fast-marching tables through the same model the P time is
within 0.05 s RMS to 30 km and 0.15 s to 100 km; beyond 100 km rays bend out of the 1-D
plane, a lateness removed by an empirical distance curve (BEND_S), leaving 0.3-0.45 s RMS.
"""

from pathlib import Path
import logging
import os
import tempfile
import threading

import numpy as np
from scipy.ndimage import map_coordinates

from .travel import ASSETS, FirstArrivalTable

LOG = logging.getLogger(__name__)
GRID = ASSETS / "tw_ps_h14.npz"
TAUP_MODEL = ASSETS / "taiwan_h14.npz"
TABLE = ASSETS / "taiwan_h14_first_arrival.npz"
RAYS = ASSETS / "taiwan_h14_rays.npz"
EARTH_KM = 6371.0
# The island box whose slowness average is the 1-D model (as QuakeNeko's taiwan_h14_1d).
TAIWAN_BOX = (22.0, 25.3, 120.1, 121.9)
RAY_DEPTHS = np.array(
    [0, 1, 2, 3, 4, 6, 8, 10, 12, 15, 18, 21, 25, 30, 35, 40, 50, 60, 70, 85, 100, 125, 150, 200.0]
)
RAY_DISTANCES = np.r_[np.arange(0, 20, 1.0), np.arange(20, 100, 2.0), np.arange(100, 440.1, 4.0)]
RAY_SAMPLES = 32
FAMILIES = ("h14", "wu2007")
STEP_KM = 5.0
HALF_KM = 300.0
AXIS = np.arange(-HALF_KM, HALF_KM + 1e-9, STEP_KM)
# Rays bend out of the 1-D plane, so the perturbed time runs late with distance. The median
# lateness against fast-marching tables through the same model (QuakeNeko, 01efd56;
# 112 Taiwan stations fitted, as many held out: bias within 0.05 s to 300 km after).
BEND_KM = np.array(
    [
        5.00,
        15.00,
        25.00,
        37.50,
        52.50,
        70.00,
        90.00,
        112.50,
        137.50,
        162.50,
        187.50,
        225.00,
        275.00,
        330.00,
    ]
)
BEND_S = {
    "P": np.array(
        [-0.01, -0.01, -0.01, -0.00, 0.01, 0.03, 0.05, 0.09, 0.13, 0.19, 0.25, 0.35, 0.45, 0.61]
    ),
    "S": np.array(
        [-0.02, -0.03, -0.03, -0.02, 0.01, 0.04, 0.08, 0.14, 0.22, 0.32, 0.43, 0.61, 0.80, 1.09]
    ),
}
CORRECTION_VERSION = "h14-3d-ray-perturbation-v1-5km-300km"


def load_grid(path=GRID):
    """The Vp/Vs grid, [depth][lat][lon], with Vs held to at most Vp/1.4 (as gdms-eq)."""
    with np.load(path) as data:
        grid = {k: data[k] for k in ("lon", "lat", "depth", "vp", "vs")}
    grid["vp"] = grid["vp"].astype(float)
    grid["vs"] = np.minimum(grid["vs"].astype(float), grid["vp"] / 1.4)
    return grid


def average_profile(grid, box=TAIWAN_BOX):
    """Vp and Vs at the grid's depths: the harmonic (travel-time) mean over `box`."""
    lat0, lat1, lon0, lon1 = box
    inside = ((grid["lat"] >= lat0) & (grid["lat"] <= lat1))[:, None] & (
        (grid["lon"] >= lon0) & (grid["lon"] <= lon1)
    )[None, :]
    return tuple(1 / np.mean(1 / grid[v][:, inside], axis=1) for v in ("vp", "vs"))


def azimuthal_equidistant(lat0, lon0, lat, lon):
    """(east, north) km of points in the frame centred on (lat0, lon0)."""
    p0, p = np.radians(lat0), np.radians(lat)
    dl = np.radians(np.asarray(lon) - lon0)
    hp, hl = np.sin((p - p0) / 2), np.sin(dl / 2)
    c = 2 * np.arcsin(np.minimum(1, np.sqrt(hp * hp + np.cos(p0) * np.cos(p) * hl * hl)))
    k = np.where(c > 1e-12, c / np.sin(np.maximum(c, 1e-12)), 1.0)
    return (
        EARTH_KM * k * np.cos(p) * np.sin(dl),
        EARTH_KM * k * (np.cos(p0) * np.sin(p) - np.sin(p0) * np.cos(p) * np.cos(dl)),
    )


def inverse_azimuthal_equidistant(lat0, lon0, x, y):
    p0, l0 = np.radians(lat0), np.radians(lon0)
    rho = np.hypot(x, y)
    c = rho / EARTH_KM
    ratio = np.divide(y * np.sin(c) * np.cos(p0), rho, out=np.zeros_like(rho), where=rho > 0)
    p = np.arcsin(np.clip(np.cos(c) * np.sin(p0) + ratio, -1, 1))
    lon = l0 + np.arctan2(x * np.sin(c), rho * np.cos(p0) * np.cos(c) - y * np.sin(p0) * np.sin(c))
    return np.degrees(p), np.degrees(lon)


def _index(axis, values):
    return np.interp(values, axis, np.arange(len(axis)))


class TaiwanH14(FirstArrivalTable):
    """First arrivals in the TW-PS-H14 Taiwan average 1-D model (over iasp91 below 410 km)."""

    name = "h14-first-arrival-v1"
    label = "台灣 TW-PS-H14 平均一維模型（初達波）"

    def __init__(self, cache=TABLE):
        super().__init__(cache)

    @classmethod
    def taup(cls):
        from obspy.taup import TauPyModel

        return TauPyModel(str(TAUP_MODEL))


class TaiwanH14_3D(TaiwanH14):
    """TW-PS-H14 3-D: the H14 1-D table plus each station's 3-D correction."""

    name = "tw-ps-h14-3d-v1"
    label = "台灣 TW-PS-H14 三維模型（Huang et al., 2014）"
    # RMS left after BEND_S against fast marching grows about linearly: 0.44 s (P) and
    # 0.71 s (S) at 200-300 km on held-out stations.
    error_s_per_km = {"P": 0.0017, "S": 0.003}

    def __init__(self, cache_dir=None):
        super().__init__()
        self.grid = load_grid()
        with np.load(RAYS) as data:
            self.rays = {k: data[k] for k in data.files}
        self.cache_dir = Path(cache_dir) / CORRECTION_VERSION if cache_dir else None
        self._lock = threading.Lock()
        self._slots = {}
        self._pending = set()
        # [phase][station slot][depth][north][east], contiguous per phase for flat gathers.
        self._data = np.zeros((2, 0, len(RAY_DEPTHS), len(AXIS), len(AXIS)), np.float16)

    @staticmethod
    def _key(lat, lon, elevation_m):
        return (round(float(lat), 4), round(float(lon), 4), int(round(float(elevation_m))))

    def slots(self, lat, lon, elevation_m=0):
        """Each station's row in the correction store, building those not yet there."""
        lat, lon, elev = np.broadcast_arrays(
            np.asarray(lat, float), np.asarray(lon, float), np.asarray(elevation_m, float)
        )
        keys = [self._key(*v) for v in zip(lat.ravel(), lon.ravel(), elev.ravel())]
        for key in sorted({k for k in keys if k not in self._slots}):
            # Built outside the lock, so a background prepare() never stalls a location.
            table = self._load_or_build(key)
            with self._lock:
                if key not in self._slots:
                    self._add(key, table)
        return np.array([self._slots[k] for k in keys], int).reshape(lat.shape)

    def prepare(self, stations):
        """Builds the corrections of (lat, lon, elevation_m) stations in the background."""
        with self._lock:
            todo = sorted({self._key(*s) for s in stations} - set(self._slots) - self._pending)
            self._pending.update(todo)
        if not todo:
            return

        def work():
            try:
                for key in todo:
                    self.slots(*key)
            except Exception:  # a failed warm-up leaves the station to be built on use
                LOG.exception("TW-PS-H14 correction warm-up failed")
            finally:
                with self._lock:
                    self._pending.difference_update(todo)

        threading.Thread(target=work, name="h14-3d-prepare", daemon=True).start()

    def _add(self, key, table):
        n = len(self._slots)
        if n == self._data.shape[1]:
            shape = list(self._data.shape)
            shape[1] = max(8, 2 * n)
            grown = np.zeros(shape, np.float16)
            grown[:, :n] = self._data[:, :n]
            self._data = grown
        self._data[:, n] = table
        self._slots[key] = n

    def _load_or_build(self, key):
        path = self.cache_dir / "{:.4f}_{:.4f}_{}.npy".format(*key) if self.cache_dir else None
        if path is not None and path.is_file():
            try:
                table = np.load(path)
                if table.shape == (2,) + self._data.shape[2:]:
                    return table
            except (OSError, ValueError):
                pass
        table = self.build_station(*key)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".npy", delete=False) as tmp:
                temporary = Path(tmp.name)
            try:
                np.save(temporary, table)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        return table

    def build_station(self, lat0, lon0, elevation_m=0):
        """The station's P and S corrections, s, on (RAY_DEPTHS, AXIS north, AXIS east)."""
        g, rays = self.grid, self.rays
        x, y = np.meshgrid(AXIS, AXIS)
        lat, lon = inverse_azimuthal_equidistant(lat0, lon0, x, y)
        fi, fj = _index(g["lat"], lat), _index(g["lon"], lon)
        r = np.hypot(x, y)
        j = np.clip(np.searchsorted(RAY_DISTANCES, r), 1, len(RAY_DISTANCES) - 1)
        j = np.where(np.abs(RAY_DISTANCES[j - 1] - r) < np.abs(RAY_DISTANCES[j] - r), j - 1, j)
        sea = list(g["depth"]).index(0.0)
        out = np.empty((2, len(RAY_DEPTHS)) + x.shape, np.float16)
        elev_km = max(0.0, elevation_m / 1000)
        for p, (phase, velocity) in enumerate((("P", g["vp"]), ("S", g["vs"]))):
            # The model resampled onto this station's frame, at its own depth nodes.
            column = np.stack(
                [map_coordinates(level, [fi, fj], order=1, mode="nearest") for level in velocity]
            )
            # Above sea level: a vertical leg, no faster than at sea level (as gdms-eq).
            c = (len(AXIS) - 1) / 2
            above = np.linspace(-elev_km, 0, 9)[:-1] + elev_km / 16
            v = map_coordinates(column, [_index(g["depth"], above), [c] * 8, [c] * 8], order=1)
            elevation = elev_km * np.mean(1 / np.minimum(v, column[sea, int(c), int(c)]))
            elevation -= elev_km / (5.8 if phase == "P" else 3.4)  # what times() adds
            reference = rays[f"h14_{phase}_t"]
            for i, depth in enumerate(RAY_DEPTHS):
                best = np.full(x.shape, np.inf)
                scale = np.hypot(r, depth) / np.maximum(np.hypot(RAY_DISTANCES[j], depth), 1e-6)
                for family in FAMILIES:
                    f = rays[f"{family}_{phase}_f"][i, j]
                    z = rays[f"{family}_{phase}_z"][i, j]
                    samples = [
                        _index(g["depth"], z).ravel(),
                        ((y[..., None] * (1 - f) + HALF_KM) / STEP_KM).ravel(),
                        ((x[..., None] * (1 - f) + HALF_KM) / STEP_KM).ravel(),
                    ]
                    v3 = map_coordinates(column, samples, order=1, mode="nearest").reshape(z.shape)
                    v1 = np.interp(z, g["depth"], rays[f"{family}_{phase}_v1"])
                    length = rays[f"{family}_{phase}_l"][i, j] * scale
                    time = rays[f"{family}_{phase}_t"][i, j] + (1 / v3 - 1 / v1).sum(-1) * length
                    best = np.minimum(best, time)
                out[p, i] = best - reference[i, j] + elevation
        LOG.info("TW-PS-H14 correction built for %.4f %.4f", lat0, lon0)
        return out

    def delay(self, lat, lon, depth_km, sta_lat, sta_lon, phase="P", elevation_m=0):
        """The 3-D correction, s, to add to times() for sources at (lat, lon, depth)."""
        slots = self.slots(sta_lat, sta_lon, elevation_m)
        lat, lon, depth, sta_lat, sta_lon, slots = np.broadcast_arrays(
            np.asarray(lat, float),
            np.asarray(lon, float),
            np.asarray(depth_km, float),
            np.asarray(sta_lat, float),
            np.asarray(sta_lon, float),
            slots,
        )
        x, y = azimuthal_equidistant(sta_lat, sta_lon, lat, lon)
        bend = np.interp(np.hypot(x, y), BEND_KM, BEND_S["P" if phase == "P" else "S"])
        n = len(AXIS) - 1
        fx = np.clip((x + HALF_KM) / STEP_KM, 0, n)
        fy = np.clip((y + HALF_KM) / STEP_KM, 0, n)
        fz = _index(RAY_DEPTHS, depth)
        ix, iy = np.minimum(fx.astype(int), n - 1), np.minimum(fy.astype(int), n - 1)
        iz = np.minimum(fz.astype(int), len(RAY_DEPTHS) - 2)
        wx, wy, wz = fx - ix, fy - iy, fz - iz
        table = self._data[0 if phase == "P" else 1].reshape(-1)
        size = len(AXIS)
        base = ((slots * len(RAY_DEPTHS) + iz) * size + iy) * size + ix
        value = np.zeros(base.shape)
        for dz, az in ((0, 1 - wz), (1, wz)):
            for dy, ay in ((0, 1 - wy), (1, wy)):
                for dx, ax in ((0, 1 - wx), (1, wx)):
                    corner = table.take(base + (dz * size + dy) * size + dx)
                    value += az * ay * ax * corner
        return value - bend


_SHARED = {}
_SHARED_LOCK = threading.Lock()


def shared_h14_3d(cache_dir=None):
    """One instance per cache directory, so services share station corrections."""
    key = str(cache_dir)
    with _SHARED_LOCK:
        if key not in _SHARED:
            _SHARED[key] = TaiwanH14_3D(cache_dir)
        return _SHARED[key]
