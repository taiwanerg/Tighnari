"""P-Alert station intensity map in the same dark report style as the location maps."""

import hashlib
import json
import math
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw
from pyproj import Geod

from ..processing.intensity import LABELS, THRESHOLDS, distance_km
from .records import depth_label
from .reporting import (
    COLORS,
    REPORT_SIZE,
    ROOT,
    _REPORT_LOCKS,
    brand_logo,
    draw_epicenter,
    font,
    geography,
    local_time,
)

INTENSITY_STYLE_VERSION = "9"
PANEL = (455, 30, 1410, 945)
# Taiwan and Penghu; Kinmen and Matsu appear as insets only when they recorded shaking.
EXTENT = (119.25, 122.25, 21.83, 25.38)
INSETS = {
    "金門縣": (118.18, 118.52, 24.36, 24.54),
    "連江縣": (119.88, 120.52, 25.92, 26.40),
}
INTENSITY_COLORS = (
    "#3c4d51",  # 0
    "#6fb7c7",
    "#63c98a",
    "#e8d85a",
    "#f4a43c",
    "#f0683a",
    "#d93a3a",
    "#b3245e",
    "#8c2a8f",
    "#6b3fb8",
)
QUIET_COLOR = "#56696c"
VIEWS = ("overview", "closeup", "social")
# The closeup reaches the CLOSEUP_STATIONS-th nearest felt station (with a margin),
# so an offshore event still shows the coast that felt it, within these bounds.
CLOSEUP_STATIONS = 5
CLOSEUP_MARGIN = 1.15
CLOSEUP_MIN_KM = 40.0
CLOSEUP_MAX_KM = 150.0


def intensity_color(index):
    return INTENSITY_COLORS[max(0, min(index, len(INTENSITY_COLORS) - 1))]


# Compact labels inside map circles: 5弱 → 5-, 6強 → 6+.
SHORT_LABELS = {"5弱": "5-", "5強": "5+", "6弱": "6-", "6強": "6+"}


def short_label(text):
    return SHORT_LABELS.get(text, text)


def centered_text(draw, center, text, size, fill):
    """Centre the label's visible pixels on ``center``.

    anchor="mm" centres the font's ascender-descender band, and font metrics
    differ by a pixel between Pillow versions and layout engines, so the label is
    rendered to a mask and placed by the pixels it actually lit.
    """
    face = font(size)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=face, anchor="ls")
    pad = 4
    mask = Image.new("L", (right - left + 2 * pad, bottom - top + 2 * pad), 0)
    ImageDraw.Draw(mask).text((pad - left, pad - top), text, font=face, fill=255, anchor="ls")
    ink = mask.point(lambda value: 255 if value > 127 else 0).getbbox()
    if ink is None:
        return
    ink_x = (ink[0] + ink[2] - 1) / 2
    ink_y = (ink[1] + ink[3] - 1) / 2
    draw.bitmap((round(center[0] - ink_x), round(center[1] - ink_y)), mask, fill=fill)


def label_color(index):
    return COLORS["ocean"] if index <= 4 else "#ffffff"


def closeup_radius(event, record):
    """Closeup radius in km around the epicentre."""
    distances = sorted(
        distance_km(event["lat"], event["lon"], s["lat"], s["lon"])
        for s in record.get("stations", [])
    )
    if not distances:
        return CLOSEUP_MIN_KM
    reach = distances[min(CLOSEUP_STATIONS, len(distances)) - 1] * CLOSEUP_MARGIN
    return max(CLOSEUP_MIN_KM, min(CLOSEUP_MAX_KM, reach))


def closeup_extent(event, radius_km):
    geod = Geod(ellps="WGS84")
    lon, lat, metres = event["lon"], event["lat"], radius_km * 1000
    return (
        geod.fwd(lon, lat, 270, metres)[0],
        geod.fwd(lon, lat, 90, metres)[0],
        geod.fwd(lon, lat, 180, metres)[1],
        geod.fwd(lon, lat, 0, metres)[1],
    )


