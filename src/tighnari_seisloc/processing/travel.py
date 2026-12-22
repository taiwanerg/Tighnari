"""Versioned, atomic first-arrival P/S tables from published 1-D velocity models."""

from pathlib import Path
import logging
import os
import tempfile
import threading
import numpy as np
from scipy.interpolate import RegularGridInterpolator

LOG = logging.getLogger(__name__)
_BUILD_LOCK = threading.Lock()
TABLE_VERSION = "taiwan-350km-2000km-v3"
ASSETS = Path(__file__).resolve().parents[1] / "assets"
TAIWAN_MODEL = ASSETS / "taiwan_wu2007.npz"
TAIWAN_TABLE = ASSETS / "taiwan_wu2007_first_arrival.npz"
DEPTHS = np.array(
    [0, 1, 3, 5, 8, 10, 15, 20, 25, 30, 35, 40, 50, 60, 75, 100, 125, 150, 200, 250, 300, 350]
)
DISTANCES = np.arange(0, 2001, 5.0)


class FirstArrivalTable:
    """First P and S times on a depth x epicentral-distance grid, built once with TauP."""

    name = None
    label = None
    table_version = TABLE_VERSION
    max_depth = 350.0
    max_distance = 2000.0

    def __init__(self, cache):
        cache = Path(cache)
        with _BUILD_LOCK:
            current = False
            if cache.exists():
                with np.load(cache) as data:
                    current = str(data.get("table_version", "")) == self.table_version
            if not current:
                self.build(cache)
        with np.load(cache) as data:
            self.depths, self.distances = data["depth"], data["distance"]
            self.p, self.s = data["p"], data["s"]
        self.interp = {
            phase: RegularGridInterpolator(
                (self.depths, self.distances), values, bounds_error=False, fill_value=np.nan
            )
            for phase, values in [("P", self.p), ("S", self.s)]
        }

    @classmethod
    def taup(cls):
        raise NotImplementedError

    @classmethod
    def build(cls, cache):
        cache = Path(cache)
        model = cls.taup()
        depths, distances = DEPTHS, DISTANCES
        p = np.full((len(depths), len(distances)), np.nan)
        s = p.copy()
        # Old tables of the same model remain physically valid inside their previous extent.
        old = {}
        if cache.exists():
            with np.load(cache) as data:
                same_model = str(data.get("model", cls.name)) == cls.name
                if same_model and {"depth", "distance", "p", "s"} <= set(data.files):
                    for i, z in enumerate(data["depth"]):
                        for j, r in enumerate(data["distance"]):
                            old[(float(z), float(r))] = (data["p"][i, j], data["s"][i, j])
        for i, depth in enumerate(depths):
            LOG.info("%s table: depth %.0f km", cls.name, depth)
            for j, dist in enumerate(distances):
                if (depth, dist) in old:
                    p[i, j], s[i, j] = old[(depth, dist)]
                    continue
                arrivals = model.get_travel_times(
                    max(0.001, depth), max(0.00001, dist / 111.195), phase_list=["P", "p", "S", "s"]
                )
                for phase, target in [("P", p), ("S", s)]:
                    values = [a.time for a in arrivals if a.name[0].upper() == phase]
                    target[i, j] = min(values) if values else np.nan
                if depth == 0 and dist == 0:
                    p[i, j] = s[i, j] = 0
        cache.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cache.parent, suffix=".npz", delete=False) as tmp:
            temporary = Path(tmp.name)
        try:
            np.savez(
                temporary,
                table_version=cls.table_version,
                model=cls.name,
                depth=depths,
                distance=distances,
                p=p,
                s=s,
            )
            os.replace(temporary, cache)
        finally:
            temporary.unlink(missing_ok=True)

    def times(self, depth_km, epicentral_km, phase="P", elevation_m=0):
        z, r = np.broadcast_arrays(np.asarray(depth_km, float), np.asarray(epicentral_km, float))
        return self.interp[phase](np.column_stack([z.ravel(), r.ravel()])).reshape(
            z.shape
        ) + np.asarray(elevation_m) / 1000 / (5.8 if phase == "P" else 3.4)


class Ak135(FirstArrivalTable):
    """Regional-distance first arrivals for the global AK135 model."""

    name = "ak135-first-arrival-v1"
    label = "AK135 一維模型（初達波）"
    table_version = f"{TABLE_VERSION}-ak135"

    @classmethod
    def taup(cls):
        from obspy.taup import TauPyModel

        return TauPyModel("ak135")


class Iasp91(FirstArrivalTable):
    name = "iasp91-first-arrival-v1"
    label = "IASP91 一維模型（初達波）"

    def __init__(self, cache="runtime/iasp91.npz"):
        super().__init__(cache)

    @classmethod
    def taup(cls):
        from obspy.taup import TauPyModel

        return TauPyModel("iasp91")


class TaiwanWu2007(FirstArrivalTable):
    """Wu et al. (2007) Table 1 crust over iasp91, the model used for first-motion rays.

    Taiwan's upper crust is much slower than iasp91 (surface Vp 3.9 against 5.8 km/s).
    With iasp91 the locator pulled shallow events to the surface: in the November 2026
    live catalogue 61 of 437 relocated events sat above 1 km with iasp91 and 23 with this
    model, and against CWA hypocentres the median depth bias fell from -5.7 to -2.3 km.
    """

    name = "wu2007-first-arrival-v1"
    label = "台灣 Wu et al. (2007) 一維模型（初達波）"

    def __init__(self, cache=TAIWAN_TABLE):
        super().__init__(cache)

    @classmethod
    def taup(cls):
        from obspy.taup import TauPyModel

        return TauPyModel(str(TAIWAN_MODEL))


def locator_model(root="."):
    """The locator's TW-PS-H14 3-D model, shared by every service of one runtime root.

    Station corrections are cached in runtime/tw_ps_h14_3d; the tables ship with the package.
    """
    from .travel3d import shared_h14_3d

    return shared_h14_3d(Path(root) / "runtime/tw_ps_h14_3d")
