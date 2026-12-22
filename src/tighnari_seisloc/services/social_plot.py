"""Simple 4:5 cards for social posts (Facebook, Instagram, Threads).

Each card is a large light map over a few lines of text: place, time, magnitude
and depth for a location; maximum intensity, magnitude, depth and the four most shaken
counties for P-Alert. The full reports stay the scientific record; these cards
leave out every diagnostic.
"""

from functools import lru_cache
import hashlib
import json
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter
from shapely.geometry import shape
from shapely.ops import unary_union

from ..processing.geography import geography_document

from ..processing.intensity import LABELS, distance_km
from .intensity_plot import (
    _projection,
    centered_text,
    closeup_extent,
    intensity_color,
    label_color,
    short_label,
)
from .records import MECHANISM_SUFFIX, depth_label, finite
from .reporting import (
    ROOT,
    _REPORT_LOCKS,
    brand_logo,
    circle_points,
    draw_epicenter,
    event_circles,
    font,
    local_time,
)

SOCIAL_STYLE_VERSION = "21"
SOCIAL_SIZE = (1080, 1350)
MAP_BOX = (0, 0, 1080, 935)
MARGIN = 60
# Fixed location scale.
LOCATION_RADIUS_KM = 120.0
INTENSITY_MIN_KM = 30.0
INTENSITY_MAX_KM = 60.0
# The map widens in FIT_STEP steps to hold the epicentre and the strongest
# shaking, up to SHAKING_FIT_MAX_KM; to hold just the epicentre and the nearest
# county maximum it may go to INTENSITY_FIT_MAX_KM. INTENSITY_MAX_KM is the scale
# used when the epicentre is too far to show.
SHAKING_FIT_MAX_KM = 90.0
INTENSITY_FIT_MAX_KM = 150.0
FIT_STEP = 1.1
# Where a county-maximum circle counts as shown: clear of the title tag at the top
# and of the intensity key along the bottom of the map.
MAP_SAFE = (40, 130, 1040, 860)
# The epicentre's star and rings (radius 92) stay whole inside this box.
EPICENTRE_SAFE = (100, 100, 980, 835)
COUNTY_COUNT = 4
LOCATION_DISCLAIMER = "自動計算，僅供參考，請以氣象署為準"
INTENSITY_DISCLAIMER = "以 PGA 換算，震度和規模僅供參考，請以氣象署為準"

# Light "paper" palette.
BACKGROUND = "#f5f2eb"
OCEAN = "#dce7ec"
LAND = "#fbfaf6"
COAST = "#aebbbd"
COUNTY_LINE = "#b9c4c6"
TEXT = "#1d2a2e"
MUTED = "#5f6d70"
ACCENT = "#0f7b6c"
SECONDARY = "#4b4fa6"
MWP_COLOR = "#a23b72"
WARN = "#c2410c"
CIRCLE = "#2f6fd6"
CIRCLE_OPACITY = 0.55
STATION = "#e09a00"
STATION_OUTLINE = "#5a3d00"
QUIET = "#a6b2b4"
# A deep red star with a dark ring and a white rim reads on white land, pale sea
# and among orange or red intensity dots alike.
STAR = "#e3262c"
STAR_RING = "#1d2a2e"
LOGO_ALPHA = 0.7
GROUP_NAME = "地牛記錄小組"
# Text block under the map.
HEADING_Y = 958
STATS = (1090, 1222)
FOOTER_Y = SOCIAL_SIZE[1] - 52


# ---- Data -------------------------------------------------------------------------


def headline_magnitude(event):
    """(type, value) shown on the card: ML, else the event's own headline magnitude."""
    for m in event.get("magnitudes") or []:
        if m.get("type") == "ML" and finite(m.get("value")):
            return "ML", m["value"]
    if finite(event.get("magnitude")):
        return event.get("magnitude_type") or "M", event["magnitude"]
    return "ML", None


