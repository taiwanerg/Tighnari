"""Raw-count checks for broken channels: dead/stuck, railed, drifting.

Ported from QuakeNeko's qn-pipeline qc.rs (AGPL-3.0, ExpTech, 2026-12-15), which
tuned the thresholds on GDMS and EarthScope Taiwan stations. These are instrument
faults, not earthquake saturation: a channel railed for a quarter of the window
is broken, while a few clipped peaks in a large event stay usable for picking
(that case is acquisition.fdsn.clipped_counts and Record.clipped).

Input is the raw vertical channel in counts, before response removal, so the
integer-ADC rules can see quantisation.

Changes from QuakeNeko, after the 44 archived Tighnari cases (2026-12-18):
- the drift rules also fired on near-field GDMS HH records of the M6-7 quakes
  (Taitung, Hualien, Chianan, Gukeng), where the P onset is still good, so
  DRIFT is reported but never excludes a channel (EXCLUDING);
- a railed channel must be pinned in both halves of the window, so a large
  event that saturates for a minute or two is not taken for a broken channel.
"""

import numpy as np

DEAD = "dead_channel"
RAILED = "railed"
DRIFT = "baseline_drift"
VERSION = "qn-qc-v1-tighnari1"
# Issues that take a channel out of picking, location and magnitude.
EXCLUDING = (DEAD, RAILED)


def _blocks(y, length):
    n = len(y) // length
    return y[: n * length].reshape(n, length) if n else None


def inspect(values, rate, channel=""):
    """The issue of one raw trace (DEAD, RAILED, DRIFT or None) and its metrics."""
    y = np.asarray(values, float)
    y = y[np.isfinite(y)]
    n = len(y)
    metrics = dict(version=VERSION, samples=n, duration_s=n / rate if rate > 0 else 0.0)
    if rate <= 0 or n < max(20, round(5 * rate)):
        return None, metrics  # too short to judge
    lo, hi = float(y.min()), float(y.max())
    span = hi - lo
    same = float(np.mean(np.diff(y) == 0)) if n > 1 else 0.0
    integer = bool(np.all(np.abs(y - np.round(y)) <= 1e-5))
    rms = float(np.std(y))
    eps = max(span * 1e-5, 1e-6)
    top, bottom = hi - y <= eps, y - lo <= eps
    pinned = max(np.count_nonzero(top), np.count_nonzero(bottom)) / n
    half = n // 2
    pinned_halves = min(
        max(np.count_nonzero(top[a:b]), np.count_nonzero(bottom[a:b])) / max(1, b - a)
        for a, b in ((0, half), (half, n))
    )
    duration = n / rate
    metrics.update(
        peak_to_peak=span,
        rms=rms,
        integer=integer,
        same_consecutive=round(same, 4),
        pinned=round(float(pinned), 4) if span > 0 else 0.0,
        pinned_both_halves=round(float(pinned_halves), 4) if span > 0 else 0.0,
    )

    local_ac = iqr2 = p95_2 = p95_10 = None
    b2 = _blocks(y, max(10, round(2 * rate)))
    if b2 is not None and len(b2) >= 15:
        p10, med, p90 = np.percentile(b2, [10, 50, 90], axis=1)
        local_ac = float(np.median(p90 - p10))
        q = np.percentile(med, [5, 25, 75, 95])
        iqr2, p95_2 = float(q[2] - q[1]), float(q[3] - q[0])
        b10 = _blocks(y, max(20, round(10 * rate)))
        if b10 is not None and len(b10) >= 6:
            m10 = np.median(b10, axis=1)
            p95_10 = float(np.percentile(m10, 95) - np.percentile(m10, 5))
        metrics.update(local_ac_2s=local_ac, baseline_iqr_2s=iqr2, baseline_p95_2s=p95_2)
        if p95_10 is not None:
            metrics["baseline_p95_10s"] = p95_10

    if span <= 1e-9 or (n >= 100 and same >= 0.98):
        return DEAD, metrics
    # Strong-motion and low-gain channels sit within a few counts when quiet.
    low_gain = len(channel) >= 2 and channel[1].upper() in "NLG"
    if integer and not low_gain and duration >= 30 and span <= 20:
        return DEAD, metrics
    if duration >= 10 and span > 100 and pinned_halves > 0.25:
        return RAILED, metrics
    if local_ac is None:
        return None, metrics
    # Dead high-gain ADC with occasional spikes or small steps.
    if integer and not low_gain and local_ac <= 12 and rms <= 15 and span <= 250:
        return DEAD, metrics
    ac = max(local_ac, 1e-9)
    if p95_2 > 500 and iqr2 > 8 * ac and p95_2 > 15 * ac:
        return DRIFT, metrics  # mass recentring, huge steps
    # Persistent 10 s wander; the last two terms keep surface-wave trains out.
    if (
        p95_10 is not None
        and p95_10 > 500
        and iqr2 > 2.2 * ac
        and p95_2 > 5.5 * ac
        and p95_10 > 5 * ac
        and p95_10 >= 0.7 * p95_2
        and p95_10 >= 0.25 * span
    ):
        return DRIFT, metrics
    return None, metrics


def long_period(values, rate):
    """Sustained 15–80 s oscillations in raw vertical counts, excluding steps and bursts."""
    if rate < 1 or len(values) < 180 * rate:
        return False
    step = max(1, round(rate))
    blocks = _blocks(np.asarray(values[-round(300 * rate) :], float), step)
    if not np.isfinite(blocks).all():
        return False
    samples = blocks.mean(axis=1)
    samples -= samples.mean()
    if np.ptp(samples) < 500:
        return False
    power = abs(np.fft.rfft(samples * np.hanning(len(samples)))) ** 2
    hz = np.fft.rfftfreq(len(samples), step / rate)
    if power[(hz >= 1 / 80) & (hz <= 1 / 15)].sum() < 0.75 * power.sum():
        return False
    return bool(
        sum(np.count_nonzero(np.diff(np.signbit(part))) >= 2 for part in np.array_split(samples, 3))
        == 3
    )


def interference(records, windows):
    """An advisory per station. Never downgrade a dead, railed or clipped trace."""
    groups = {}
    for record in records:
        if not record.metadata.get("long_period") or record.clipped:
            continue
        for window in windows:
            travel = window["distance_deg"] * 111.195
            start = window["t0"] + travel / 4.5
            end = window["t0"] + travel / 2.8 + 120
            if min(record.end, end) - max(record.start, record.end - 300, start) >= 90:
                groups.setdefault(window["id"], set()).add(".".join(record.id.split(".")[:2]))
    return [
        dict(source=key, issue="teleseismic_interference", stations=sorted(stations))
        for key, stations in groups.items()
        if len(stations) >= 3
    ]
