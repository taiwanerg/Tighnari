"""Short, orientation-verified P windows and direct, non-recursive family constraints."""

from collections import defaultdict
import math
import sqlite3
from pathlib import Path

import numpy as np
from scipy.signal import butter, sosfilt

from .focal import at_depth, tensor
from .cmt import kagan
from .focal_posterior import posterior, site, unique, radiation

RATE = 40
MIN_CC = 0.85


def features(z, rate):
    """Resample a five second velocity trace starting three seconds before the P pick."""
    z = np.asarray(z, float)
    if rate < 20 or len(z) < round(5 * rate) or not np.isfinite(z).all():
        return None
    y = sosfilt(butter(3, (1, 6), fs=rate, btype="bandpass", output="sos"), z - z[0])
    trace = np.interp(np.arange(5 * RATE) / RATE, np.arange(len(z)) / rate, y)
    noise = np.std(trace[RATE : 2 * RATE])
    signal = trace[3 * RATE : 4 * RATE]
    if not noise > 0 or np.std(signal) < 3 * noise:
        return None
    window = trace[3 * RATE - 12 : 4 * RATE + 8]
    return (window / np.linalg.norm(window)).astype("<f4")


def measure_vertical(record, pt, st):
    """Vertical S/P proxy for calibration only. Never substitute it for vector S/P."""
    if (
        record.clipped
        or record.rate < 20
        or st - pt < 4
        or not all(
            record.metadata.get(k) for k in ("response_corrected", "vertical_orientation_verified")
        )
    ):
        return None
    rate = record.rate
    i = round((pt - record.start - 4) * rate)
    j = round((st - record.start + 2) * rate)
    if i < 0 or j > len(record.velocity):
        return None
    z = record.velocity[i:j, 0]
    if not np.isfinite(z).all():
        return None
    x = abs(sosfilt(butter(3, (1, 6), fs=rate, btype="bandpass", output="sos"), z - z[0]))

    def peak(a, b):
        return float(x[round(rate * a) : round(rate * b)].max())

    t = st - pt + 4
    p, s = peak(4, 5.5), peak(t, t + 1.9)
    noise = max(peak(1, 3), 1e-15)
    if p <= 4 * noise or s <= 3 * max(noise, peak(t - 1.5, t - 0.25)):
        return None
    return float(np.log10(s / p))


def extract(event, records, focal):
    rows = {}
    picks = defaultdict(dict)
    for p in event.get("residuals") or []:
        if p.get("used") and not p.get("method", "").startswith("adaptive"):
            picks[p.get("source_id") or p["id"]][p["phase"]] = p["time"]
    signs = {}
    for r in focal.get("observations", []):
        signs[r["id"]] = r["polarity"]
        if r.get("time") is not None:
            picks[r["id"]]["P"] = r["time"]
    for rec in records:
        times = picks.get(rec.id, {})
        if (
            "P" not in times
            or rec.clipped
            or not all(
                rec.metadata.get(k) for k in ("response_corrected", "vertical_orientation_verified")
            )
        ):
            continue
        i = round((times["P"] - rec.start - 3) * rec.rate)
        if i < 0:
            continue
        vector = features(rec.velocity[i : i + round(5 * rec.rate), 0], rec.rate)
        if vector is not None:
            rows[rec.id] = dict(
                id=rec.id,
                lat=rec.lat,
                lon=rec.lon,
                polarity=signs.get(rec.id),
                vector=vector,
                log_zsp=measure_vertical(rec, times["P"], times["S"]) if "S" in times else None,
            )
    return rows


def correlate(a, b):
    """Signed normalized coefficient, rejecting ambiguous positive/negative lag peaks."""
    a = np.asarray(a, float)[5:-5]
    a = a - a.mean()
    b = np.lib.stride_tricks.sliding_window_view(np.asarray(b, float), len(a))
    b = b - b.mean(axis=1)[:, None]
    cc = (b @ a) / np.maximum(np.linalg.norm(b, axis=1) * np.linalg.norm(a), 1e-12)
    peak = int(np.argmax(abs(cc)))
    if abs(cc[peak]) < MIN_CC or np.min(cc * np.sign(cc[peak])) < -0.80:
        return None
    return float(cc[peak])


