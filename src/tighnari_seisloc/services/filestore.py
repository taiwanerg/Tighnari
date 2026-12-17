"""Storage-only helpers: lossless image containers and hard-link de-duplication.

Nothing here changes a computed value. WebP is written losslessly, so decoded
pixels equal the rendered image; hard links share bytes that were identical.
"""

import os
import shutil
import uuid
from pathlib import Path

REPORT_IMAGE_SUFFIX = ".webp"
# Lossless WebP is about 40% of the equivalent PNG for these report maps.
WEBP_OPTIONS = dict(format="WEBP", lossless=True, quality=80, method=4)
MEDIA_TYPES = {".png": "image/png", ".webp": "image/webp"}


def save_image(image, target, **png_options):
    """Save a PIL image in the container named by ``target``'s suffix."""
    if Path(target).suffix.lower() == ".webp":
        image.save(target, **WEBP_OPTIONS)
    else:
        image.save(target, **png_options)


def media_type(path):
    return MEDIA_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


def verify_image(path):
    """Raise if the stored image cannot be decoded completely."""
    from PIL import Image

    with Image.open(path) as image:
        if image.format == "PNG":
            image.verify()  # Checks every chunk CRC without decoding.
        else:
            image.load()  # Pillow has no WebP verify(); a full decode proves integrity.


def png_bytes(path):
    """PNG bytes of a stored image, so external recipients keep receiving PNG."""
    path = Path(path)
    if path.suffix.lower() == ".png":
        return path.read_bytes()
    import io
    from PIL import Image

    with Image.open(path) as image:
        output = io.BytesIO()
        image.save(output, format="PNG")
    return output.getvalue()


def link_or_copy(source, destination):
    """Atomically publish ``destination`` with the bytes of ``source``.

    A hard link shares the existing bytes instead of writing another copy. That
    is safe here because every writer in this project replaces a file through a
    temporary name and never rewrites one in place, so a shared file never
    changes under another reader. Where a link cannot be made (another volume,
    a file system without links, the per-file link limit) the file is copied.
    A hard link keeps the source's modification time; callers that age files
    use the publication time instead (see ``published_at``).
    """
    destination = Path(destination)
    temporary = destination.with_name(destination.name + "." + uuid.uuid4().hex + ".part")
    try:
        try:
            os.link(source, temporary)
        except OSError:
            shutil.copyfile(source, temporary)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def published_at(path):
    """When a GDMS inbox file was published, which a hard link's mtime no longer shows.

    The manifest is written after every file of the handoff, so the later of
    the two times is the publication time a per-event copy used to carry.
    """
    path = Path(path)
    modified = path.stat().st_mtime
    manifest = path.parent / "manifest.json"
    if path.name == manifest.name or path.parent.parent.name != "inbox":
        return modified
    try:
        return max(modified, manifest.stat().st_mtime)
    except OSError:
        return modified
