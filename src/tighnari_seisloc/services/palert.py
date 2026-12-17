"""Post-event P-Alert intensity records, kept apart from location revisions.

One record per event lives in ``runtime/palert/events/<id>.json``. It is computed once
the shaking window has passed and recomputed while the frames are still buffered if a
later revision moves the hypocentre; it survives the 30-day detail compaction.
"""

import asyncio
import json
import logging
import math
import threading
import time
import uuid
from pathlib import Path

from ..acquisition.palert import PAlertRecorder, StationCatalog
from ..logging_utils import RepeatedLog
from ..processing import intensity

LOG = logging.getLogger(__name__)
POLL_S = 15
# Give up waiting for frames this long after the latest window end.
GIVE_UP_S = 300
RELOCATION_KM = 10.0


def safe_event_id(eid):
    try:
        return str(uuid.UUID(str(eid))) == str(eid).lower()
    except ValueError:
        return False


def record_path(root, eid):
    if not safe_event_id(eid):
        return None
    return Path(root) / "runtime/palert/events" / f"{str(eid).lower()}.json"


def raw_record(root, eid):
    """The record as computed, before any manual station exclusions."""
    path = record_path(root, eid)
    if path is None or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def exclusions_path(root, eid):
    if not safe_event_id(eid):
        return None
    return Path(root) / "runtime/palert/exclusions" / f"{str(eid).lower()}.json"


def load_exclusions(root, eid):
    """Stations an operator marked as not used: ``{"stations": {id: {...}}, "updated_at": t}``.

    Kept apart from the computed record so a recomputation keeps them."""
    path = exclusions_path(root, eid)
    empty = dict(stations={}, updated_at=None)
    if path is None or not path.is_file():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        LOG.warning("P-Alert 人工排除測站檔無法讀取：%s", path.name)
        return empty
    if not isinstance(data, dict) or not isinstance(data.get("stations"), dict):
        return empty
    return dict(stations=data["stations"], updated_at=data.get("updated_at"))


_exclusion_lock = threading.Lock()


def set_excluded(root, eid, station_id, excluded, reason="", now=None):
    """Mark one station of an event as excluded (or used again). Returns the new state."""
    path = exclusions_path(root, eid)
    if path is None:
        raise ValueError("invalid event id")
    now = time.time() if now is None else now
    with _exclusion_lock:
        data = load_exclusions(root, eid)
        stations = dict(data["stations"])
        if excluded:
            stations[station_id] = dict(reason=reason, excluded_at=now)
        else:
            stations.pop(station_id, None)
        state = dict(stations=stations, updated_at=now)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not stations:
            path.unlink(missing_ok=True)
            return dict(stations={}, updated_at=now)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    return state


def apply_exclusions(record, exclusions):
    """The public record with excluded stations removed, or None if too few stay felt."""
    if not record:
        return None
    excluded = exclusions.get("stations") or {}
    if not excluded:
        return record
    result = intensity.without_stations(record, excluded)
    if result is None:
        return None
    listed = {row["id"] for row in record.get("stations", []) + record.get("quiet_stations", [])}
    result["manual_exclusions"] = dict(
        count=len(listed & set(excluded)), updated_at=exclusions.get("updated_at")
    )
    return result


def load_record(root, eid):
    """The record as published: computed, minus stations an operator excluded."""
    record = raw_record(root, eid)
    if record is None:
        return None
    return apply_exclusions(record, load_exclusions(root, eid))


def record_stamp(root, eid):
    """Changes whenever the published record may change; None without a record."""
    stamps = []
    for path in (record_path(root, eid), exclusions_path(root, eid)):
        try:
            stamps.append(path.stat().st_mtime_ns)
        except (AttributeError, OSError):
            stamps.append(None)
    return None if stamps[0] is None else tuple(stamps)


def sequence_signature(others):
    """Neighbouring events as cut into the record; a change re-runs the computation."""

    def rounded(value, digits):
        return round(value, digits) if isinstance(value, (int, float)) else None

    return sorted(
        [
            str(o.get("id")),
            rounded(o["origin"], 0),
            rounded(o["lat"], 1),
            rounded(o["lon"], 1),
            rounded(o.get("magnitude"), 1),
        ]
        for o in others
    )


def basis(event, others=()):
    return dict(
        revision=event.get("revision"),
        origin=event["origin"],
        lat=event["lat"],
        lon=event["lon"],
        depth_km=event.get("depth_km"),
        magnitude=event.get("magnitude"),
        sequence=sequence_signature(others),
    )