def extra_mwp(event):
    """Mwp shown in its own box, unless it is already the headline magnitude."""
    if headline_magnitude(event)[0] == "Mwp":
        return None
    for m in event.get("magnitudes") or []:
        if m.get("type") == "Mwp" and finite(m.get("value")):
            return m["value"]
    return None


def _magnitude_text(event):
    kind, value = headline_magnitude(event)
    return kind, f"{value:.1f}" if value is not None else "-"


def used_stations(event):
    used = set(event.get("used") or [])
    return [s for s in event.get("stations") or [] if s.get("id") in used]


def intensity_view(event, record):
    """(centre, radius km, epicentre shown) for the P-Alert card's map.

    The map is fitted to the epicentre and the strongest shaking, so an offshore
    event does not leave half the card as empty sea: the felt stations within one
    level of the maximum, plus the epicentre, are framed by their bounding box and
    the map widens in FIT_STEP steps from INTENSITY_MIN_KM until all of them sit
    inside MAP_SAFE (the epicentre, with its rings, inside EPICENTRE_SAFE). Past
    SHAKING_FIT_MAX_KM the stations farthest from the epicentre are dropped, down
    to the nearest county maximum, which may widen the map to INTENSITY_FIT_MAX_KM;
    if even that pair cannot fit, the map is centred on that county maximum and the
    epicentre is left out.
    """
    size = (MAP_BOX[2] - MAP_BOX[0], MAP_BOX[3] - MAP_BOX[1])

    def shown(xy, point, safe=MAP_SAFE):
        x, y = xy(point["lon"], point["lat"])
        return safe[0] < x < safe[2] and safe[1] < y < safe[3]

    def fit(points, limit):
        lats = [p["lat"] for p in points]
        lons = [p["lon"] for p in points]
        centre = {"lat": (min(lats) + max(lats)) / 2, "lon": (min(lons) + max(lons)) / 2}
        radius = INTENSITY_MIN_KM
        while radius <= limit:
            xy = _projection(closeup_extent(centre, radius), (0, 0, *size))
            if shown(xy, event, EPICENTRE_SAFE) and all(shown(xy, p) for p in points):
                return centre, radius
            radius *= FIT_STEP
        return None

    def away(s):
        return distance_km(event["lat"], event["lon"], s["lat"], s["lon"])

    stations = record.get("stations", [])
    if not stations:
        return event, INTENSITY_MIN_KM, True
    level = max(1, record.get("max_intensity_index", 0) - 1)
    strong = sorted((s for s in stations if s["intensity_index"] >= level), key=away)
    emphasis = {c["station_id"] for c in record.get("counties", [])}
    maxima = sorted((s for s in stations if s["id"] in emphasis), key=away)
    nearest = maxima[0] if maxima else strong[0]
    # Keep the stations up to and including the nearest county maximum at least.
    floor = next((i for i, s in enumerate(strong) if s is nearest), 0) + 1
    for count in range(len(strong), floor - 1, -1):
        view = fit([event, *strong[:count]], SHAKING_FIT_MAX_KM)
        if view:
            return (*view, True)
    view = fit([event, nearest], INTENSITY_FIT_MAX_KM)
    if view:
        return (*view, True)
    return nearest, INTENSITY_MAX_KM, False


def leading_counties(record, count=COUNTY_COUNT):
    """Counties by intensity, then PGA; the record itself lists them north to south."""
    return sorted(
        record.get("counties", []), key=lambda c: (-c["intensity_index"], -c["pga_gal"])
    )[:count]


# ---- Files ------------------------------------------------------------------------


def _digest(*parts):
    key = json.dumps(parts, default=str, ensure_ascii=False).encode()
    return hashlib.sha256(key).hexdigest()[:12]


def _cached(target, render):
    with _REPORT_LOCKS[hash(str(target)) % len(_REPORT_LOCKS)]:
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".png", delete=False) as f:
                temporary = Path(f.name)
            try:
                render(temporary)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
    return target


