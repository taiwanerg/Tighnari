"""P-Alert (ASIOS) station metadata and the 1 Hz real-time PGA WebSocket.

The stream has no history, so a recorder keeps the recent frames in memory and the
intensity service reads event windows from it afterwards.
"""

from collections import deque
from datetime import datetime
import json
import logging
import math
import ssl
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

from ..logging_utils import RepeatedLog

LOG = logging.getLogger(__name__)

GRAPHQL_URL = "https://palert.earth.sinica.edu.tw/graphql/"
ORIGIN_URL = "https://palert.earth.sinica.edu.tw"
# onlineAll covers every station in the stream; onlineDot1 lists only about a third.
STATION_FILTER = "onlineAll"
GRAPHQL_QUERY = "query($f:staList_filter_choices){stationList(staFilter:$f){staInfos}}"
STATION_REFRESH_S = 86400
BUFFER_S = 1800
DATA_TIMEOUT_S = 45
RECONNECT_S = 30


def parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _payload():
    return {"query": GRAPHQL_QUERY, "variables": {"f": STATION_FILTER}}


def _headers():
    return {"content-type": "application/json", "referer": ORIGIN_URL + "/realtime"}


def _fetch_httpx(tls12=False):
    import httpx

    verify = True
    if tls12:
        verify = ssl.create_default_context()
        verify.maximum_version = ssl.TLSVersion.TLSv1_2
    response = httpx.post(GRAPHQL_URL, json=_payload(), headers=_headers(), timeout=15, verify=verify)
    response.raise_for_status()
    return response.json()["data"]["stationList"]["staInfos"]


def _fetch_curl():
    """System curl uses the OS TLS stack, which the ASIOS server has accepted when Python's has not."""
    command = ["curl", "--silent", "--show-error", "--fail", "--location", "--max-time", "20"]
    for key, value in _headers().items():
        command += ["--header", f"{key}: {value}"]
    command += ["--data-binary", json.dumps(_payload()), GRAPHQL_URL]
    result = subprocess.run(command, capture_output=True, check=True, text=True, timeout=30)
    return json.loads(result.stdout)["data"]["stationList"]["staInfos"]


def fetch_station_infos():
    errors = []
    for attempt in (lambda: _fetch_httpx(), lambda: _fetch_httpx(tls12=True), _fetch_curl):
        try:
            infos = attempt()
            if isinstance(infos, list) and infos:
                return infos
            errors.append("empty station list")
        except Exception as exc:  # network, TLS or a missing curl: try the next way
            errors.append(type(exc).__name__)
    raise ConnectionError("P-Alert 測站清單無法取得：" + "、".join(errors))


def administrative(lat, lon):
    """(county, town) by official town polygons, or the nearest town within ~3 km."""
    from shapely.geometry import Point

    from ..processing.geography import boundaries

    features, geom, tree = boundaries()
    point = Point(lon, lat)
    for i in tree.query(point):
        if geom[i].covers(point):
            props = features[i]["properties"]
            return props["COUNTYNAME"], props["TOWNNAME"]
    nearest = int(tree.nearest(point))
    if geom[nearest].distance(point) * 111 <= 3:
        props = features[nearest]["properties"]
        return props["COUNTYNAME"], props["TOWNNAME"]
    return None, None


