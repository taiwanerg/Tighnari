"""Record section: each station's trace placed at its epicentral distance, with P/S curves.

`section_frame` extends an `envelope` frame for the web view; `render_section` draws the
same frame as the archive image, so both show identical traces, picks and curves.
"""

from dataclasses import replace
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw
from scipy.signal import butter, sosfiltfilt

from ..processing.travel import TaiwanWu2007
from .reporting import font

PAD_S = 10.0
BAND_HZ = (1.0, 10.0)
BACKGROUND, GRID, TEXT, MUTED = "#10191b", "#253b42", "#d4dce4", "#8a98a3"
TRACE, P_COLOR, S_COLOR = "#7ab8d6", "#e4bd82", "#b8b8e6"


def epicentral_km(lat, lon, event):
    lat1, lon1, lat2, lon2 = map(np.radians, (event["lat"], event["lon"], lat, lon))
    h = (
        np.sin((lat2 - lat1) / 2) ** 2
        + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    )
    return 6371.0 * 2 * np.arcsin(np.sqrt(h))


def bandpassed(records, band=BAND_HZ, start=None, end=None):
    """Vertical channel band-passed so microseisms do not hide P and S across stations.

    With start/end only that span (plus filter padding) is filtered, so a long stored
    record costs no more than the requested window.
    """
    out = []
    for r in records:
        lo, hi = 0, len(r.velocity)
        if start is not None:
            lo = max(0, int((start - PAD_S - r.start) * r.rate))
        if end is not None:
            hi = min(hi, int((end + PAD_S - r.start) * r.rate) + 1)
        z = np.asarray(r.velocity[lo:hi, 0], float)
        finite = np.isfinite(z)
        if finite.sum() < r.rate * 2:
            continue
        high = min(band[1], r.rate * 0.45)
        sos = butter(2, [band[0], high], btype="bandpass", fs=r.rate, output="sos")
        filled = np.where(finite, z - np.median(z[finite]), 0.0)
        velocity = np.full((hi - lo, r.velocity.shape[1]), np.nan)
        velocity[:, 0] = np.where(finite, sosfiltfilt(sos, filled), np.nan)
        out.append(replace(r, start=r.start + lo / r.rate, velocity=velocity))
    return out


def _snr(row, p_time):
    """Peak after the predicted P over peak in the 15 s before it, from the min/max bins."""
    before, after = [0.0], [0.0]
    for segment in row["segments"]:
        for t, low, high in segment:
            if p_time - 15 <= t < p_time - 1:
                before.append(max(abs(low), abs(high)))
            elif p_time <= t <= p_time + 30:
                after.append(max(abs(low), abs(high)))
    noise = max(before)
    return round(max(after) / noise, 2) if noise > 0 else None


@lru_cache(maxsize=1)
def curve_model():
    return TaiwanWu2007()


def section_frame(frame, event, model=None, samples=80):
    """Add distance_km to each row, sort by it, and add 1-D P/S curves (seconds after origin).

    The curves use the Wu (2007) 1-D table at the event depth: the 3-D locator's
    predictions differ per station and do not form a single curve.
    """
    rows = [
        dict(row, distance_km=float(epicentral_km(row["lat"], row["lon"], event)))
        for row in frame["rows"]
    ]
    model = model or curve_model()
    depth = max(0.0, float(event.get("depth_km") or 0))
    # Stations whose P has not arrived by the end of the window show only noise.
    window = frame["end"] - event["origin"]
    reached = [r for r in rows if model.times(depth, r["distance_km"], "P") <= window]
    hidden = len(rows) - len(reached)
    rows = sorted(reached, key=lambda r: r["distance_km"])
    for row in rows:
        row["snr"] = _snr(row, event["origin"] + float(model.times(depth, row["distance_km"], "P")))
    far = max((r["distance_km"] for r in rows), default=100.0) * 1.05 + 5
    km = np.linspace(0, far, samples)
    curves = {
        phase: np.column_stack((km, model.times(depth, km, phase))).round(3).tolist()
        for phase in ("P", "S")
    }
    return dict(
        frame,
        rows=rows,
        hidden_beyond_window=hidden,
        origin=event["origin"],
        depth_km=depth,
        curves=curves,
        curve_model=model.label,
    )


def thin(rows, min_gap_km):
    """Keep stations at least min_gap_km apart, preferring rows with adopted picks."""
    ranked = sorted(
        rows,
        key=lambda r: (not any(p["adopted"] for p in r["picks"]), -(r.get("snr") or 0)),
    )
    kept = []
    for row in ranked:
        if all(abs(row["distance_km"] - k["distance_km"]) >= min_gap_km for k in kept):
            kept.append(row)
    return sorted(kept, key=lambda r: r["distance_km"])