def moved(old, event, others=()):
    if not old:
        return True
    if old.get("sequence", []) != sequence_signature(others):
        return True  # A foreshock or aftershock was located (or relocated) since.
    shift = intensity.distance_km(old["lat"], old["lon"], event["lat"], event["lon"])
    depth = abs((old.get("depth_km") or 0) - (event.get("depth_km") or 0))
    return shift > RELOCATION_KM or depth > RELOCATION_KM or abs(old["origin"] - event["origin"]) > 3


class PAlertIntensity:
    def __init__(self, settings, store):
        self.settings, self.store = settings, store
        self.recorder = PAlertRecorder(settings.palert_url)
        self.catalog = StationCatalog(settings.root / "runtime/palert/stations.json")
        self.done = {}  # event id → basis the stored (or absent) record was computed from
        self.stopping = False
        self.messages = RepeatedLog(LOG)

    @property
    def status(self):
        return dict(self.recorder.status)

    def candidates(self, now):
        """Located live events that may still overlap buffered frames, oldest first.

        Earlier events up to OVERLAP_SEARCH_S before the buffer are included so a
        sequence's first event can still be cut out of the next one.
        """
        horizon = now - self.recorder.buffer_s + intensity.NOISE_WINDOW_S
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT payload FROM events WHERE mode='live' AND status='located' AND origin>?"
                " ORDER BY origin",
                (horizon - intensity.OVERLAP_SEARCH_S,),
            ).fetchall()
        for row in rows:
            event = json.loads(row[0])
            if event.get("summary_only") or not all(
                isinstance(event.get(k), (int, float)) and math.isfinite(event[k])
                for k in ("origin", "lat", "lon")
            ):
                continue
            yield event

    def process(self, now=None):
        now = time.time() if now is None else now
        stations = None
        events = list(self.candidates(now))
        horizon = now - self.recorder.buffer_s + intensity.NOISE_WINDOW_S
        for event in events:
            if self.stopping:
                return
            if event["origin"] <= horizon:
                continue  # Only a neighbour of buffered events.
            others = intensity.overlapping(event, events)
            eid = event["id"]
            if eid not in self.done:
                stored = raw_record(self.settings.root, eid)
                if stored:
                    self.done[eid] = stored.get("basis")
            if eid in self.done and not moved(self.done[eid], event, others):
                continue
            stations = stations if stations is not None else self.catalog.get()
            if not stations:
                return
            start, end = intensity.event_span(event, stations)
            data_time = self.recorder.last_time or 0
            if data_time < end and now < end + GIVE_UP_S:
                continue  # Shaking may still be arriving; wait for the frames.
            self.compute(event, stations, start, end, now, others)

    def compute(self, event, stations, start, end, now, others=()):
        eid = event["id"]
        times, ids, values = self.recorder.window(start, end)
        record = intensity.compute(event, stations, times, ids, values, others)
        path = record_path(self.settings.root, eid)
        self.done[eid] = basis(event, others)
        if path is None:
            return None
        if record is None and intensity.coverage(event, stations, times) < intensity.MIN_COVERAGE:
            # Missing frames (outage, restart) say nothing; keep any earlier record.
            return None
        if record is None:
            if path.exists():
                path.unlink()
                LOG.info("P-Alert 震度紀錄依新定位移除：%s", event.get("place"))
            return None
        record.update(
            version=1,
            source="P-Alert (ASIOS)",
            event_id=eid,
            revision=event.get("revision"),
            computed_at=now,
            basis=basis(event, others),
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(record, ensure_ascii=False, allow_nan=False), encoding="utf-8"
        )
        temporary.replace(path)
        LOG.info(
            "P-Alert 震度 %s：最大 %s 級（%.1f gal，%s）· %d 站有感",
            event.get("place"),
            record["max_intensity"],
            record["max_pga_gal"],
            record["max_station"]["name"],
            record["felt_count"],
        )
        return record

    async def run(self):
        self.recorder.start()
        try:
            while not self.stopping:
                try:
                    await asyncio.to_thread(self.process)
                except Exception as exc:
                    self.messages.warning(
                        ("process", type(exc).__name__),
                        "P-Alert 震度計算失敗：%s",
                        type(exc).__name__,
                        exc_info=True,
                    )
                await asyncio.sleep(POLL_S)
        finally:
            self.recorder.terminate()