def location_card_name(event):
    kind, value = headline_magnitude(event)
    picks = [
        (p.get("id"), p.get("observed", p.get("time")))
        for p in event.get("residuals") or []
        if p.get("used") and p.get("phase") == "P"
    ]
    digest = _digest(
        event.get("lat"),
        event.get("lon"),
        event.get("origin"),
        event.get("depth_km"),
        event.get("place"),
        depth_label(event),
        kind,
        value,
        extra_mwp(event),
        sorted(event.get("used") or []),
        picks,
    )
    return (
        f"{event['id']}-r{event.get('revision', 0)}-social-style{SOCIAL_STYLE_VERSION}"
        f"-{digest}.png"
    )


def location_card(event, directory, travel_cache=None):
    target = Path(directory) / location_card_name(event)
    return _cached(
        target, lambda path: render_location_card(event, path, travel_cache=travel_cache)
    )


# ---- Drawing helpers --------------------------------------------------------------


def _fitted(d, position, text, size, fill, width, minimum=24, **kwargs):
    while size > minimum and d.textlength(text, font=font(size)) > width:
        size -= 1
    d.text(position, text, font=font(size), fill=fill, **kwargs)


# Simplify far below a pixel (~0.2 km at the cards' scale) so that neighbouring
# counties, simplified one by one, still meet on the same line.
COUNTY_SIMPLIFY_DEG = 0.0005
COUNTY_GAP_DEG = 0.0005


def _rings(geometry):
    return [list(p.exterior.coords) for p in getattr(geometry, "geoms", [geometry])]


@lru_cache(maxsize=1)
def taiwan_geometry():
    """(county polygons, outer coast, other land) built once from the bundled layers.

    Taiwan's fill, coast and county borders all come from the township layer, so
    they line up; the regional land layer only adds the land around Taiwan.
    """
    groups = {}
    for feature in geography_document("taiwan_towns.geojson")["features"]:
        county = feature["properties"]["COUNTYNAME"]
        groups.setdefault(county, []).append(shape(feature["geometry"]).buffer(0))
    # Townships leave hairline gaps between them; closing them by a tiny buffer keeps
    # the merged county a single outline instead of a fan of township fragments.
    counties = [
        unary_union(parts)
        .buffer(COUNTY_GAP_DEG, join_style="mitre")
        .buffer(-COUNTY_GAP_DEG, join_style="mitre")
        .simplify(COUNTY_SIMPLIFY_DEG, preserve_topology=True)
        for parts in groups.values()
    ]
    territory = unary_union(counties)
    others = []
    for feature in geography_document("regional_land.geojson")["features"]:
        geometry = shape(feature["geometry"]).buffer(0)
        for part in getattr(geometry, "geoms", [geometry]):
            # Parts that are mostly Taiwan are drawn from the county polygons instead.
            if part.intersection(territory).area > 0.5 * part.area:
                continue
            others.append(part.simplify(0.001, preserve_topology=True))
    return (
        [ring for county in counties for ring in _rings(county)],
        _rings(territory),
        [ring for part in others for ring in _rings(part)],
    )


def _draw_land(draw, xy, box):
    """Land, county borders and coast; township lines are left out."""
    x0, y0, x1, y1 = box
    counties, coast, others = taiwan_geometry()

    def visible(ring):
        points = [xy(*p[:2]) for p in ring]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        return None if max(xs) < x0 or min(xs) > x1 or max(ys) < y0 or min(ys) > y1 else points

    for ring in others:
        if points := visible(ring):
            draw.polygon(points, fill=LAND, outline=COAST)
    county_rings = [points for ring in counties if (points := visible(ring))]
    for points in county_rings:
        draw.polygon(points, fill=LAND)
    for points in county_rings:
        draw.line(points + points[:1], fill=COUNTY_LINE, width=2, joint="curve")
    for ring in coast:
        if points := visible(ring):
            draw.line(points + points[:1], fill=COAST, width=2, joint="curve")


def _map(extent, layers):
    """Map panel; ``layers(panel, draw, xy, box)`` adds what sits on it."""
    size = (MAP_BOX[2] - MAP_BOX[0], MAP_BOX[3] - MAP_BOX[1])
    box = (0, 0, *size)
    panel = Image.new("RGB", size, OCEAN)
    d = ImageDraw.Draw(panel)
    xy = _projection(extent, box)
    _draw_land(d, xy, box)
    layers(panel, d, xy, box)
    return panel