def station_table(infos):
    stations = {}
    for info in infos:
        sid = str(info.get("station") or "")
        try:
            lat, lon = float(info["lat"]), float(info["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not sid or not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        county, town = administrative(lat, lon)
        stations[sid] = dict(
            id=sid,
            name=str(info.get("locname") or sid),
            lat=lat,
            lon=lon,
            county=county,
            town=town,
            floor=info.get("floor"),
        )
    return stations


class StationCatalog:
    """Station metadata refreshed daily, with an on-disk copy for restarts and outages."""

    def __init__(self, cache):
        self.cache = Path(cache)
        self.stations = {}
        self.loaded_at = 0.0
        self.lock = threading.Lock()
        self.messages = RepeatedLog(LOG)

    def get(self):
        with self.lock:
            if self.stations and time.time() - self.loaded_at < STATION_REFRESH_S:
                return self.stations
            try:
                infos = fetch_station_infos()
                stations = station_table(infos)
                self.cache.parent.mkdir(parents=True, exist_ok=True)
                temporary = self.cache.with_suffix(".tmp")
                temporary.write_text(json.dumps(stations, ensure_ascii=False), encoding="utf-8")
                temporary.replace(self.cache)
                self.stations, self.loaded_at = stations, time.time()
                self.messages.recovered("P-Alert 測站清單已恢復更新")
            except Exception as exc:
                self.messages.warning(("stations", type(exc).__name__), "%s", exc)
                if not self.stations and self.cache.is_file():
                    self.stations = json.loads(self.cache.read_text(encoding="utf-8"))
                # Retry in an hour rather than on every event.
                self.loaded_at = time.time() - STATION_REFRESH_S + 3600
            return self.stations


class PAlertRecorder:
    """Background WebSocket receiver keeping ``BUFFER_S`` seconds of PGA frames."""

    def __init__(self, url, buffer_s=BUFFER_S):
        # The stream address is private: it comes from TIGHNARI_PALERT_URL and is never logged.
        self.url, self.buffer_s = url, buffer_s
        self.columns = {}
        self.frames = deque()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = None
        self.last_time = None
        self.messages = RepeatedLog(LOG)
        self.status = dict(state="連線中", count=0, updated=None)

    def add(self, timestamp, values):
        """Store one frame; older or repeated frames are ignored. Returns True if kept."""
        if timestamp is None or not isinstance(values, dict):
            return False
        with self.lock:
            if self.last_time is not None and timestamp <= self.last_time:
                return False
            for sid in values:
                if sid not in self.columns:
                    self.columns[sid] = len(self.columns)
            row = np.full(len(self.columns), np.nan, dtype=np.float32)
            count = 0
            for sid, value in values.items():
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    continue
                if value > 0 and math.isfinite(value):
                    row[self.columns[sid]] = value
                    count += 1
            self.frames.append((timestamp, row))
            self.last_time = timestamp
            while self.frames and self.frames[0][0] < timestamp - self.buffer_s:
                self.frames.popleft()
            now = time.time()
            self.status = dict(
                state="接收即時 PGA",
                count=count,
                updated=now,
                data_time=timestamp,
                delay_s=max(0.0, now - timestamp),
            )
        return True

    def window(self, start, end):
        """(times, station ids, PGA matrix in gal) for frames in [start, end]."""
        with self.lock:
            frames = [(t, row) for t, row in self.frames if start <= t <= end]
            ids = list(self.columns)
        matrix = np.full((len(frames), len(ids)), np.nan, dtype=float)
        for i, (_, row) in enumerate(frames):
            matrix[i, : len(row)] = row
        return np.array([t for t, _ in frames], dtype=float), ids, matrix

    def handle(self, raw):
        try:
            payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            realtime = payload.get("data", {}).get("realtimePGA", {})
        except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        return self.add(parse_time(realtime.get("timestamp")), realtime.get("dataVals"))

    def receive(self):
        from websockets.sync.client import connect

        with connect(self.url, origin=ORIGIN_URL, open_timeout=15, close_timeout=5) as socket:
            self.messages.recovered("P-Alert WebSocket 已恢復接收")
            while not self.stop.is_set():
                self.handle(socket.recv(timeout=DATA_TIMEOUT_S))

    def run(self):
        while not self.stop.is_set():
            try:
                self.receive()
            except Exception as exc:
                if self.stop.is_set():
                    break
                self.status = dict(self.status, state="串流重連中")
                self.messages.warning(
                    ("websocket", type(exc).__name__),
                    "P-Alert WebSocket 中斷：%s；%d 秒後重連",
                    type(exc).__name__,
                    RECONNECT_S,
                )
            self.stop.wait(RECONNECT_S)

    def start(self):
        self.thread = threading.Thread(target=self.run, name="palert-recorder", daemon=True)
        self.thread.start()

    def terminate(self):
        self.stop.set()
