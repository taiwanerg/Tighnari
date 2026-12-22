"""Poll CWA earthquake reports and match them to live events (CWA_REPORTS).

The CWA open-data lists E-A0015-001 (numbered felt reports) and E-A0016-001
(small-area felt reports) hold only their 16 latest reports each, so they are
copied into the cwa_reports table as they appear: the copy is the reference set
for later ML and depth calibration.

A report matches the live event within MATCH_SECONDS and MATCH_KM of it (the
2026-12-17 comparison matched 19 of 20 reports this way; the closest wrong
pairing was minutes away). The match is shown as "已匹配 CWA 報告"; it is not a
review decision and changes no event revision. TELESEISMIC_GUARD keeps events
with a matched report.

Not done, by measurement: flagging events no report matches. Between
2026-11-18 and 2026-12-17 both lists were complete (consecutive report numbers),
yet only 14 of the 60 located live events of ML >= 3.5 on and around Taiwan had a
report, so "unmatched" does not single out false events.

The authorization key is only read from the setting CWA_API_KEY. Request URLs
carry it, so errors are logged by type and HTTP status, never by message.
"""

import asyncio
import json
import logging
import math
import time
from datetime import datetime

import httpx

LOG = logging.getLogger(__name__)
API = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/"
DATASETS = {"E-A0015-001": "顯著有感地震報告", "E-A0016-001": "小區域有感地震報告"}
MATCH_SECONDS = 5.0
MATCH_KM = 30.0
# Reports were issued 2.4-9.3 min after origin (32 reports, 2026-09..12).
REPORT_DELAY_S = 720.0
REMATCH_S = 2 * 86400  # events are relocated for a while (live revisions, GDMS)
POLL_S = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS cwa_reports (
    key TEXT PRIMARY KEY, dataset TEXT NOT NULL, number INTEGER, origin REAL NOT NULL,
    lat REAL NOT NULL, lon REAL NOT NULL, depth_km REAL, magnitude REAL, place TEXT,
    url TEXT, issued REAL, fetched_at REAL NOT NULL, payload TEXT NOT NULL,
    event_id TEXT, dt_s REAL, distance_km REAL, matched_at REAL);
CREATE INDEX IF NOT EXISTS cwa_reports_origin ON cwa_reports(origin);
CREATE INDEX IF NOT EXISTS cwa_reports_event ON cwa_reports(event_id);
"""


def _km(a_lat, a_lon, b_lat, b_lon):
    return 111.19 * math.hypot(
        a_lat - b_lat, (a_lon - b_lon) * math.cos(math.radians((a_lat + b_lat) / 2))
    )


def _stamp(value):
    return datetime.fromisoformat(value).timestamp() if value else None


def parse(record, dataset):
    """One report row from an open-data record, or None when it lacks a hypocentre."""
    info = record.get("EarthquakeInfo") or {}
    epicenter = info.get("Epicenter") or {}
    lat, lon = epicenter.get("EpicenterLatitude"), epicenter.get("EpicenterLongitude")
    if info.get("OriginTime") is None or lat is None or lon is None:
        return None
    web = record.get("Web") or ""
    # Small-area reports all carry EarthquakeNo 115000; the page id is unique.
    key = web.rstrip("/").rsplit("/", 1)[-1] if web else f"{dataset}:{info['OriginTime']}"
    return dict(
        key=key,
        dataset=dataset,
        number=record.get("EarthquakeNo"),
        origin=_stamp(info["OriginTime"]),
        lat=float(lat),
        lon=float(lon),
        depth_km=info.get("FocalDepth"),
        magnitude=(info.get("EarthquakeMagnitude") or {}).get("MagnitudeValue"),
        place=epicenter.get("Location") or "",
        url=web,
        issued=_stamp(record.get("IssueTime")),
        payload=json.dumps(record, ensure_ascii=False, separators=(",", ":")),
    )


def ingest(store, reports, now=None):
    """Insert new reports; returns how many were new."""
    now = time.time() if now is None else now
    added = 0
    with store.connect() as db:
        for r in reports:
            cursor = db.execute(
                "INSERT OR IGNORE INTO cwa_reports(key,dataset,number,origin,lat,lon,depth_km,"
                "magnitude,place,url,issued,fetched_at,payload) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["key"],
                    r["dataset"],
                    r["number"],
                    r["origin"],
                    r["lat"],
                    r["lon"],
                    r["depth_km"],
                    r["magnitude"],
                    r["place"],
                    r["url"],
                    r["issued"],
                    now,
                    r["payload"],
                ),
            )
            added += cursor.rowcount
    return added


def match(store, now=None):
    """(Re)match recent reports to live events; returns the reports matched this pass."""
    now = time.time() if now is None else now
    changed = []
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        reports = db.execute(
            "SELECT key,origin,lat,lon,event_id FROM cwa_reports WHERE origin>?", (now - REMATCH_S,)
        ).fetchall()
        pairs = []
        for r in reports:
            rows = db.execute(
                "SELECT id,status,payload FROM events WHERE mode='live' AND abs(origin-?)<=? "
                "AND status IN ('located','candidate','cancelled')",
                (r["origin"], MATCH_SECONDS),
            ).fetchall()
            for row in rows:
                event = json.loads(row["payload"])
                review = event.get("review") or {}
                if review.get("deleted") or event.get("lat") is None:
                    continue
                distance = _km(r["lat"], r["lon"], event["lat"], event["lon"])
                if distance > MATCH_KM:
                    continue
                dt = event["origin"] - r["origin"]
                # A located event beats a candidate or a cancelled copy of the same quake.
                score = (row["status"] != "located", abs(dt) + distance / 6)
                pairs.append((score, r["key"], row["id"], r, row, dt, distance))
        # One report per event and one event per report: the closest pairs go first, so
        # two quakes seconds apart, or two copies of one quake, never share a report.
        # Reports matched before this pass's window keep their events.
        taken = {
            row[0]
            for row in db.execute("SELECT event_id FROM cwa_reports WHERE event_id IS NOT NULL")
        } - {r["event_id"] for r in reports}
        assigned = {}
        for _, key, event_id, r, row, dt, distance in sorted(pairs, key=lambda p: p[:3]):
            if key in assigned or event_id in taken:
                continue
            assigned[key] = (r, row, dt, distance)
            taken.add(event_id)
        for r in reports:
            if r["key"] not in assigned and r["event_id"] is not None:
                db.execute(
                    "UPDATE cwa_reports SET event_id=NULL,dt_s=NULL,distance_km=NULL,"
                    "matched_at=NULL WHERE key=?",
                    (r["key"],),
                )
        for r, row, dt, distance in assigned.values():
            if row["id"] == r["event_id"]:
                continue
            db.execute(
                "UPDATE cwa_reports SET event_id=?,dt_s=?,distance_km=?,matched_at=? WHERE key=?",
                (row["id"], round(dt, 2), round(distance, 1), now, r["key"]),
            )
            changed.append(dict(key=r["key"], event_id=row["id"], status=row["status"]))
    return changed


def matched_ids(db, event_ids):
    """The subset of event ids that a CWA report matches, inside the caller's connection."""
    ids = list(event_ids)
    if not ids:
        return set()
    marks = ",".join("?" * len(ids))
    return {
        row[0]
        for row in db.execute(
            f"SELECT DISTINCT event_id FROM cwa_reports WHERE event_id IN ({marks})", ids
        )
    }