def _epicentre_mark(panel, center):
    """Star inside two red rings, drawn over the station circles so it stays readable."""
    x, y = center

    def paint(draw, t, k):
        for r, w in ((92, 4), (66, 5)):
            draw.ellipse((*t(x - r, y - r), *t(x + r, y + r)), outline=STAR, width=w * k)

    _smooth(panel, (x - 96, y - 96, x + 96, y + 96), paint)
    _star(panel, center, 38)


def _star(panel, center, radius):
    draw_epicenter(
        panel,
        center,
        radius=radius,
        fill=STAR,
        outline="white",
        outline_width=3,
        halo=True,
        halo_color=STAR_RING,
        halo_width=10,
    )


@lru_cache(maxsize=2)
def _logo(height=40):
    """Brand silhouette tinted to the text colour, so it shows on the light background."""
    base = brand_logo(str(ROOT / "assets/twerg_logo_clear.png"), height=height, alpha=1.0)
    tinted = Image.new("RGBA", base.size, TEXT)
    tinted.putalpha(base.getchannel("A").point(lambda v: round(v * LOGO_ALPHA)))
    return tinted


def _group_mark(img, d, right, y):
    """Group name then the logo, the logo fixed in the bottom-right corner.

    Returns the left edge of the mark.
    """
    logo = _logo()
    left = right - logo.width
    img.paste(logo, (round(left), round(y - logo.height / 2)), logo)
    face = font(26)
    d.text((left - 12, y), GROUP_NAME, font=face, fill=TEXT, anchor="rm")
    return left - 12 - d.textlength(GROUP_NAME, font=face)


SHADOW_BLUR = 8
SHADOW_OFFSET = 3
SHADOW_OPACITY = 0.28
PANEL_SHADOW = 22  # px of map darkened above the text panel
PANEL_SHADOW_OPACITY = 0.22


def _shadow(img, box, radius):
    """Soft drop shadow under a rounded box, drawn before the box itself."""
    pad = 3 * SHADOW_BLUR
    x0, y0, x1, y1 = (round(v) for v in box)
    mask = Image.new("L", (x1 - x0 + 2 * pad, y1 - y0 + 2 * pad), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (pad, pad, pad + x1 - x0, pad + y1 - y0), radius, fill=round(255 * SHADOW_OPACITY)
    )
    mask = mask.filter(ImageFilter.GaussianBlur(SHADOW_BLUR))
    img.paste("black", (x0 - pad, y0 - pad + SHADOW_OFFSET), mask)


def _shadowed_box(img, d, box, radius):
    _shadow(img, box, radius)
    _frame(img, box, radius, fill=BACKGROUND)


def _panel_shadow(img):
    """Darken the bottom of the map so the text panel below seems to sit above it."""
    top = MAP_BOX[3] - PANEL_SHADOW
    ramp = Image.linear_gradient("L").resize((img.width, PANEL_SHADOW))
    # linear_gradient runs 0 at the top to 255 at the bottom; ease it so it fades out.
    ramp = ramp.point(lambda v: round(255 * PANEL_SHADOW_OPACITY * (v / 255) ** 2))
    img.paste("black", (0, top), ramp)


def _tag(img, d, text):
    face = font(40)
    width = d.textlength(text, font=face)
    _shadowed_box(img, d, (MARGIN - 22, 34, MARGIN + width + 22, 106), 12)
    d.text((MARGIN, 70), text, font=face, fill=ACCENT, anchor="lm")


def _legend(img, d, items):
    """Key in the map's bottom-right corner; ``items`` are (draw(x, y), label)."""
    face = font(22)
    widths = [36 + d.textlength(label, font=face) for _, label in items]
    total = sum(widths) + 24 * (len(items) - 1)
    x = MAP_BOX[2] - MARGIN - total
    y = MAP_BOX[3] - 50
    _shadowed_box(img, d, (x - 18, y - 26, MAP_BOX[2] - MARGIN + 18, y + 26), 10)
    for (marker, label), width in zip(items, widths):
        marker(x + 12, y)
        d.text((x + 34, y), label, font=face, fill=TEXT, anchor="lm")
        x += width + 24