def image_name(event, record, view="overview"):
    key = json.dumps(
        [record.get("computed_at"), record.get("revision"), event.get("lat"), event.get("lon")]
        # Manual station exclusions redraw the maps; records without any keep their names.
        + ([record["manual_exclusions"]] if record.get("manual_exclusions") else []),
        default=str,
    ).encode()
    digest = hashlib.sha256(key).hexdigest()[:12]
    # Overview names are unchanged so maps already rendered stay valid.
    suffix = {"closeup": "-closeup"}.get(view, "")
    if view == "social":
        from .social_plot import SOCIAL_STYLE_VERSION

        suffix = f"-social{SOCIAL_STYLE_VERSION}"
    return (
        f"{event['id']}-r{event.get('revision', 0)}-intensity-style{INTENSITY_STYLE_VERSION}"
        f"{suffix}-{digest}.png"
    )


def intensity_image(event, record, directory, view="overview"):
    if view not in VIEWS:
        raise ValueError("Unknown map view")
    target = Path(directory) / image_name(event, record, view)
    with _REPORT_LOCKS[hash(str(target)) % len(_REPORT_LOCKS)]:
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".png", delete=False) as f:
                temporary = Path(f.name)
            try:
                if view == "social":
                    from .social_plot import render_intensity_card

                    render_intensity_card(event, record, temporary)
                else:
                    render_intensity(event, record, temporary, view=view)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
    return target


def _projection(extent, box):
    left, right, low, high = extent
    x0, y0, x1, y1 = box
    cx, cy = (left + right) / 2, (low + high) / 2
    factor = math.cos(math.radians(cy))
    scale = min((x1 - x0 - 50) / ((right - left) * factor), (y1 - y0 - 50) / (high - low))
    mx, my = (x0 + x1) / 2, (y0 + y1) / 2

    def xy(lon, lat):
        return mx + (lon - cx) * scale * factor, my - (lat - cy) * scale

    return xy


def _draw_land(draw, xy, box):
    x0, y0, x1, y1 = box
    for group in geography():
        for geom in group:
            polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
            for polygon in polys:
                points = [xy(*p[:2]) for p in polygon[0]]
                xs = [p[0] for p in points]
                ys = [p[1] for p in points]
                if max(xs) < x0 or min(xs) > x1 or max(ys) < y0 or min(ys) > y1:
                    continue
                for i, ring in enumerate(polygon):
                    draw.polygon(
                        [xy(*p[:2]) for p in ring],
                        fill=COLORS["land"] if i == 0 else COLORS["ocean"],
                        outline=COLORS["border"],
                    )


SUPERSAMPLE = 3


def smooth_circles(img, circles, region=None):
    """Draw (x, y, radius, fill, outline, width) circles anti-aliased onto ``img``.

    They go onto a transparent layer SUPERSAMPLE times larger, shrunk with LANCZOS in
    premultiplied alpha, so edges blend into the map without dark fringes.
    """
    if not circles:
        return
    x0, y0, x1, y1 = region or (0, 0, *img.size)
    x0, y0 = max(0, int(x0)), max(0, int(y0))
    x1, y1 = min(img.width, int(math.ceil(x1))), min(img.height, int(math.ceil(y1)))
    if x1 <= x0 or y1 <= y0:
        return
    k = SUPERSAMPLE
    layer = Image.new("RGBA", ((x1 - x0) * k, (y1 - y0) * k), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for x, y, radius, fill, outline, width in circles:
        draw.ellipse(
            (
                (x - radius - x0) * k,
                (y - radius - y0) * k,
                (x + radius - x0) * k,
                (y + radius - y0) * k,
            ),
            fill=fill,
            outline=outline,
            width=width * k if outline else 0,
        )
    layer = layer.convert("RGBa").resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS)
    layer = layer.convert("RGBA")
    img.paste(layer, (x0, y0), layer)


def _draw_stations(img, draw, xy, record, box, emphasis, layers=("dots", "emphasis")):
    """``dots`` are ordinary stations; ``emphasis`` the labelled county maxima."""
    x0, y0, x1, y1 = box

    def inside(x, y):
        return x0 + 4 < x < x1 - 4 and y0 + 4 < y < y1 - 4

    felt = sorted(record.get("stations", []), key=lambda s: (s["intensity_index"], s["pga_gal"]))
    if "dots" in layers:
        _draw_dots(img, xy, record, felt, emphasis, inside, box)
    if "emphasis" in layers:
        _draw_emphasis(img, draw, xy, felt, emphasis, inside, box)


