"""Collect RMT and AutoBATS solutions and audit live mechanisms offline or periodically."""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import html
import io
import json
from pathlib import Path
import re
import sqlite3
import statistics
import subprocess
import tempfile

import httpx
import numpy as np
from PIL import Image

from tighnari_seisloc.processing.cmt import kagan
from tighnari_seisloc.processing.focal import tensor
from tighnari_seisloc.processing.intensity import distance_km
from tighnari_seisloc.services.adaptive_cmt import (
    event_geometry,
    magnitude,
    select_with_first_motion,
)
from tighnari_seisloc.services.review import review_of

AUTO = "https://tecdc.earth.sinica.edu.tw/FM/AutoBATS/latest.php"
RMT = "https://rmt.earth.sinica.edu.tw/"
TIME_WINDOW = 15
DISTANCE_KM = 50


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def load_events(source):
    if source.suffix.lower() == ".json":
        snapshot = json.loads(source.read_text(encoding="utf8"))
        for eid, event in snapshot["events"].items():
            jobs = snapshot["jobs"].get(eid, {})
            yield event, {kind: item["job"] for kind, item in jobs.items()}
        return
    db = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        db.execute("BEGIN")
        has_jobs = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='adaptive_cmt_jobs'"
        ).fetchone()
        for eid, payload in db.execute(
            "SELECT id,payload FROM events WHERE mode='live' AND status='located'"
        ):
            jobs = (
                db.execute("SELECT kind,payload FROM adaptive_cmt_jobs WHERE event_id=?", (eid,))
                if has_jobs
                else []
            )

            yield json.loads(payload), {kind: json.loads(data) for kind, data in jobs}
    finally:
        db.close()


def autobats(page):
    text = " ".join(html.unescape(re.sub("<[^>]+>", " ", page)).split())
    for block in text.split("CWA Report:")[1:]:

        def field(pattern):
            match = re.search(pattern, block)
            if not match:
                raise ValueError("Missing AutoBATS field: " + pattern)
            return match[1]

        time = datetime.fromisoformat(
            field(r"Origin Time = ([0-9/ :.]+)").strip().replace("/", "-")
        )
        yield dict(
            source="AutoBATS",
            url=AUTO,
            origin=time.replace(tzinfo=timezone.utc).timestamp(),
            lat=float(field(r"Lat. = ([-.\d]+)")),
            lon=float(field(r"Long. = ([-.\d]+)")),
            qc=field(r"QC = [^A-Z]+([A-D]\d)"),
            mw=float(field(r"Mw = ([.\d]+)")),
            depth_km=float(field(r"Centroid Depth = ([.\d]+)")),
            plane=[float(field(name + r" = ([-.\d]+)")) for name in ("strike", "dip", "slip")],
        )


def rmt_solution(image, origin, url):
    # Fixed layout of RMT's 900 x 540 report. Check the conjugate plane for OCR errors.
    with Image.open(io.BytesIO(image)) as report:
        box = report.crop((481, 36, 621, 145)).resize((700, 545))
    data = io.BytesIO()
    box.save(data, format="PNG")
    raw = subprocess.check_output(
        ["tesseract", "stdin", "stdout", "--psm", "6"], input=data.getvalue(), timeout=20
    ).decode()
    lines = [s.strip() for s in raw.splitlines() if s.strip()]
    lon, lat = map(float, re.findall(r"\d+\.\d+", lines[0]))
    depth = float(re.search(r"([0-9.]+) km", lines[1])[1])
    mw = float(re.search(r"\d\.\d+", lines[2])[0])
    planes = []
    for line in lines[-2:]:
        numbers = re.findall(r"-?\d+", re.sub("[—−–-]+", "-", line.split(":")[-1]))
        strike, dip, rake = map(int, numbers)
        if not (0 <= strike <= 360 and 0 <= dip <= 90 and -180 <= rake <= 180):
            raise ValueError("invalid plane")
        planes.append([strike, dip, rake])
    if kagan(*(tensor(*p) for p in planes)) > 3:
        raise ValueError("inconsistent nodal planes")
    return dict(
        source="RMT",
        url=url,
        origin=origin,
        lat=lat,
        lon=lon,
        depth_km=depth,
        mw=mw,
        plane=planes[0],
        qc="OCR",
    )


