"""Hoshi station overview: which stations feed Tighnari and how their picks fare.

Lists the live SeedLink channels and every station of recent events, each with its
pick record in those events (used/rejected, residuals, SNR) and the exclusion rules that
currently hide it. Excluded stations vanish from new events, so they are listed from the
rules themselves too.
"""

import json
from statistics import median

from ..processing import exclusions

RECENT_EVENTS = 40


def _live_channels(monitor):
    """(provider, NET.STA.LOC.FAM) of every channel a SeedLink receiver currently holds."""
    found = {}
    for receiver in getattr(monitor, "receivers", []) if monitor else []:
        with receiver.lock:
            stats = [trace.stats for trace in receiver.stream]
        for s in stats:
            found.setdefault(
                f"{s.network}.{s.station}.{s.location}.{s.channel[:2]}", receiver.provider
            )
    return found


def overview(store, monitor, limit=RECENT_EVENTS):
    with store.connect() as db:
        rows = db.execute(
            "SELECT origin,json_extract(payload,'$.stations'),json_extract(payload,'$.residuals')"
            " FROM events WHERE coalesce(json_extract(payload,'$.review.deleted'),0)=0"
            " AND coalesce(json_extract(payload,'$.review.error'),0)=0"
            " AND coalesce(json_extract(payload,'$.summary_only'),0)=0"
            " ORDER BY origin DESC LIMIT ?",
            (limit,),
        ).fetchall()
    stations = {}

    def entry(sid):
        return stations.setdefault(
            sid,
            dict(
                id=sid,
                provider="",
                lat=None,
                lon=None,
                live=False,
                events=0,
                picked=0,
                used=0,
                rejected=0,
                residuals=[],
                snr=[],
                last_origin=None,
            ),
        )

    for origin, station_json, residual_json in rows:
        for s in json.loads(station_json or "[]"):
            row = entry(s["id"])
            row["events"] += 1
            row["provider"] = row["provider"] or s.get("source", "")
            if row["lat"] is None:
                row["lat"], row["lon"] = s.get("lat"), s.get("lon")
            row["last_origin"] = max(row["last_origin"] or 0, origin)
        picked = set()
        for p in json.loads(residual_json or "[]"):
            row = entry(p["id"])
            if p.get("phase") == "P":
                picked.add(p["id"])
            row["used" if p.get("used") else "rejected"] += 1
            if p.get("used") and isinstance(p.get("residual_s"), (int, float)):
                row["residuals"].append(abs(p["residual_s"]))
            if isinstance(p.get("snr"), (int, float)):
                row["snr"].append(p["snr"])
        for sid in picked:
            stations[sid]["picked"] += 1
    for sid, provider in _live_channels(monitor).items():
        row = entry(sid)
        row["live"], row["provider"] = True, row["provider"] or provider
    if monitor:
        for record in list(getattr(monitor, "records", [])):
            row = stations.get(record.id)
            if row and row["lat"] is None:
                row["lat"], row["lon"] = record.lat, record.lon
    admin = [(e["rule"], exclusions.parse(e["rule"])[0]) for e in exclusions.admin_entries()]
    result = []
    for row in stations.values():
        residuals, snr = row.pop("residuals"), row.pop("snr")
        row["median_abs_residual_s"] = round(median(residuals), 2) if residuals else None
        row["median_snr"] = round(median(snr), 1) if snr else None
        row["excluded"] = sorted(exclusions.excluded_components(row["id"]))
        # Hoshi rules hiding this station, so it can be restored from its own row.
        row["admin_rules"] = [
            rule for rule, parsed in admin if exclusions.excluded_components(row["id"], parsed)
        ]
        result.append(row)
    result.sort(key=lambda r: (not r["live"], -r["events"], r["id"]))
    env = [f"{n}.{s}.{loc}.{f}{c or ''}" for n, s, loc, f, c in exclusions.env_rules()]
    return dict(
        stations=result,
        env_rules=env,
        admin_rules=exclusions.admin_entries(),
        history=exclusions.history(),
        recent_events=len(rows),
    )