def _draw_dots(img, xy, record, felt, emphasis, inside, box):
    circles = []
    for station in record.get("quiet_stations", []):
        x, y = xy(station["lon"], station["lat"])
        if inside(x, y):
            circles.append((x, y, 3, QUIET_COLOR, None, 0))
    for station in felt:
        if station["id"] in emphasis:
            continue
        x, y = xy(station["lon"], station["lat"])
        if inside(x, y):
            color = intensity_color(station["intensity_index"])
            circles.append((x, y, 8, color, COLORS["ocean"], 2))
    smooth_circles(img, circles, box)


def _draw_emphasis(img, draw, xy, felt, emphasis, inside, box):
    # County maxima carry their level, drawn last so they stay readable.
    maxima = []
    for station in felt:
        if station["id"] not in emphasis:
            continue
        x, y = (round(v) for v in xy(station["lon"], station["lat"]))
        if inside(x, y):
            maxima.append((x, y, station))
    # Circle and label go down together, weakest first, so a stronger circle that
    # overlaps covers the weaker one's label too instead of the two numbers stacking.
    # A label a later circle would partly cover is dropped rather than left clipped.
    radius, clearance = 14, 23
    for i, (x, y, station) in enumerate(maxima):
        index = station["intensity_index"]
        smooth_circles(img, [(x, y, radius, intensity_color(index), "#ffffff", 2)], box)
        if any(math.hypot(x - ox, y - oy) < clearance for ox, oy, _ in maxima[i + 1 :]):
            continue
        text = short_label(station["intensity"])
        centered_text(draw, (x, y), text, 17 if len(text) == 1 else 15, label_color(index))


def _edge_point(xy, event, box):
    """Clamp an off-map epicentre to the panel edge along the line from the map centre."""
    x, y = xy(event["lon"], event["lat"])
    x0, y0, x1, y1 = (box[0] + 28, box[1] + 28, box[2] - 28, box[3] - 28)
    if x0 <= x <= x1 and y0 <= y <= y1:
        return (x, y), True
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    dx, dy = x - cx, y - cy
    t = min(
        (x1 - cx) / dx if dx > 0 else (x0 - cx) / dx if dx < 0 else math.inf,
        (y1 - cy) / dy if dy > 0 else (y0 - cy) / dy if dy < 0 else math.inf,
    )
    return (cx + dx * t, cy + dy * t), False


def _graticule(low, high, step):
    first = math.ceil(low / step)
    return [i * step for i in range(first, math.floor(high / step) + 1)]