def collect(client, events, refs, issues):
    def fetch(url):
        return client.get(url).raise_for_status().content

    try:
        rows = list(autobats(fetch(AUTO).decode("utf8")))
        if not rows:
            raise ValueError("empty AutoBATS listing")
        for row in rows:
            refs["AutoBATS-" + utc(row["origin"])] = row
    except (httpx.HTTPError, ValueError) as exc:
        issues.append(str(exc))
    try:
        codes = set(
            re.findall(
                r"earthquake/\d{4}/(\d{14})\.png", fetch(RMT + "list.htm").decode("ascii", "ignore")
            )
        )
        if not codes:
            raise ValueError("empty RMT listing")
    except (httpx.HTTPError, ValueError) as exc:
        issues.append(str(exc))
        return
    for code in sorted(codes):
        origin = datetime.strptime(code, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp()
        if not any(abs(e["origin"] - origin) <= TIME_WINDOW for e, _ in events):
            continue
        url = RMT + f"earthquake/{code[:4]}/{code}.png"
        try:
            refs["RMT-" + code] = rmt_solution(fetch(url), origin, url)
        except (
            httpx.HTTPError,
            ValueError,
            TypeError,
            IndexError,
            OSError,
            subprocess.SubprocessError,
        ) as exc:
            issues.append(f"{url} {exc}")


def candidates(event, jobs):
    rows = []
    for kind, job in jobs.items():
        if kind != "regional" and magnitude(event) < 6:
            continue
        if job.get("location") in (None, event_geometry(event)):
            rows.extend(dict(row) for row in job.get("candidates", []))
    state = select_with_first_motion(event, rows)
    return rows, state


def compare(events, refs, issues):
    matches = []
    groups = defaultdict(list)
    for key, ref in sorted(refs.items()):
        nearby = []
        for event, jobs in events:
            delta = event["origin"] - ref["origin"]
            if abs(delta) > TIME_WINDOW:
                continue
            km = distance_km(event["lat"], event["lon"], ref["lat"], ref["lon"])
            if km <= DISTANCE_KM:
                nearby.append((event, jobs, delta, km))
        if len(nearby) > 1:
            issues.append(key + " multiple live events")
        if len(nearby) != 1:
            continue
        event, jobs, delta, km = nearby[0]
        rows, state = candidates(event, jobs)
        match = dict(
            event_id=event["id"],
            revision=event.get("revision"),
            utc=utc(event["origin"]),
            reference=key,
            offset_s=delta,
            distance_km=km,
            selection=state,
            candidates=[],
        )
        matches.append(match)
        for row in rows:
            mt = np.asarray(row.get("tensor_ned_nm"), float)
            angle = None
            if mt.shape == (3, 3) and np.isfinite(mt).all():
                angle = kagan(mt, tensor(*ref["plane"]))
            selected = row["id"] == state.get("representative")
            dmw = row["mw"] - ref["mw"] if row.get("mw") is not None else None
            match["candidates"].append(
                dict(
                    method=row["id"],
                    status=row.get("status"),
                    selected=selected,
                    reasons=row.get("reasons", []),
                    polarity=(row.get("first_motion_check") or {}).get("status"),
                    kagan_deg=angle,
                    mw_difference=dmw,
                )
            )
            if angle is not None:
                groups[(ref["source"], ref["qc"], row["id"], row.get("status"))].append(angle)
                if selected:
                    groups[(ref["source"], ref["qc"], "selected", "selected")].append(angle)
    stats = [
        dict(
            source=source,
            qc=qc,
            method=method,
            status=status,
            count=len(values),
            median_deg=statistics.median(values),
            within_30=sum(v <= 30 for v in values),
        )
        for (source, qc, method, status), values in groups.items()
    ]
    return matches, stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source", type=Path, help="SQLite database or mechanism audit snapshot JSON"
    )
    parser.add_argument("--output", type=Path, default=Path("runtime/mechanism-comparison.json"))
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    path = args.output
    if path.resolve() == args.source.resolve():
        parser.error("choose a separate output file")
    refs = json.loads(path.read_text(encoding="utf8"))["references"] if path.exists() else {}
    if args.offline and not refs:
        parser.error("offline comparison requires a previous report")
    events = []
    for event, jobs in load_events(args.source):
        review = review_of(event)
        if (
            event.get("status") == "located"
            and event.get("mode") == "live"
            and not (review.get("deleted") or review.get("error"))
        ):
            # Avoid retaining waveforms, diagnostics and long arrival lists across the catalog.
            for key in (
                "stations",
                "arrivals",
                "picks",
                "waveforms",
                "residuals",
                "intensity",
                "palert",
            ):
                event.pop(key, None)
            events.append((event, jobs))
    issues = []
    if not args.offline:
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            collect(client, events, refs, issues)
    matches, stats = compare(events, refs, issues)
    report = dict(
        created=datetime.now(timezone.utc).isoformat(),
        offline=args.offline,
        events=len(events),
        references=refs,
        matches=matches,
        statistics=stats,
        issues=issues,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=path.parent, delete=False) as tmp:
        tmp.write(content)
    Path(tmp.name).replace(path)
    print(f"{len(events)} events, {len(matches)} matches, {len(stats)} groups: {path}")
    if issues:
        raise SystemExit("\n".join(issues))


if __name__ == "__main__":
    main()