def section_image(frame, event, *, width=1440, height=1100, lanes=150):
    """Draw a section_frame; at most `lanes` stations so traces stay legible.

    Returns the image and the ids of the stations drawn, nearest first.
    """
    left, right, top, bottom = 150, width - 40, 120, height - 90
    rows = [r for r in frame["rows"] if r["segments"]]
    if not rows:
        raise ValueError("No waveform rows for a record section")
    picked = [r["distance_km"] for r in rows if any(p["adopted"] for p in r["picks"])]
    if picked:
        # Unpicked far stations would stretch the axis over empty distance.
        rows = [r for r in rows if r["distance_km"] <= max(picked) * 1.1]
    near = min(r["distance_km"] for r in rows)
    far = max(r["distance_km"] for r in rows)
    pad = max(5.0, (far - near) * 0.04)
    d0, d1 = max(0.0, near - pad), far + pad
    rows = thin(rows, (d1 - d0) / lanes)
    t0, t1 = frame["start"], frame["end"]

    def x(t):
        return left + (t - t0) / (t1 - t0) * (right - left)

    def y(d):
        return top + (d - d0) / (d1 - d0) * (bottom - top)

    # Neighbouring traces may overlap, as in a printed record section; clip at 1.6 lanes.
    half = 15.0

    image = Image.new("RGB", (width, height), BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.text((35, 15), "震央距剖面 · 圖片封存", font=font(25), fill="#8edbc3")
    mag = event.get("magnitude")
    draw.text(
        (35, 55),
        f"{event['id']} · 第 {event['revision']} 次修訂 · "
        + (f"ML {mag:.1f} · " if mag is not None else "")
        + f"深度 {frame['depth_km']:.0f} km · {len(rows)} 站（共 {len(frame['rows'])} 站）",
        font=font(18),
        fill=TEXT,
    )

    # Distance grid and labels.
    step = next(s for s in (10, 20, 25, 50, 100, 200) if (d1 - d0) / s <= 10)
    for d in np.arange(np.ceil(d0 / step) * step, d1, step):
        draw.line((left, y(d), right, y(d)), fill=GRID)
        draw.text((left - 10, y(d)), f"{d:.0f} km", font=font(15), fill=MUTED, anchor="rm")
    # Time grid: seconds after origin.
    origin = frame["origin"]
    for s in range(int(np.ceil((t0 - origin) / 10) * 10), int(t1 - origin) + 1, 10):
        draw.line((x(origin + s), top, x(origin + s), bottom), fill=GRID)
        draw.text((x(origin + s), bottom + 8), f"{s:d}", font=font(15), fill=MUTED, anchor="mt")
    draw.text(((left + right) / 2, bottom + 32), "震後秒數", font=font(16), fill=MUTED, anchor="mt")

    last_label = -1e9
    for row in rows:
        center = y(row["distance_km"])
        mids = [(a + b) / 2 for seg in row["segments"] for _, a, b in seg]
        offset = float(np.median(mids)) if mids else 0.0
        peak = max(
            [1e-9]
            + [max(abs(a - offset), abs(b - offset)) for seg in row["segments"] for _, a, b in seg]
        )
        for segment in row["segments"]:
            previous = None
            for t, low, high in segment:
                if not t0 <= t <= t1:
                    continue
                px = x(t)
                ya = center - np.clip((low - offset) / peak, -1, 1) * half
                yb = center - np.clip((high - offset) / peak, -1, 1) * half
                draw.line((px, ya, px, yb), fill=TRACE)
                if previous and t - previous[0] <= frame["bin_s"] * 2.1:
                    draw.line((previous[1], previous[2], px, (ya + yb) / 2), fill=TRACE)
                previous = (t, px, (ya + yb) / 2)
        if center - last_label >= 15:
            name = row.get("name") or row["id"]
            draw.text((left - 72, center), name, font=font(14), fill=TEXT, anchor="rm")
            last_label = center
        for pick in row["picks"]:
            if not pick["adopted"] or not t0 <= pick["time"] <= t1:
                continue
            color = P_COLOR if pick["phase"] == "P" else S_COLOR
            px = x(pick["time"])
            draw.line((px, center - half, px, center + half), fill=color, width=3)

    for phase, color in (("P", P_COLOR), ("S", S_COLOR)):
        points = [
            (x(origin + t), y(d))
            for d, t in frame["curves"][phase]
            if d0 <= d <= d1 and t0 <= origin + t <= t1
        ]
        if len(points) > 1:
            draw.line(points, fill=color, width=2)
            draw.text((points[-1][0] + 6, points[-1][1] - 18), phase, font=font(18), fill=color)

    draw.text(
        (35, height - 40),
        f"{frame['curve_model']} · 曲線為 {frame['depth_km']:.0f} km 深的理論走時 · "
        "直線標記為採用拾取 · 各站獨立縮放 · 圖片無法還原數值",
        font=font(16),
        fill=MUTED,
    )
    return image, [r["id"] for r in rows]
