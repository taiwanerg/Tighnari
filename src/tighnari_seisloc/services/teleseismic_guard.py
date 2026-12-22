"""Cancel weak live events that a distant earthquake's waves explain (TELESEISMIC_GUARD).

processing/wavefront.py recognises a teleseismic plane wave only from five P
sites; most teleseismic false events have three or four. This guard uses the
USGS catalogue instead: once a distant earthquake is listed, live events whose
origin falls while its waves cross Taiwan, and whose arrivals lack the local
S-P times of a real earthquake, are cancelled through the store's automatic
cancellation (audit "auto-cancel-catalogue", Discord report edited).

Calibrated on the host's live events 2026-11-07..2026-12-18 (2408 events, 18
deleted by hand): all 9 teleseismic false events the reviewers deleted fall in a
window and have at most 2 Wadati pairs, as does a 350 km "M4.6" from the
Vanuatu M6.5 P; every real located event inside a window had 3-40 pairs.
Windows cover about 1 % of the time.
"""

import asyncio
import json
import logging
import time

import httpx

from ..processing.wavefront import wadati_pairs

LOG = logging.getLogger(__name__)
FEED = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_week.geojson"
VERSION = "usgs-window-wadati-v1"
REFERENCE = (23.7, 121.0)
MIN_DISTANCE_DEG = 6.0  # nearer events are regional; the locator handles them
MAIN_MAGNITUDE = 6.0
# Aftershocks of a great event: smaller, but the false events of 2026-11-30
# followed M4.7-5.4 Rat Islands aftershocks of the M7.4.
SEQUENCE_MAGNITUDE = 6.5
AFTERSHOCK_MAGNITUDE = 4.5
SEQUENCE_KM = 200.0
SEQUENCE_HOURS = 48.0
BEFORE_P_S = 60.0  # a false source is placed up to ~55 s before its picks
AFTER_P_S = 1200.0  # every reviewed false event came within P + 1050 s
SURFACE_KM_S = 3.0
MAX_WADATI_PAIRS = 2
LOOKBACK_S = 6 * 3600
POLL_S = 120
# Smallest ML that waits for a possible CWA report (smallest CWA report seen: 3.1).
CWA_FELT_MAGNITUDE = 3.0


def _distance_km(a_lat, a_lon, b_lat, b_lon):
    from obspy.geodetics import gps2dist_azimuth

    return gps2dist_azimuth(a_lat, a_lon, b_lat, b_lon)[0] / 1000


class Windows:
    """Arrival windows of distant catalogue earthquakes at Taiwan."""

    def __init__(self):
        self._model = None
        self._cache = {}

    def model(self):
        if self._model is None:
            from obspy.taup import TauPyModel

            self._model = TauPyModel("iasp91")
        return self._model

    def build(self, features):
        from obspy.geodetics import locations2degrees

        quakes = []
        for f in features:
            props, geometry = f.get("properties") or {}, f.get("geometry") or {}
            coords = geometry.get("coordinates") or []
            if len(coords) < 3 or props.get("mag") is None or props.get("time") is None:
                continue
            lon, lat, depth = coords[:3]
            quakes.append(
                dict(
                    id=f.get("id"),
                    lat=lat,
                    lon=lon,
                    depth_km=max(0.0, depth or 0.0),
                    mag=float(props["mag"]),
                    t0=props["time"] / 1000,
                    place=props.get("place") or "",
                )
            )
        great = [q for q in quakes if q["mag"] >= SEQUENCE_MAGNITUDE]
        out = []
        for q in quakes:
            deg = locations2degrees(q["lat"], q["lon"], *REFERENCE)
            if deg < MIN_DISTANCE_DEG:
                continue
            aftershock = q["mag"] < MAIN_MAGNITUDE
            if aftershock and not (
                q["mag"] >= AFTERSHOCK_MAGNITUDE
                and any(
                    0 <= q["t0"] - g["t0"] <= SEQUENCE_HOURS * 3600
                    and _distance_km(q["lat"], q["lon"], g["lat"], g["lon"]) <= SEQUENCE_KM
                    for g in great
                )
            ):
                continue
            key = (q["id"], q["t0"], q["depth_km"], round(deg, 3))
            if key not in self._cache:
                arrivals = self.model().get_travel_times(
                    q["depth_km"], deg, phase_list=["P", "Pdiff", "PKP", "PKIKP"]
                )
                self._cache[key] = min((a.time for a in arrivals), default=None)
            travel = self._cache[key]
            if travel is None:
                continue
            tp = q["t0"] + travel
            end = min(tp + AFTER_P_S, q["t0"] + deg * 111.195 / SURFACE_KM_S + 60)
            out.append(
                dict(
                    q,
                    distance_deg=deg,
                    p_time=tp,
                    start=tp - BEFORE_P_S,
                    end=end,
                    aftershock=aftershock,
                )
            )
        return out