def store_windows(path, event, rows):
    """Replace the current revision atomically. Return only earlier nearby physical events."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path, timeout=5) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS family_events(id TEXT PRIMARY KEY,origin REAL,lat REAL,lon REAL,depth REAL)"""
        )
        db.execute("CREATE INDEX IF NOT EXISTS family_time ON family_events(origin)")
        db.execute(
            """CREATE TABLE IF NOT EXISTS family_windows(event_id TEXT,station TEXT,lat REAL,lon REAL,polarity INTEGER,zsp REAL,trace BLOB,PRIMARY KEY(event_id,station))"""
        )
        db.execute(
            "INSERT OR REPLACE INTO family_events VALUES(?,?,?,?,?)",
            tuple(event[k] for k in ("id", "origin", "lat", "lon", "depth_km")),
        )
        db.execute("DELETE FROM family_windows WHERE event_id=?", (event["id"],))
        db.executemany(
            "INSERT INTO family_windows VALUES(?,?,?,?,?,?,?)",
            [
                (
                    event["id"],
                    k,
                    r["lat"],
                    r["lon"],
                    r.get("polarity"),
                    r.get("log_zsp"),
                    r["vector"].astype("<f4").tobytes(),
                )
                for k, r in rows.items()
            ],
        )
        events = db.execute(
            """SELECT id,origin,lat,lon,depth FROM family_events
               WHERE origin BETWEEN ? AND ? AND abs(lat-?)<0.1 AND abs(lon-?)<0.11 AND abs(depth-?)<=10 ORDER BY origin DESC""",
            (
                event["origin"] - 90 * 86400,
                event["origin"] - 15,
                event["lat"],
                event["lon"],
                event["depth_km"],
            ),
        ).fetchall()
        prior = []
        for eid, t, lat, lon, depth in events:
            distance = math.hypot(
                (lat - event["lat"]) * 111.2,
                (lon - event["lon"]) * 111.2 * math.cos(math.radians(lat)),
                depth - event["depth_km"],
            )
            if distance > 10:
                continue
            history = {
                key: dict(id=key, lat=y, lon=x, polarity=sign, vector=np.frombuffer(blob, "<f4"))
                for key, y, x, sign, blob in db.execute(
                    "SELECT station,lat,lon,polarity,trace FROM family_windows WHERE event_id=?",
                    (eid,),
                )
            }
            prior.append((eid, distance, history, dict(lat=lat, lon=lon, depth_km=depth)))
            if len(prior) >= 20:
                break
    return prior


def pool(rows):
    """Common-mechanism rays at nearby sources. Drop discordant sites, cap each site at one vote."""
    groups = defaultdict(list)
    for r in rows:
        groups[site(r)].append(r)
    merged = []
    for group in groups.values():
        if len({r["polarity"] for r in group}) > 1:
            continue
        az = np.radians([r["azimuth"] for r in group])
        center = np.angle(np.exp(1j * az).mean())
        inc = [r["takeoff"] for r in group]
        if np.max(abs(np.angle(np.exp(1j * (az - center))))) > np.radians(10) or np.ptp(inc) > 15:
            continue
        merged.append(
            dict(group[0], azimuth=float(np.degrees(center) % 360), takeoff=float(np.mean(inc)))
        )
    return merged


def vertical_rays(event, rows):
    """Approximate Z projection for direct rays. Free-surface terms remain uncalibrated."""
    from obspy.geodetics import gps2dist_azimuth, kilometers2degrees
    from .focal import ray_model

    _, model = ray_model(event)
    ratios = []
    for r in rows.values():
        if r.get("log_zsp") is None:
            continue
        m, az, _ = gps2dist_azimuth(event["lat"], event["lon"], r["lat"], r["lon"])
        args = max(0.001, event["depth_km"]), kilometers2degrees(m / 1000)
        p = model.get_travel_times(*args, phase_list=["p", "P"])
        s = model.get_travel_times(*args, phase_list=["s", "S"])
        if not p or not s:
            continue
        vp = abs(np.cos(np.radians(p[0].incident_angle)))
        vs = abs(np.sin(np.radians(s[0].incident_angle)))
        if min(vp, vs) < 0.15:
            continue
        ratios.append(
            dict(
                id=r["id"],
                azimuth=az,
                takeoff=p[0].takeoff_angle,
                s_takeoff=s[0].takeoff_angle,
                log_sp=r["log_zsp"] - np.log10(vs / vp),
            )
        )
    return unique(ratios)


