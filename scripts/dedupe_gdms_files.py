"""Replace byte-identical GDMS files with hard links to one copy (one-off, storage only).

Usage: python scripts/dedupe_gdms_files.py [--apply]
Run from the configured project root. Without --apply it only reports what it
would save. File paths and contents stay the same, so every reader sees exactly
the bytes it saw before; only the duplicate disk space is released.

New handoffs are linked as they are published (see services/filestore.py);
this script handles the copies made before that change.
"""

import argparse
from collections import defaultdict
import hashlib
import os
import uuid

from tighnari_seisloc.config import Settings

MINIMUM_BYTES = 64 * 1024


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 22), b""):
            digest.update(chunk)
    return digest.hexdigest()


def candidates(gdms):
    paths = [gdms / "inventory-latest.xml"]
    for folder in (gdms / "downloads", *sorted((gdms / "inbox").glob("*"))):
        if folder.is_dir() and not folder.is_symlink():
            paths.extend(folder.iterdir())
    for path in paths:
        if (
            path.is_file()
            and not path.is_symlink()
            and not path.name.endswith((".part", ".tmp"))
            and path.stat().st_size >= MINIMUM_BYTES
        ):
            yield path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="make the hard links")
    args = parser.parse_args()
    gdms = Settings.read().root / "runtime/gdms"
    by_size = defaultdict(list)
    for path in candidates(gdms):
        by_size[path.stat().st_size].append(path)
    groups = defaultdict(list)
    for size, paths in by_size.items():
        if len(paths) > 1:
            for path in paths:
                groups[(size, sha256(path))].append(path)
    saved = linked = failed = 0
    for (size, _), paths in sorted(groups.items()):
        # The newest copy is kept: a linked file only ever looks newer, never older,
        # so no age-based cleanup removes anything earlier than it used to.
        keep = max(paths, key=lambda p: p.stat().st_mtime)
        for path in paths:
            if path == keep or os.path.samefile(path, keep):
                continue
            if args.apply:
                temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".part")
                try:
                    os.link(keep, temporary)
                    temporary.replace(path)
                except OSError as exc:
                    failed += 1
                    print(f"skipped {path.relative_to(gdms)}: {type(exc).__name__}")
                    continue
                finally:
                    temporary.unlink(missing_ok=True)
            linked += 1
            saved += size
    verb = "released" if args.apply else "would release"
    print(f"{linked} duplicate files, {verb} {saved / 1e9:.2f} GB; {failed} skipped")


if __name__ == "__main__":
    main()
