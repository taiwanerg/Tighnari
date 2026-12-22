"""Candace: persist distant detections and recheck live events after catalogues catch up."""

import json
import time

from ..processing.candace import nearby, compare
from ..processing.wavefront import wadati_pairs
from . import cwa_reports, teleseismic_guard
from .review import review_of, visible_sql


def fresh(status, now, period):
    return status.get("state") == "ok" and 0 <= now - status.get("checked_at", 0) <= period + 60


def decide(db, event, evidence, guard, cwa, now):
    # All reads and the final write use one transaction, including the latest revision.
    eid = event["id"]
    review = review_of(event)
    if review["status"] == "confirmed" or review["deleted"] or review["error"]:
        return "protected"
    if db.execute(
        "SELECT 1 FROM cwa_reports WHERE event_id=? OR origin BETWEEN ? AND ?",
        (
            eid,
            event["origin"] - cwa_reports.MATCH_SECONDS,
            event["origin"] + cwa_reports.MATCH_SECONDS,
        ),
    ).fetchone():
        return "cwa"
    if not evidence["consistent"]:
        return "local" if evidence.get("local_pairs") else "unrelated"
    if any(
        wadati_pairs(
            [
                dict(p, id=".".join(p["id"].split(".")[:2]))
                for p in json.loads(row[0] or "[]")
                if p.get("used")
            ],
            row[1],
        )
        for row in db.execute(
            "SELECT json_extract(payload,'$.residuals'),json_extract(payload,'$.origin') FROM revisions WHERE event_id=?",
            (eid,),
        )
    ):
        return "local"
    if not evidence["catalogue_id"] or not fresh(guard.status, now, teleseismic_guard.POLL_S):
        return "await_usgs"
    matched = [w for w in guard.current if w["id"] == evidence["catalogue_id"]]
    if len(matched) != 1 or abs(matched[0]["p_time"] - evidence["source"]["p_time"]) > 40:
        return "catalogue_mismatch"
    if not fresh(cwa.status, now, cwa_reports.POLL_S) or cwa.status.get("complete") is not True:
        return "await_cwa"
    if cwa.status.get("started_at", 0) < event["origin"] + cwa_reports.REPORT_DELAY_S:
        return "await_report"
    return "cancel"


def process(store, scan, guard, cwa, now=None):
    if not store.candace_auto:
        return None
    now = time.time() if now is None else now
    counts = {}
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS candace_sources(
            id INTEGER PRIMARY KEY AUTOINCREMENT, first_seen REAL, last_seen REAL, origin REAL, source TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS candace_checks(
            source_id INTEGER, event_id TEXT, updated REAL, decision TEXT, evidence TEXT,
            PRIMARY KEY(source_id,event_id))""")
        db.execute("DELETE FROM candace_checks WHERE updated<?", (now - 30 * 86400,))
        db.execute("DELETE FROM candace_sources WHERE first_seen<?", (now - 30 * 86400,))
        for source in scan.get("sources", []) or ([scan["source"]] if scan.get("source") else []):
            prior = next(
                (
                    r
                    for r in db.execute(
                        "SELECT * FROM candace_sources WHERE origin BETWEEN ? AND ?",
                        (source["origin"] - 35, source["origin"] + 35),
                    )
                    if nearby(source, json.loads(r["source"]), r["origin"])
                ),
                None,
            )
            payload = json.dumps(source, allow_nan=False)
            if prior is None:
                db.execute(
                    "INSERT INTO candace_sources(first_seen,last_seen,origin,source) VALUES(?,?,?,?)",
                    (now, now, source["origin"], payload),
                )
            elif len(source["stations"]) >= len(json.loads(prior["source"])["stations"]):
                db.execute(
                    "UPDATE candace_sources SET last_seen=?,origin=?,source=? WHERE id=?",
                    (now, source["origin"], payload, prior["id"]),
                )
        sources = db.execute(
            "SELECT * FROM candace_sources WHERE first_seen>=?", (now - 3600,)
        ).fetchall()
        for row in sources:
            source = json.loads(row["source"])
            tp = source["p_time"]
            events = db.execute(
                "SELECT payload FROM events WHERE mode='live' AND status='located' AND origin BETWEEN ? AND ? AND "
                + visible_sql(),
                (tp - 120, tp + 40),
            ).fetchall()
            for item in events:
                event = json.loads(item["payload"])
                if event.get("summary_only"):
                    continue
                evidence = compare(event, source, guard.current)
                if not evidence:
                    continue
                eid = event["id"]
                decision = decide(db, event, evidence, guard, cwa, now)
                counts[decision] = counts.get(decision, 0) + 1
                evidence.update(
                    revision=event["revision"],
                    cwa_checked=cwa.status.get("checked_at"),
                    usgs_checked=guard.status.get("checked_at"),
                )
                db.execute(
                    "INSERT OR REPLACE INTO candace_checks VALUES(?,?,?,?,?)",
                    (row["id"], eid, now, decision, json.dumps(evidence, allow_nan=False)),
                )
                if decision == "cancel":
                    store._write_cancellation(
                        db,
                        eid,
                        event,
                        reason="candace",
                        text="Candace 遠站定位、USGS 目錄與台灣平面波吻合，缺乏本地 S−P，未配對氣象署報告",
                        evidence=evidence,
                        action="auto-cancel-candace",
                    )
        daily = dict(
            db.execute(
                "SELECT decision,count(DISTINCT event_id) FROM candace_checks WHERE updated>=? GROUP BY decision",
                (now - 86400,),
            )
        )
        daily["late_cwa"] = db.execute(
            """SELECT count(DISTINCT c.event_id) FROM candace_checks c
            JOIN cwa_reports r ON r.event_id=c.event_id WHERE c.decision='cancel' AND c.updated>=?""",
            (now - 86400,),
        ).fetchone()[0]
    return dict(
        active_sources=len(sources),
        decisions=counts,
        last_24h=daily,
        feeds_ready=fresh(guard.status, now, teleseismic_guard.POLL_S)
        and fresh(cwa.status, now, cwa_reports.POLL_S)
        and bool(cwa.status.get("complete")),
    )