def _intensity_key(img, d):
    """A quiet one-line key: small swatches after a muted label, in the map's corner."""
    width, height, gap = 32, 24, 2
    label = "震度"
    face = font(18)
    label_width = d.textlength(label, font=face)
    right = MAP_BOX[2] - 30
    x = right - (len(LABELS) - 1) * (width + gap) + gap
    y = MAP_BOX[3] - 26 - height
    left = x - label_width - 12
    _shadowed_box(img, d, (left - 10, y - 8, right + 10, y + height + 8), 8)
    d.text((left, y + height / 2), label, font=face, fill=MUTED, anchor="lm")
    for level in range(1, len(LABELS)):
        d.rectangle((x, y, x + width, y + height), fill=intensity_color(level))
        centered_text(
            d, (x + width / 2, y + height / 2), short_label(LABELS[level]), 15, label_color(level)
        )
        x += width + gap


SUPERSAMPLE = 3


def _smooth(img, region, paint, scale=SUPERSAMPLE):
    """Anti-alias shapes inside ``region`` of ``img``.

    ``paint(draw, t, k)`` draws on a transparent layer ``k`` times larger, mapping
    image coordinates with ``t(x, y)`` and scaling widths by ``k``. The layer is
    shrunk with LANCZOS in premultiplied alpha, so edges blend without dark fringes.
    """
    x0, y0 = max(0, int(region[0]) - 2), max(0, int(region[1]) - 2)
    x1, y1 = min(img.width, int(region[2]) + 3), min(img.height, int(region[3]) + 3)
    if x1 <= x0 or y1 <= y0:
        return
    k = scale
    layer = Image.new("RGBA", ((x1 - x0) * k, (y1 - y0) * k), (0, 0, 0, 0))
    paint(ImageDraw.Draw(layer), lambda x, y: ((x - x0) * k, (y - y0) * k), k)
    layer = layer.convert("RGBa").resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS)
    layer = layer.convert("RGBA")
    img.paste(layer, (x0, y0), layer)


def _circles(panel, circles):
    """Draw (x, y, radius, fill, outline, width) circles anti-aliased onto ``panel``."""
    if not circles:
        return

    def paint(draw, t, k):
        for x, y, radius, fill, outline, width in circles:
            draw.ellipse(
                (*t(x - radius, y - radius), *t(x + radius, y + radius)),
                fill=fill,
                outline=outline,
                width=width * k if outline else 0,
            )

    _smooth(panel, (0, 0, *panel.size), paint)


def _triangles(img, points, size):
    """Station triangles at ``points``, anti-aliased."""
    if not points:
        return

    def paint(draw, t, k):
        for x, y in points:
            draw.polygon(
                [t(x, y - size), t(x - size, y + size * 0.8), t(x + size, y + size * 0.8)],
                fill=STATION,
                outline=STATION_OUTLINE,
                width=2 * k,
            )

    xs, ys = [x for x, _ in points], [y for _, y in points]
    _smooth(img, (min(xs) - size, min(ys) - size, max(xs) + size, max(ys) + size), paint)


def _ring(img, x, y, radius, color, width):
    def paint(draw, t, k):
        draw.ellipse(
            (*t(x - radius, y - radius), *t(x + radius, y + radius)), outline=color, width=width * k
        )

    _smooth(img, (x - radius, y - radius, x + radius, y + radius), paint)


def _frame(img, box, radius, *, fill=None, outline=None, width=0):
    """Rounded box, filled or outlined, anti-aliased."""

    def paint(draw, t, k):
        draw.rounded_rectangle(
            (*t(box[0], box[1]), *t(box[2], box[3])),
            radius * k,
            fill=fill,
            outline=outline,
            width=width * k,
        )

    _smooth(img, box, paint)


