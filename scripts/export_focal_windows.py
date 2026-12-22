"""Export short P windows from a runtime directory to JSONL on stdout."""

from pathlib import Path
import sqlite3
import json
import numpy as np
import sys

root = Path(sys.argv[1]).resolve()
db = sqlite3.connect((root / "events.sqlite3").as_uri() + "?mode=ro", uri=True)
for (payload,) in db.execute(
    "SELECT payload FROM events WHERE status='located' AND mode='live' AND json_extract(payload,'$.waveform_file') IS NOT NULL ORDER BY origin DESC LIMIT 120"
):
    e = json.loads(payload)
    if any((e.get("review") or {}).get(k) for k in ("deleted", "error")):
        continue
    f = root / "reports" / Path(e["waveform_file"]).name
    if not f.is_file() or f.suffix != ".npz":
        continue
    picks = {
        r.get("source_id") or r["id"]: r
        for r in e.get("residuals", [])
        if r.get("used") and r.get("phase") == "P"
    }
    if not picks:
        continue
    obs = {r["id"]: r for r in (e.get("focal_mechanism") or {}).get("observations", [])}
    record = {k: e[k] for k in ("id", "lat", "lon", "origin", "depth_km")}
    rec = []
    with np.load(f, allow_pickle=False) as data:
        for i, m in enumerate(json.loads(str(data["metadata"]))):
            name = m["id"]
            if (
                name not in picks
                or m["clipped"]
                or not m["metadata"].get("vertical_orientation_verified")
                or not m["metadata"].get("response_corrected")
            ):
                continue
            pt = picks[name]["time"]
            rate = m["rate"]
            lo = round((pt - 3 - m["start"]) * rate)
            hi = lo + round(5 * rate)
            if lo < 0 or rate < 20:
                continue
            z = data[str(i)][lo:hi, 0]
            if not np.isfinite(z).all() or len(z) < hi - lo:
                continue
            rec.append(
                dict(
                    id=name,
                    lat=m["lat"],
                    lon=m["lon"],
                    polarity=obs.get(name, {}).get("polarity"),
                    rate=rate,
                    z=z.tolist(),
                )
            )
    if rec:
        print(json.dumps(dict(record, windows=rec), allow_nan=False))
