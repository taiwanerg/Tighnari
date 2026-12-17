"""Convert stored report PNGs to lossless WebP (one-off, storage only).

Usage: python scripts/convert_report_images.py [--apply] [--limit N]
Run from the configured project root, after the service runs the version that
writes WebP. Without --apply it only measures a sample.

Every file is decoded again after encoding and must match the PNG pixel for
pixel, or it is left alone. The steps are ordered so the service always finds
an image: (1) write each .webp beside its .png; (2) point database records at
the .webp; (3) delete a .png only when its .webp exists and no record still
names the .png. Old /reports/*.png links are answered with the .webp.
"""

import argparse
import json
from pathlib import Path
import tempfile
import time
import uuid

import numpy as np
from PIL import Image

from tighnari_seisloc.config import Settings
from tighnari_seisloc.services.filestore import WEBP_OPTIONS
from tighnari_seisloc.services.store import EventStore

KEYS = ("image_file", "closeup_image_file", "waveform_image_file")
PATTERNS = ("*-overview*.png", "*-closeup-radius*.png", "*-waveform.png")
BATCH = 200


def pixels(image):
    mode = "RGBA" if "A" in image.getbands() else "RGB"
    return np.asarray(image.convert(mode))


def convert(png):
    """Write ``png``'s lossless WebP twin; return its size, or None if not identical."""
    target = png.with_suffix(".webp")
    if target.exists():
        return target.stat().st_size
    temporary = png.with_name(png.name + "." + uuid.uuid4().hex + ".part")
    try:
        with Image.open(png) as source:
            source.load()
            source.save(temporary, **WEBP_OPTIONS)
            with Image.open(temporary) as encoded:
                if not np.array_equal(pixels(source), pixels(encoded)):
                    return None
        temporary.replace(target)
        return target.stat().st_size
    finally:
        temporary.unlink(missing_ok=True)


def repoint(event):
    """Return the payload with converted image paths, or None if nothing changed."""
    changed = False
    for key in KEYS:
        value = event.get(key)
        if value and value.lower().endswith(".png") and Path(value).with_suffix(".webp").is_file():
            event[key] = str(Path(value).with_suffix(".webp"))
            changed = True
            if key == "waveform_image_file" and isinstance(event.get("waveform_archive"), dict):
                event["waveform_archive"]["format"] = "webp"
    return event if changed else None


def update_records(store):
    updated = 0
    for table, key in (("events", "id"), ("revisions", "rowid")):
        last = None
        while True:
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")  # Short batches keep the live service responsive.
                rows = db.execute(
                    f"SELECT {key} AS k, payload FROM {table} "
                    + ("WHERE k>? " if last is not None else "")
                    + f"ORDER BY k LIMIT {BATCH}",
                    (last,) if last is not None else (),
                ).fetchall()
                if not rows:
                    break
                for row in rows:
                    event = repoint(json.loads(row["payload"]))
                    if event is None:
                        continue
                    db.execute(
                        f"UPDATE {table} SET payload=? WHERE {key}=?",
                        (json.dumps(event, ensure_ascii=False, allow_nan=False), row["k"]),
                    )
                    if table == "events":
                        store.update_summary(db, event)
                    updated += 1
                last = rows[-1]["k"]
    return updated


def referenced_pngs(store):
    names = set()
    with store.connect() as db:
        for row in db.execute("SELECT payload FROM events UNION ALL SELECT payload FROM revisions"):
            event = json.loads(row[0])
            names.update(Path(event[k]).name for k in KEYS if event.get(k))
        names.update(Path(r[0]).name for r in db.execute("SELECT path FROM retention_deletions"))
    return names


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="convert, repoint and delete")
    parser.add_argument("--limit", type=int, help="convert at most N files (a trial run)")
    args = parser.parse_args()
    settings = Settings.read()
    store = EventStore(settings.database)
    reports = settings.root / "runtime/reports"
    with store.connect() as db:
        expiring = {Path(r[0]).name for r in db.execute("SELECT path FROM retention_deletions")}
    pngs = sorted({p for pattern in PATTERNS for p in reports.glob(pattern) if p.is_file()})
    pngs = [p for p in pngs if p.name not in expiring]  # Retention deletes these anyway.
    if not args.apply:
        sample = pngs[:: max(1, len(pngs) // 50)][:50]
        before = after = 0
        with tempfile.TemporaryDirectory() as tmp:
            for png in sample:
                copy = Path(tmp) / png.name
                copy.write_bytes(png.read_bytes())
                size = convert(copy)
                if size is not None:
                    before += png.stat().st_size
                    after += size
        total = sum(p.stat().st_size for p in pngs)
        ratio = after / before if before else 1
        print(
            f"{len(pngs)} PNG files, {total / 1e9:.2f} GB; sample of {len(sample)} gives "
            f"{ratio:.0%} of PNG size, about {total * (1 - ratio) / 1e9:.2f} GB released"
        )
        return
    if args.limit is not None:
        pngs = pngs[: args.limit]
    started, converted, mismatched, before, after = time.time(), [], 0, 0, 0
    for index, png in enumerate(pngs, 1):
        size = convert(png)
        if size is None:
            mismatched += 1
            print(f"kept {png.name}: WebP pixels differ")
            continue
        converted.append(png)
        before += png.stat().st_size
        after += size
        if index % 1000 == 0:
            print(f"{index}/{len(pngs)} converted ({time.time() - started:.0f} s)")
    print(f"step 1: {len(converted)} converted, {mismatched} kept as PNG")
    print(f"step 2: {update_records(store)} records now name the WebP files")
    still_named = referenced_pngs(store)
    removed = 0
    for png in converted:
        if png.name not in still_named and png.with_suffix(".webp").is_file():
            png.unlink(missing_ok=True)
            removed += 1
    print(
        f"step 3: removed {removed} PNG files; {before / 1e9:.2f} GB -> {after / 1e9:.2f} GB "
        f"({len(converted) - removed} PNG kept because a record still names them)"
    )


if __name__ == "__main__":
    main()