def judge(event, windows):
    """The cancellation evidence for one live event, or None to keep it."""
    window = next((w for w in windows if w["start"] <= event["origin"] <= w["end"]), None)
    if window is None:
        return None
    used = [p for p in event.get("residuals") or [] if p.get("used")]
    if not used:
        return None  # no adopted arrivals stored (older payloads): cannot judge, keep
    pairs = wadati_pairs(used, event["origin"])
    if pairs > MAX_WADATI_PAIRS:
        return None
    return dict(
        version=VERSION,
        catalogue_id=window["id"],
        magnitude=window["mag"],
        place=window["place"],
        distance_deg=round(window["distance_deg"], 1),
        seconds_after_p=round(event["origin"] - window["p_time"], 1),
        wadati_pairs=pairs,
        aftershock=window["aftershock"],
    )


def describe(evidence):
    return (
        f"發生於 {evidence['place']} M{evidence['magnitude']:.1f} 遠地地震"
        f"（{evidence['distance_deg']:.0f}°）波動通過台灣期間，且缺乏區域 S−P，疑似遠地地震"
    )


class TeleseismicGuard:
    def __init__(self, settings, store, cwa=False):
        self.settings, self.store = settings, store
        # With CWA_REPORTS, events a CWA report matches are real; felt-size ones
        # wait until a report could have been issued before they are judged.
        self.cwa = cwa
        self.windows = Windows()
        self.current = ()
        self.stopping = False
        self.status = dict(state="idle")

    def fetch(self):
        response = httpx.get(FEED, timeout=30, headers={"User-Agent": "tighnari-seisloc"})
        response.raise_for_status()
        return response.json().get("features", [])

    def pass_once(self, features, now=None, *, cancel=True):
        now = time.time() if now is None else now
        windows = self.windows.build(features)
        self.current = tuple(w for w in windows if w["t0"] >= now - LOOKBACK_S)
        cancelled = []
        if not windows or not cancel:
            return cancelled
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT id,payload FROM events WHERE mode='live' AND origin>? "
                "AND status IN ('located','candidate')",
                (now - LOOKBACK_S,),
            ).fetchall()
        if self.cwa:
            from .cwa_reports import REPORT_DELAY_S, matched_ids

            with self.store.connect() as db:
                reported = matched_ids(db, (row["id"] for row in rows))
        for row in rows:
            event = json.loads(row["payload"])
            if self.cwa:
                if row["id"] in reported:
                    continue
                magnitude = event.get("magnitude")
                if (
                    magnitude is not None
                    and magnitude >= CWA_FELT_MAGNITUDE
                    and now - event["origin"] < REPORT_DELAY_S
                ):
                    continue
            evidence = judge(event, windows)
            if evidence is None:
                continue
            saved = self.store.cancel_event(
                row["id"],
                reason="teleseismic-catalogue",
                text=describe(evidence),
                evidence=evidence,
                action="auto-cancel-catalogue",
            )
            if saved is not None:
                LOG.warning(
                    "取消事件 %s（%s）：%s", row["id"], event.get("place"), describe(evidence)
                )
                cancelled.append(row["id"])
        return cancelled

    async def run(self):
        while not self.stopping:
            try:
                features = await asyncio.to_thread(self.fetch)
                done = await asyncio.to_thread(
                    self.pass_once,
                    features,
                    cancel=self.settings.teleseismic_guard and not self.settings.candace_auto,
                )
                self.status = dict(state="ok", checked_at=time.time(), cancelled=len(done))
            except Exception as exc:  # keep polling; the catalogue is advisory
                self.status = dict(state="error", error=type(exc).__name__)
                LOG.warning("USGS 遠震目錄檢查失敗：%s: %s", type(exc).__name__, str(exc)[:180])
            await asyncio.sleep(POLL_S)