def report_for(store, event_id):
    """Public view of the report matched to an event, or None."""
    from .twerg_dyfi import dyfi_for

    with store.connect() as db:
        row = db.execute(
            "SELECT key,dataset,number,origin,lat,lon,depth_km,magnitude,place,url,dt_s,distance_km "
            "FROM cwa_reports WHERE event_id=? ORDER BY dataset LIMIT 1",
            (event_id,),
        ).fetchone()
        dyfi = dyfi_for(db, row["key"]) if row is not None else None
    if row is None:
        return None
    out = dict(row)
    del out["key"]
    if dyfi is not None:
        out["dyfi"] = dyfi  # TWERG DYFI summary (services/twerg_dyfi.py)
    out["label"] = "已匹配 CWA 報告"
    out["dataset_name"] = DATASETS.get(row["dataset"], row["dataset"])
    if row["dataset"] != "E-A0015-001":
        out["number"] = None  # small-area reports share a placeholder number
    return out


class CwaReports:
    def __init__(self, settings, store):
        self.settings, self.store = settings, store
        self.stopping = False
        self.status = dict(state="idle")

    def fetch(self):
        self.complete = True
        reports = []
        for dataset in DATASETS:
            response = httpx.get(
                API + dataset,
                params=dict(Authorization=self.settings.cwa_api_key, format="JSON"),
                timeout=30,
                headers={"User-Agent": "tighnari-seisloc"},
            )
            if response.status_code != 200:
                raise RuntimeError(f"{dataset} HTTP {response.status_code}")
            records = ((response.json().get("records") or {}).get("Earthquake")) or []
            parsed = [parse(x, dataset) for x in records]
            if not parsed or None in parsed:
                self.complete = False
            reports.extend(r for r in parsed if r is not None)
        return reports

    def pass_once(self, reports, now=None):
        added = ingest(self.store, reports, now)
        changed = match(self.store, now)
        for item in changed:
            if item["status"] == "cancelled":
                LOG.warning(
                    "CWA 報告 %s 匹配到已取消的事件 %s，請檢查是否誤取消",
                    item["key"],
                    item["event_id"],
                )
        return added, changed

    async def run(self):
        while not self.stopping:
            try:
                started_at = time.time()
                reports = await asyncio.to_thread(self.fetch)
                added, changed = await asyncio.to_thread(self.pass_once, reports)
                self.status = dict(
                    state="ok",
                    complete=self.complete,
                    started_at=started_at,
                    checked_at=time.time(),
                    added=added,
                    matched=len(changed),
                )
            except Exception as exc:  # the request URL holds the key: never log the message
                detail = str(exc) if isinstance(exc, RuntimeError) else ""
                self.status = dict(state="error", error=type(exc).__name__)
                LOG.warning("CWA 地震報告檢查失敗：%s %s", type(exc).__name__, detail)
            await asyncio.sleep(POLL_S)