def _stat(img, d, box, label, value, color, value_size=72, fill=None, ink=None):
    x0, y0, x1, y1 = box
    if fill:
        _frame(img, box, 16, fill=fill)
    else:
        _frame(img, box, 16, outline=color, width=3)
    d.text((x0 + 24, y0 + 14), label, font=font(26), fill=ink or color)
    # The value shrinks until it fits the width and clears the label above it.
    label_bottom = d.textbbox((x0 + 24, y0 + 14), label, font=font(26))[3]
    position = (x0 + 24, y1 - 12)
    while value_size > 24 and (
        d.textlength(value, font=font(value_size)) > x1 - x0 - 48
        or d.textbbox(position, value, font=font(value_size), anchor="lb")[1] < label_bottom + 6
    ):
        value_size -= 2
    d.text(position, value, font=font(value_size), fill=ink or color, anchor="lb")


def _heading(d, event, width=960):
    _fitted(d, (MARGIN, HEADING_Y), event.get("place") or "推估震央", 54, TEXT, width)
    d.text(
        (MARGIN, HEADING_Y + 76),
        local_time(event["origin"]) + "（UTC+8）",
        font=font(30),
        fill=MUTED,
    )


def _footer(img, d, disclaimer, brand=True):
    """Rule, optional name, disclaimer and logo.

    Without the name the disclaimer starts at the left margin.
    """
    right = SOCIAL_SIZE[0] - MARGIN
    d.line((MARGIN, FOOTER_Y - 40, right, FOOTER_Y - 40), fill=MUTED, width=1)
    left = MARGIN
    if brand:
        d.text((MARGIN, FOOTER_Y), "Tighnari SeisLOC", font=font(30), fill=TEXT, anchor="lm")
        left += 270
    mark = _group_mark(img, d, right, FOOTER_Y)
    _fitted(d, (left, FOOTER_Y), disclaimer, 24, WARN, mark - 30 - left, minimum=15, anchor="lm")


def _counties(img, d, record, box):
    """Most shaken counties in a column anchored to the bottom, the strongest on top.

    With fewer than COUNTY_COUNT counties the empty rows are left at the top, so the
    list always ends level with the boxes beside it.
    """
    x0, y0, x1, y1 = box
    counties = leading_counties(record)
    row = (y1 - y0) / COUNTY_COUNT
    first = COUNTY_COUNT - len(counties)
    chip = row - 12
    for i, county in enumerate(counties):
        cy = y0 + row * (first + i) + row / 2
        level = county["intensity_index"]
        _frame(
            img, (x0, cy - chip / 2, x0 + chip * 1.6, cy + chip / 2), 10, fill=intensity_color(level)
        )
        text = county["intensity"]
        centered_text(
            d, (x0 + chip * 0.8, cy), text, 36 if len(text) == 1 else 30, label_color(level)
        )
        name_x = x0 + chip * 1.6 + 20
        _fitted(d, (name_x, cy), county["county"], 42, TEXT, x1 - name_x, 20, anchor="lm")


ROW_VALUE_SIZE = 40
# Units and words are set smaller than digits so "17.3 km", "4.0" and "不明" read
# as the same size: CJK glyphs fill the whole em, digits only the cap height.
ROW_SMALL = 0.62
ROW_WORD = 0.8


def _value_runs(text):
    """(text, scale) runs: digits at full size, a unit or prefix word smaller."""
    if text.endswith(MECHANISM_SUFFIX):
        # "約 19 km（機制解）": the source note is set like the unit.
        return _value_runs(text[: -len(MECHANISM_SUFFIX)]) + [(MECHANISM_SUFFIX, ROW_SMALL)]
    runs = []
    for i, part in enumerate(text.split(" ")):
        if any(c.isdigit() for c in part):
            scale = 1.0
        elif part.isascii():
            scale = ROW_SMALL
        else:
            scale = ROW_WORD
        runs.append(((" " if i else "") + part, scale))
    return runs


