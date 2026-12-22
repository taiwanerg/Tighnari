"""Research only: fit the SourceSpec spectral model to SeisLOC velocity archives.

Uses a homogeneous medium and 1/r spreading. This is not the full SourceSpec
pipeline. No site corrections or network calibration. Never update the catalog.
"""

import argparse
from collections import Counter
import json
from pathlib import Path

import numpy as np
from obspy.geodetics import gps2dist_azimuth
from scipy.optimize import least_squares
from scipy.signal import detrend
from scipy.signal.windows import tukey

from tighnari_seisloc.services.waveforms import load_records

# Trial values in SI. Effective crustal velocity, average radiation coefficient.
PHASES = {"P": (6000.0, 0.52), "S": (3500.0, 0.63)}
DENSITY = 2700.0
FREE_SURFACE = 2.0


def fit(freq, mw_spectrum, snr):
    from sourcespec.ssp_spectral_model import spectral_model

    good = np.isfinite(mw_spectrum) & np.isfinite(snr) & (snr >= 3)
    f, y = freq[good], mw_spectrum[good]
    if len(f) < 12 or f[-1] < f[0] * 4:
        return dict(reason="bandwidth")
    # Downweight high-frequency linear bins and cap the leverage of high SNR.
    weights = np.sqrt(np.minimum(snr[good], 10) / (10 * f))
    initial = [float(np.clip(np.median(y[:3]), -1, 9)), np.sqrt(f[0] * f[-1]), 0.04]
    result = least_squares(
        lambda x: (spectral_model(f, *x) - y) * weights,
        initial,
        bounds=([-1, f[0], 0], [9, f[-1], 0.5]),
        loss="soft_l1",
        f_scale=0.1,
    )
    mw, fc, attenuation = result.x
    if not result.success or result.active_mask[0] or result.active_mask[2] > 0:
        return dict(reason="fit_limit")
    if (f <= fc / 2).sum() < 3 or (f >= fc * 1.5).sum() < 3:
        return dict(reason="unresolved_corner")
    rms = float(np.sqrt(np.mean((spectral_model(f, *result.x) - y) ** 2)))
    if rms > 0.25:
        return dict(reason="residual")
    return dict(mw=float(mw), fc_hz=float(fc), t_star_s=float(attenuation), rms=rms)


def measure(record, event, times, phase):
    if record.clipped or not all(
        record.metadata.get(key) is True
        for key in ("response_corrected", "zne_rotated", "vertical_orientation_verified")
    ):
        return dict(reason="waveform_quality")
    if "P" not in times or "S" not in times or times["S"] <= times["P"]:
        return dict(reason="missing_pair")
    rate = record.rate
    duration = min(8.0, times["S"] - times["P"] - 0.5) if phase == "P" else 8.0
    if duration < 4 or rate < 20:
        return dict(reason="window")
    n = round(duration * rate)
    freqs = np.fft.rfftfreq(n, 1 / rate)
    sel = (freqs >= 0.4) & (freqs <= min(9, 0.32 * rate))
    f = freqs[sel]
    spectra = []
    for start in (times[phase] - 0.5, times["P"] - duration - 1):
        i = round((start - record.start) * rate)
        if i < 0 or i + n > len(record.velocity):
            return dict(reason="window")
        v = record.velocity[i : i + n]
        if v.shape != (n, 3) or not np.isfinite(v).all():
            return dict(reason="missing_components")
        tapered = detrend(v, axis=0) * tukey(n, 0.1)[:, None]
        velocity = np.linalg.norm(np.fft.rfft(tapered, axis=0)[sel], axis=1) / rate
        spectra.append(velocity / (2 * np.pi * f))
    signal, noise = spectra
    r = gps2dist_azimuth(event["lat"], event["lon"], record.lat, record.lon)[0]
    distance = np.hypot(r, event["depth_km"] * 1000 + record.elevation_m)
    if not 10000 <= distance <= 200000:
        return dict(reason="distance")
    speed, radiation = PHASES[phase]
    moment = signal * 4 * np.pi * DENSITY * speed**3 * distance / (FREE_SURFACE * radiation)
    with np.errstate(divide="ignore", invalid="ignore"):
        return fit(f, (np.log10(moment) - 9.1) * 2 / 3, signal / noise)


def replay(folder):
    event = json.loads((folder / "event.json").read_text())
    picks = {}
    for row in event["residuals"]:
        if row.get("used") and row["phase"] in PHASES:
            key = row.get("source_id") or row["id"]
            picks.setdefault(key, {})[row["phase"]] = row["time"]
    records = load_records(folder / "measurements.npz")
    output = dict(input_magnitude=event.get("magnitude"))
    for phase in PHASES:
        rejected, accepted = Counter(), {}
        for record in records:
            if record.id not in picks:
                continue
            site = ".".join(record.id.split(".")[:2])
            result = measure(record, event, picks[record.id], phase)
            if "reason" in result:
                rejected[result["reason"]] += 1
            elif site not in accepted or result["rms"] < accepted[site]["rms"]:
                accepted[site] = dict(result, id=record.id)
        values = [v["mw"] for v in accepted.values()]
        mw = float(np.median(values)) if len(values) >= 3 else None
        mad = float(np.median(np.abs(np.asarray(values) - mw))) if mw is not None else None
        output[phase] = dict(
            mw=mw, mad=mad, station_count=len(values), stations=accepted, rejections=rejected
        )
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("folders", nargs="+", type=Path)
    args = parser.parse_args()
    events = {str(folder): replay(folder) for folder in args.folders}
    with args.output.open("x") as stream:
        json.dump(dict(method="shadow-spectral-v1", events=events), stream, allow_nan=False)
    for phase in PHASES:
        print(phase, sum(row[phase]["mw"] is not None for row in events.values()), "/", len(events))


if __name__ == "__main__":
    main()