def compare_family(event, rows, prior):
    votes = defaultdict(list)
    links = []
    for eid, distance, other, _ in prior:
        common = sorted(rows.keys() & other.keys())
        matched = {}
        for key in common:
            if site(rows[key]) in matched:
                continue
            cc = correlate(rows[key]["vector"], other[key]["vector"])
            if cc is not None:
                matched[site(rows[key])] = (key, cc)
        if len(matched) < 4:
            continue
        share = sum(cc > 0 for _, cc in matched.values()) / len(matched)
        links.append(dict(id=eid, km=distance, stations=len(matched), positive_fraction=share))
        for key, cc in matched.values():
            sign = other[key].get("polarity")
            if sign in (-1, 1):
                votes[key].append((int(np.sign(cc) * sign), eid))
    anchors = {k: r["polarity"] for k, r in rows.items() if r.get("polarity") in (-1, 1)}
    inferred = {k: v[0][0] for k, v in votes.items() if len({sign for sign, _ in v}) == 1}
    checked = anchors.keys() & inferred.keys()
    # Pool only same-sense families, with at least two agreeing independent anchor events.
    same = {r["id"] for r in links if r["positive_fraction"] >= 0.85}
    accepted = {
        k: sign
        for k, sign in inferred.items()
        if k not in anchors and sum(eid in same for _, eid in votes[k]) >= 2
    }
    combined = {**anchors, **accepted}
    observations = [
        dict(
            id=k,
            lat=rows[k]["lat"],
            lon=rows[k]["lon"],
            polarity=v,
            error_probability=0.1 if k in anchors else 0.2,
        )
        for k, v in combined.items()
    ]
    rays = at_depth(observations, event, event["depth_km"]) if len(observations) >= 6 else []
    individual = posterior([r for r in rays if r["id"] in anchors])
    joint = posterior(rays) if accepted and len(anchors) >= 3 else None
    # Composite solution is separate from the individual event. Only measured
    # absolute signs enter it. Withhold all target observations to predict them.
    composite = None
    if same and anchors:
        history = []
        for eid, _, other, location in prior:
            if eid in same:
                old = [
                    dict(id=r["id"], lat=r["lat"], lon=r["lon"], polarity=r["polarity"])
                    for r in other.values()
                    if r.get("polarity") in (-1, 1)
                ]
                history.extend(at_depth(old, location, location["depth_km"]))
        target = [r for r in rays if r["id"] in anchors]
        if not target:
            target = at_depth(
                [r for r in observations if r["id"] in anchors], event, event["depth_km"]
            )
        train = posterior(pool(history))
        composite = posterior(pool(history + target))
        composite["family_size"] = 1 + len(same)
        if train.get("plane") and target:
            amp, _ = radiation(tensor(*train["plane"])[None], target)
            composite["held_out_event"] = dict(
                count=len(target),
                correct=int(sum(amp[0] * np.array([r["polarity"] for r in target]) > 0)),
                shift=kagan(tensor(*train["plane"]), tensor(*composite["plane"]))
                if composite.get("plane")
                else None,
            )
    vertical = (
        vertical_rays(event, rows)
        if any(r.get("log_zsp") is not None for r in rows.values())
        else []
    )
    z_solution = (
        posterior([r for r in rays if r["id"] in anchors], vertical, "vertical")
        if len(vertical) >= 3
        else None
    )
    return dict(
        status="shadow",
        vertical=z_solution,
        composite=composite,
        links=links,
        stations=len(unique(rows.values())),
        anchors=len(anchors),
        predicted=len(inferred),
        checked=len(checked),
        agree=sum(anchors[k] == inferred[k] for k in checked),
        added=sorted(accepted),
        individual=individual,
        joint=joint,
        vertical_ratios={k: r["log_zsp"] for k, r in rows.items() if r.get("log_zsp") is not None},
    )


def analyze(path, event, rows):
    return compare_family(event, rows, store_windows(path, event, rows))