def _ink_baseline(d, middle, face, reference):
    """Baseline that centres ``reference``'s ink (not the font's em box) on ``middle``."""
    top, bottom = d.textbbox((0, 0), reference, font=face, anchor="ls")[1::2]
    return middle - (top + bottom) / 2


def _row_value(d, box, text, color, size=ROW_VALUE_SIZE):
    """``text`` right-aligned in ``box``, its ink centred on the box's middle.

    Every run shares one baseline, placed so a digit's ink is centred; a value
    without digits ("不明", "很淺") is centred on its own ink instead.
    """
    x0, y0, x1, y1 = box
    runs = _value_runs(text)
    while size > 20:
        width = sum(d.textlength(t, font=font(round(size * s))) for t, s in runs)
        if width <= x1 - x0:
            break
        size -= 1
    middle = (y0 + y1) / 2
    if any(s == 1.0 for _, s in runs):
        baseline = _ink_baseline(d, middle, font(size), "0")
    else:
        boxes = [d.textbbox((0, 0), t, font=font(round(size * s)), anchor="ls") for t, s in runs]
        baseline = middle - (min(b[1] for b in boxes) + max(b[3] for b in boxes)) / 2
    x = x1 - width
    for t, s in runs:
        face = font(round(size * s))
        d.text((x, baseline), t, font=face, fill=color, anchor="ls")
        x += d.textlength(t, font=face)


ROW_PAD = 18


def _stat_rows(img, d, box, rows):
    """Short boxes stacked in ``box``: label on the left, value on the right.

    ``rows`` are (label, value, colour). Labels and values are centred on their
    ink, so digits sit level with the label beside them; the values share one
    size and right edge, so they line up as a column.
    """
    x0, y0, x1, y1 = box
    gap = 12
    height = (y1 - y0 - gap * (len(rows) - 1)) / len(rows)
    face = font(24)
    label_width = max(d.textlength(label, font=face) for label, _, _ in rows)
    for i, (label, value, color) in enumerate(rows):
        top = y0 + i * (height + gap)
        bottom = top + height
        _frame(img, (x0, top, x1, bottom), 12, outline=color, width=3)
        middle = (top + bottom) / 2
        # One CJK glyph sets the labels' baseline, so both rows match.
        d.text((x0 + ROW_PAD, _ink_baseline(d, middle, face, "深")), label, font=face,
               fill=color, anchor="ls")
        value_box = (x0 + ROW_PAD + label_width + 12, top, x1 - ROW_PAD, bottom)
        _row_value(d, value_box, value, color)


