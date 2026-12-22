"""Keep TWERG DYFI felt-report summaries for CWA reports (TWERG_DYFI).

TWERG DYFI gathers public felt reports under the CWA report they belong to.
For every report in cwa_reports this fetches the DYFI summary at fixed delays
after origin and keeps the last copy as the final snapshot, for later ML and
intensity calibration. The event page shows a one-line summary next to the
matched CWA report.

TWERG numbers reports as twerg.org/reports does (eq.InternalEqNo || eq.EarthquakeNo):
numbered felt reports (E-A0015-001) by their EarthquakeNo, small-area reports
(E-A0016-001, which all carry EarthquakeNo 115000) as "s_" plus the Taipei
origin time YYYYMMDDHHMMSS.

Reports come in slowly and TWERG recalibrates its town CDI some 30-45 minutes
after origin (checked 2026-12-20), so one fetch is not enough.
"""

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx

LOG = logging.getLogger(__name__)
API = "https://www.twerg.org/api/dyfi-reports"
PAGE = "https://www.twerg.org/reports"
TAIPEI = timezone(timedelta(hours=8))
# Fetch 30 min, 2 h, 24 h and 72 h after origin; the 72 h copy is final.
STAGES_S = (1800, 7200, 86400, 259200)
GRACE_S = 86400  # a service down over the last stage still catches up within a day
POLL_S = 300
GRADES = ("0", "1", "2", "3", "4", "5-", "5+", "6-", "6+", "7")

SCHEMA = """
CREATE TABLE IF NOT EXISTS twerg_dyfi (
    eq_no TEXT PRIMARY KEY, report_key TEXT NOT NULL, origin REAL NOT NULL, stage INTEGER,
    fetched_at REAL, total INTEGER, felt INTEGER, not_felt INTEGER, towns INTEGER,
    max_grade TEXT, calibrated_at TEXT, payload TEXT);
CREATE INDEX IF NOT EXISTS twerg_dyfi_report ON twerg_dyfi(report_key);
"""


def eq_no(report):
    """TWERG's id for a cwa_reports row (needs dataset, number, origin)."""
    if report["dataset"] == "E-A0015-001" and report["number"]:
        return str(report["number"])
    return "s_" + datetime.fromtimestamp(round(report["origin"]), TAIPEI).strftime("%Y%m%d%H%M%S")


def stage_at(origin, now):
    """Index of the latest stage whose time has come, or None before the first."""
    passed = [i for i, delay in enumerate(STAGES_S) if origin + delay <= now]
    return passed[-1] if passed else None


def due(store, now=None):
    """Reports whose latest stage has not been fetched yet, as (report, stage) pairs.

    Only the latest stage is fetched: after a restart, missed earlier stages are skipped.
    """
    now = time.time() if now is None else now
    with store.connect() as db:
        rows = db.execute(
            "SELECT r.key,r.dataset,r.number,r.origin,max(d.stage) AS stage FROM cwa_reports r "
            "LEFT JOIN twerg_dyfi d ON d.report_key=r.key WHERE r.origin>? AND r.origin<=? "
            "GROUP BY r.key ORDER BY r.origin",
            (now - STAGES_S[-1] - GRACE_S, now - STAGES_S[0]),
        ).fetchall()
    out = []
    for row in rows:
        stage = stage_at(row["origin"], now)
        if stage is not None and (row["stage"] is None or row["stage"] < stage):
            out.append((dict(row), stage))
    return out


def summarize(data):
    """Counts and the largest felt grade among towns not marked suspect."""
    meta = data.get("meta") or {}
    towns = data.get("townCDI") or []
    grades = [
        GRADES.index(str(t.get("grade")))
        for t in towns
        if not t.get("isSuspect") and not t.get("allNotFelt") and str(t.get("grade")) in GRADES
    ]
    return dict(
        total=int(meta.get("totalReports") or 0),
        felt=int(meta.get("feltReports") or 0),
        not_felt=int(meta.get("notFeltReports") or 0),
        towns=int(meta.get("townCount") or len(towns)),
        max_grade=GRADES[max(grades)] if grades else None,
        calibrated_at=meta.get("calibratedAt"),
    )


def upsert(store, report, data, stage, now=None):
    now = time.time() if now is None else now
    s = summarize(data)
    with store.connect() as db:
        db.execute(
            "INSERT INTO twerg_dyfi(eq_no,report_key,origin,stage,fetched_at,total,felt,not_felt,"
            "towns,max_grade,calibrated_at,payload) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(eq_no) DO UPDATE SET report_key=excluded.report_key,stage=excluded.stage,"
            "fetched_at=excluded.fetched_at,total=excluded.total,felt=excluded.felt,"
            "not_felt=excluded.not_felt,towns=excluded.towns,max_grade=excluded.max_grade,"
            "calibrated_at=excluded.calibrated_at,payload=excluded.payload",
            (eq_no(report), report["key"], report["origin"], stage, now, s["total"], s["felt"],
             s["not_felt"], s["towns"], s["max_grade"], s["calibrated_at"],
             json.dumps(data, ensure_ascii=False, separators=(",", ":"))),
        )


def dyfi_for(db, report_key):
    """Public summary for a CWA report, inside the caller's connection; None without reports."""
    row = db.execute(
        "SELECT eq_no,total,felt,towns,max_grade FROM twerg_dyfi WHERE report_key=? "
        "ORDER BY stage DESC LIMIT 1",
        (report_key,),
    ).fetchone()
    if row is None or not row["total"]:
        return None
    return {**dict(row), "url": PAGE}


class TwergDyfi:
    def __init__(self, settings, store):
        self.settings, self.store = settings, store
        self.stopping = False
        self.status = dict(state="idle")

    def fetch(self, number):
        response = httpx.get(
            API, params=dict(eq_no=number), timeout=20, headers={"User-Agent": "tighnari-seisloc"}
        )
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        return response.json()

    def pass_once(self, now=None):
        """Fetch every due report; returns (fetched, failed)."""
        fetched = failed = 0
        for report, stage in due(self.store, now):
            number = eq_no(report)
            try:
                data = self.fetch(number)
            except Exception as exc:
                failed += 1
                LOG.warning("TWERG DYFI %s 抓取失敗：%s %s", number, type(exc).__name__, exc)
                continue
            upsert(self.store, report, data, stage, now)
            fetched += 1
        return fetched, failed

    async def run(self):
        while not self.stopping:
            try:
                fetched, failed = await asyncio.to_thread(self.pass_once)
                self.status = dict(
                    state="ok" if not failed else "error",
                    checked_at=time.time(), fetched=fetched, failed=failed,
                )
            except Exception as exc:
                self.status = dict(state="error", error=type(exc).__name__)
                LOG.warning("TWERG DYFI 檢查失敗：%s %s", type(exc).__name__, exc)
            await asyncio.sleep(POLL_S)