def render_intensity(event, record, target, view="overview"):
    if view not in ("overview", "closeup"):
        raise ValueError("Unknown map view")
    closeup = view == "closeup"
    extent = closeup_extent(event, closeup_radius(event, record)) if closeup else EXTENT
    img = Image.new("RGB", REPORT_SIZE, "#10191b")
    d = ImageDraw.Draw(img)
    d.rectangle(PANEL, fill=COLORS["ocean"])
    xy = _projection(extent, PANEL)
    left, right, low, high = extent
    step = 0.5 if closeup else 1
    for lat in _graticule(low, high, step):
        y = xy(left, lat)[1]
        d.line((PANEL[0] + 10, y, PANEL[2] - 10, y), fill="#203036")
        d.text(
            (PANEL[2] - (50 if closeup else 40), y + 3),
            f"{lat:g}N",
            font=font(13),
            fill=COLORS["muted"],
        )
    for lon in _graticule(left, right, step):
        x = xy(lon, low)[0]
        d.line((x, PANEL[1] + 15, x, PANEL[3] - 15), fill="#203036")
    _draw_land(d, xy, PANEL)

    emphasis = {c["station_id"] for c in record.get("counties", [])}
    _draw_stations(img, d, xy, record, PANEL, emphasis, layers=("dots",))
    point, on_map = _edge_point(xy, event, PANEL)
    # The star goes under the county-maximum circles so their level stays readable.
    draw_epicenter(img, point, radius=20 if on_map else 14)
    _draw_stations(img, d, xy, record, PANEL, emphasis, layers=("emphasis",))
    if not on_map:
        half = d.textlength("震央位於圖外", font=font(16)) / 2 + 8
        d.text(
            (
                min(max(point[0], PANEL[0] + half), PANEL[2] - half),
                point[1] + (24 if point[1] < 500 else -24),
            ),
            "震央位於圖外",
            font=font(16),
            fill=COLORS["muted"],
            anchor="mm",
        )

    if closeup:
        bar_km = 20 if high - low < 1.2 else 50
        degrees = bar_km / (111.195 * math.cos(math.radians((low + high) / 2)))
        bar = xy(left + degrees, low)[0] - xy(left, low)[0]
        x0, y0 = PANEL[0] + 30, PANEL[3] - 70
        d.rectangle((x0 - 10, y0 - 5, x0 + bar + 10, y0 + 45), fill=COLORS["ocean"])
        d.text((x0, y0), f"{bar_km} km", font=font(18), fill=COLORS["text"])
        d.line((x0, y0 + 32, x0 + bar, y0 + 32), fill=COLORS["text"], width=4)

    # Outlying-island insets, only for counties that recorded shaking.
    felt_counties = {c["county"] for c in record.get("counties", [])}
    inset_y = PANEL[1] + 15
    for county, inset_extent in INSETS.items():
        if closeup or county not in felt_counties:
            continue
        box = (PANEL[0] + 15, inset_y, PANEL[0] + 255, inset_y + 170)
        # Each inset is drawn on its own canvas so its land, which reaches well past
        # the frame (the Fujian coast), cannot spill onto the main map or the other inset.
        size = (box[2] - box[0], box[3] - box[1])
        inset = Image.new("RGB", size, COLORS["ocean"])
        inset_draw = ImageDraw.Draw(inset)
        local = (0, 0, *size)
        inset_xy = _projection(inset_extent, local)
        _draw_land(inset_draw, inset_xy, local)
        _draw_stations(inset, inset_draw, inset_xy, record, local, emphasis)
        img.paste(inset, box[:2])
        d.rectangle(box, outline=COLORS["border"], width=2)
        d.text((box[0] + 10, box[1] + 8), county, font=font(16), fill=COLORS["text"])
        inset_y += 185

    # Clip geography to the map panel.
    map_image = img.crop(PANEL)
    img.paste("#10191b", (0, 0, *REPORT_SIZE))
    img.paste(map_image, PANEL[:2])
    d = ImageDraw.Draw(img)

    def fitted(position, text, size, fill, width=390, **kwargs):
        while size > 14 and d.textlength(text, font=font(size)) > width:
            size -= 1
        d.text(position, text, font=font(size), fill=fill, **kwargs)

    fitted((22, 20), "Tighnari SeisLOC", 48, COLORS["text"], 408)
    d.text(
        (30, 88),
        "中研院 P-Alert 測站震度" + (" · 震央附近" if closeup else ""),
        font=font(24),
        fill=COLORS["accent"],
    )
    d.text((30, 128), "發震時間 UTC+8", font=font(20), fill=COLORS["muted"])
    d.text((30, 158), local_time(event["origin"]), font=font(21), fill=COLORS["text"])

    mags = {m.get("type"): m for m in event.get("magnitudes") or []}
    ml = (mags.get("ML") or {}).get("value", event.get("magnitude"))
    d.rectangle((15, 200, 201, 380), outline=COLORS["accent"], width=3)
    d.text((28, 250), "ML", font=font(31), fill=COLORS["accent"], anchor="ls")
    d.text(
        (28, 268),
        f"{ml:.2f}" if isinstance(ml, (int, float)) else "-",
        font=font(60),
        fill=COLORS["accent"],
    )
    # Depth sits at the foot of the ML box, level with the PGA line beside it.
    fitted((28, 350), f"深度 {depth_label(event)}", 18, COLORS["muted"], 165)
    index = record["max_intensity_index"]
    color = intensity_color(index)
    d.rectangle((220, 200, 422, 380), outline=color, width=3)
    d.text((233, 250), "最大震度", font=font(27), fill=color, anchor="ls")
    d.text((233, 262), record["max_intensity"], font=font(64), fill=color)
    d.text((233, 350), f"PGA {record['max_pga_gal']:.1f} gal", font=font(18), fill=COLORS["muted"])

    fitted((30, 410), event.get("place") or "推估震央", 40, COLORS["text"])
    top = record["max_station"]
    where = (top.get("county") or "") + (top.get("town") or "")
    rows = [
        ("最大震度測站", f"{top['name']}" + (f"（{where}）" if where else "")),
        ("有感測站", f"{record['felt_count']} 站 · 共 {record['station_count']} 站有資料"),
    ]
    y = 480
    for name, value in rows:
        d.text((30, y - 6), name, font=font(20), fill=COLORS["muted"])
        fitted((30, y + 28), value, 23, COLORS["text"])
        y += 76

    d.text((30, y - 6), "各縣市最大震度", font=font(20), fill=COLORS["muted"])
    y += 34
    counties = record.get("counties", [])
    # Two columns of ten fit every county of the main island; more are summarised.
    per_column = 10
    shown = counties if len(counties) <= 2 * per_column else counties[: 2 * per_column - 1]
    for i, county in enumerate(shown):
        cx = 30 + (i // per_column) * 200
        cy = y + (i % per_column) * 38
        index = county["intensity_index"]
        d.rectangle((cx, cy, cx + 40, cy + 30), fill=intensity_color(index))
        centered_text(
            d,
            (cx + 20, cy + 15),
            county["intensity"],
            18 if len(county["intensity"]) == 1 else 14,
            label_color(index),
        )
        d.text((cx + 50, cy + 15), county["county"], font=font(19), fill=COLORS["text"], anchor="lm")
        d.text(
            (cx + 190, cy + 15),
            f"{county['pga_gal']:.1f}",
            font=font(15),
            fill=COLORS["muted"],
            anchor="rm",
        )
    if len(shown) < len(counties):
        cx, cy = 30 + 200, y + (per_column - 1) * 38
        d.text((cx, cy + 15), f"另 {len(counties) - len(shown)} 縣市", font=font(17), fill=COLORS["muted"], anchor="lm")
    if counties:
        d.text((420, y - 22), "PGA gal", font=font(14), fill=COLORS["muted"], anchor="rm")
    fitted((30, 1092), "僅供參考，請以氣象署為準", 27, "#ff793d", 405)

    # Footer: intensity scale, symbols and the data source.
    footer = (455, 971, 1251, 1126)
    d.rectangle(footer, fill="#142124", outline="#293c40")
    d.text((477, 994), "震度（PGA 換算，並非 CWA 2020 分級門檻）", font=font(19), fill=COLORS["text"], anchor="lm")
    x = 477
    for level in range(1, len(LABELS)):
        d.rectangle((x, 1015, x + 78, 1049), fill=intensity_color(level))
        centered_text(d, (x + 39, 1032), LABELS[level], 19, label_color(level))
        d.text(
            (x + 39, 1062),
            f"≥{THRESHOLDS[level - 1]:g}",
            font=font(14),
            fill=COLORS["muted"],
            anchor="mm",
        )
        x += 84
    d.text((1233, 1062), "gal", font=font(14), fill=COLORS["muted"], anchor="rm")
    draw_epicenter(img, (489, 1098), radius=10, outline=None)
    d.text((507, 1098), "震央", font=font(17), fill=COLORS["text"], anchor="lm")
    smooth_circles(
        img,
        [(579, 1098, 6, intensity_color(3), "#ffffff", 2), (686, 1098, 3, QUIET_COLOR, None, 0)],
    )
    d.text((593, 1098), "縣市最大", font=font(17), fill=COLORS["text"], anchor="lm")
    d.text((699, 1098), "未達 1 級", font=font(17), fill=COLORS["text"], anchor="lm")
    d.text((790, 1098), "圈內 - 為弱、+ 為強", font=font(15), fill=COLORS["muted"], anchor="lm")
    d.text(
        (1233, 1098),
        "震度資料：中央研究院 P-Alert",
        font=font(15),
        fill=COLORS["muted"],
        anchor="rm",
    )
    logo = brand_logo(str(ROOT / "assets/twerg_logo_clear.png"))
    if logo.width > 130:
        logo = logo.resize(
            (130, max(1, round(130 * logo.height / logo.width))), Image.Resampling.LANCZOS
        )
    img.paste(logo, (1270 + (130 - logo.width) // 2, 970 + (125 - logo.height) // 2), logo)
    d.text((1335, 1110), "@taiwanerg", font=font(20), fill="#687175", anchor="mm")
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    img.save(target)
    return target