def _save(img, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    img.save(target, optimize=True)
    return target


# ---- Cards ------------------------------------------------------------------------


def render_location_card(event, target, *, travel_cache=None):
    circles = event_circles(event, travel_cache or "runtime/iasp91.npz")
    stations = used_stations(event)

    def layers(panel, d, xy, box):
        if circles:
            antialias = 4
            mask = Image.new("L", (panel.width * antialias, panel.height * antialias))
            mask_draw = ImageDraw.Draw(mask)
            for circle in circles:
                ring = [xy(*p) for p in circle_points(circle)]
                mask_draw.line(
                    [(x * antialias, y * antialias) for x, y in ring],
                    fill=255,
                    width=3 * antialias,
                    joint="curve",
                )
            mask = mask.resize(panel.size, Image.Resampling.LANCZOS)
            panel.paste(
                CIRCLE, (0, 0, *panel.size), mask.point(lambda v: round(v * CIRCLE_OPACITY))
            )
        points = [xy(s["lon"], s["lat"]) for s in stations]
        inside = [
            (x, y)
            for x, y in points
            if box[0] + 10 < x < box[2] - 10 and box[1] + 10 < y < box[3] - 10
        ]
        _triangles(panel, inside, 13)
        _star(panel, xy(event["lon"], event["lat"]), 38)

    img = Image.new("RGB", SOCIAL_SIZE, BACKGROUND)
    img.paste(_map(closeup_extent(event, LOCATION_RADIUS_KM), layers), MAP_BOX[:2])
    _panel_shadow(img)
    d = ImageDraw.Draw(img)
    _tag(img, d, "TWERG Tighnari 自動定位")

    items = [(lambda x, y: _triangles(img, [(x, y)], 11), "定位測站")]
    if circles:
        items.append((lambda x, y: _ring(img, x, y, 11, CIRCLE, 3), "P 波到時圈"))
    _legend(img, d, items)
    _heading(d, event)
    kind, value = _magnitude_text(event)
    boxes = [(f"規模 {kind}", value, ACCENT, 72)]
    mwp = extra_mwp(event)
    if mwp is not None:
        boxes.append(("規模 Mwp", f"{mwp:.1f}", MWP_COLOR, 72))
    boxes.append(("深度", depth_label(event), SECONDARY, 62))
    # Equal widths across the text column: halves without Mwp, thirds with it.
    gap = 30
    width = (SOCIAL_SIZE[0] - 2 * MARGIN - gap * (len(boxes) - 1)) / len(boxes)
    for i, (label, text, color, size) in enumerate(boxes):
        x0 = MARGIN + i * (width + gap)
        box = (round(x0), STATS[0], round(x0 + width), STATS[1])
        _stat(img, d, box, label, text, color, size)
    _footer(img, d, LOCATION_DISCLAIMER)
    return _save(img, target)


def render_intensity_card(event, record, target):
    felt = sorted(record.get("stations", []), key=lambda s: (s["intensity_index"], s["pga_gal"]))

    def layers(panel, d, xy, box):
        def inside(x, y, pad=6):
            return box[0] + pad < x < box[2] - pad and box[1] + pad < y < box[3] - pad

        dots = []
        for s in record.get("quiet_stations", []):
            x, y = xy(s["lon"], s["lat"])
            if inside(x, y):
                dots.append((x, y, 5, QUIET, None, 0))
        _circles(panel, dots)
        # Every felt station carries its level; weakest first, so a stronger
        # station is drawn over a weaker neighbour.
        for s in felt:
            x, y = (round(v) for v in xy(s["lon"], s["lat"]))
            if inside(x, y, 26):
                _numbered(panel, d, x, y, s)
        # An epicentre too far to fit is left out: the map then centres on the
        # nearest county maximum.
        if epicentre_shown:
            _epicentre_mark(panel, xy(event["lon"], event["lat"]))

    def _numbered(panel, d, x, y, s):
        r = 22
        color = intensity_color(s["intensity_index"])

        def paint(draw, t, k):
            draw.ellipse((*t(x - r, y - r), *t(x + r, y + r)), fill=color, outline=TEXT, width=3 * k)

        _smooth(panel, (x - r - 2, y - r - 2, x + r + 2, y + r + 2), paint)
        text = short_label(s["intensity"])
        centered_text(d, (x, y), text, 26 if len(text) == 1 else 22, label_color(s["intensity_index"]))

    centre, radius, epicentre_shown = intensity_view(event, record)
    img = Image.new("RGB", SOCIAL_SIZE, BACKGROUND)
    img.paste(_map(closeup_extent(centre, radius), layers), MAP_BOX[:2])
    _panel_shadow(img)
    d = ImageDraw.Draw(img)
    _tag(img, d, "中研院 P-Alert 測站震度")
    _intensity_key(img, d)
    # The county column fills the right side from the heading down to the boxes.
    _heading(d, event, 540)
    index = record["max_intensity_index"]
    color = intensity_color(index)
    _stat(
        img,
        d,
        (MARGIN, STATS[0], 330, STATS[1]),
        "最大震度",
        record["max_intensity"],
        color,
        76,
        fill=color,
        ink=label_color(index),
    )
    kind, value = _magnitude_text(event)
    _stat_rows(
        img,
        d,
        (355, STATS[0], 590, STATS[1]),
        [(f"規模 {kind}", value, ACCENT), ("深度", depth_label(event), SECONDARY)],
    )
    _counties(img, d, record, (630, HEADING_Y - 6, 1020, STATS[1]))
    _footer(img, d, INTENSITY_DISCLAIMER, brand=False)
    return _save(img, target)
