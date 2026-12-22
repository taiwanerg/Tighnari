"""AQUA-style regional long-period CMT on Tighnari's own Green's function stores.

Follows the NIED AQUA-CMT recipe as implemented in QuakeNeko (``qn-magnitude``
``cmt.rs``): one band and window chosen from the magnitude, unweighted
deviatoric least squares on absolute time with a single centroid time shift,
a small epicentre and depth grid around the hypocentre, an amplitude-distance
screen, a fit screen, dropping the worst quarter of stations once, and an A-D
grade from station count, variance reduction and azimuth gap.

Data and Green's functions both arrive band-passed displacement sampled at
``DT`` on the shared ``[-BEFORE, AFTER)`` time axis; the caller supplies a
``greens(north_km, east_km, depths)`` callable so this module stays free of
Pyrocko.
"""

import numpy as np

from .cmt import BEFORE, DT, from_coefficients, kagan, moment_magnitude, nodal_planes

VERSION = "aqua-cmt-tighnari-v2"
STANDARD_BAND = (0.02, 0.05)
LONG_BAND = (0.01, 0.05)
HIGHER_BAND = (0.05, 0.10)
MIN_INPUTS_STANDARD = 8
MIN_INPUTS = 3
MIN_DIST_KM = 50.0
MAX_DIST_KM = 254.0
SHIFTS_S = tuple(range(-3, 7))
OFFSETS_KM = (-10.0, -5.0, 0.0, 5.0, 10.0)
DEPTH_SPAN_KM = 12.0
DEPTH_STEP_KM = 2.0
DROP_WORST = 0.25
ROUNDS = 4
SNR_MIN = 3.0
TOLERANCE = np.log10(3.0)


def band_and_window(magnitude):
    """Return (band_hz, window_s) the way AQUA scales them with magnitude."""
    if magnitude is not None and magnitude >= 5:
        return LONG_BAND, 120.0
    if magnitude is not None and magnitude >= 4:
        return STANDARD_BAND, 90.0
    return STANDARD_BAND, 60.0


def search_depths(depth_km, top=2.0, bottom=100.0):
    lo = max(top, DEPTH_STEP_KM * np.floor((depth_km - DEPTH_SPAN_KM) / DEPTH_STEP_KM))
    hi = min(bottom, depth_km + DEPTH_SPAN_KM)
    return tuple(float(d) for d in np.arange(lo, hi + 1e-6, DEPTH_STEP_KM))


def eigen_moment(tensor):
    """M0 = (|lambda_max| + |lambda_min|) / 2 of the deviatoric part (QuakeNeko, AQUA)."""
    deviatoric = tensor - np.trace(tensor) / 3 * np.eye(3)
    values = np.linalg.eigvalsh(deviatoric)
    return float((abs(values[0]) + abs(values[-1])) / 2)


def double_couple_fraction(tensor):
    values = np.linalg.eigvalsh(tensor - np.trace(tensor) / 3 * np.eye(3))
    big = max(abs(values[0]), abs(values[-1]))
    return float(max(0.0, 1 - 2 * abs(values[1]) / big)) if big > 0 else 0.0


def azimuth_gap(azimuths):
    a = np.sort(np.asarray(azimuths, dtype=float) % 360)
    if len(a) < 2:
        return 360.0
    return float(max(np.max(np.diff(a)), 360 - a[-1] + a[0]))


def component_mask(stations, data, window_s):
    """Per-component SNR >= 3: signal [0, window_s), noise [-50 s, tp - 3 s)."""
    mask = np.zeros(data.shape[:2], bool)
    signal = slice(round(BEFORE / DT), round((BEFORE + window_s) / DT))
    for i, site in enumerate(stations):
        tp = np.hypot(site["distance_km"], site.get("depth_km", 10.0)) / 6.5
        lo, hi = round((BEFORE - 50) / DT), round((BEFORE + tp - 3) / DT)
        if hi - lo < round(20 / DT):
            continue
        noise = np.sqrt(np.mean(data[i, :, lo:hi] ** 2, axis=-1))
        rms = np.sqrt(np.mean(data[i, :, signal] ** 2, axis=-1))
        mask[i] = (noise > 0) & np.isfinite(rms) & (rms >= SNR_MIN * noise)
    return mask


def amplitude_screen(stations, data, mask, window_s, keep):
    """Drop stations whose peak amplitude is off the median log-amp/log-distance line by 3x."""
    signal = slice(round(BEFORE / DT), round((BEFORE + window_s) / DT))
    # Exclude sites with no usable component even if too few remain to fit a slope.
    keep = [i for i in keep if mask[i].any()]
    amps = np.array([np.max(np.abs(data[i, mask[i], signal]), initial=0.0) for i in keep])
    x = np.log10(np.maximum([stations[i]["distance_km"] for i in keep], 5.0))
    ok = amps > 0
    if ok.sum() < 6:
        return list(keep)
    y = np.log10(amps[ok])
    xs = x[ok]
    dx = xs[None, :] - xs[:, None]
    dy = y[None, :] - y[:, None]
    upper = np.triu(np.abs(dx) > 0.02, 1)
    if not upper.any():
        return list(keep)
    slope = float(np.sort((dy / np.where(upper, dx, 1))[upper])[upper.sum() // 2])
    intercept = float(np.sort(y - slope * xs)[len(y) // 2])
    with np.errstate(divide="ignore"):
        resid = np.abs(np.log10(amps) - (intercept + slope * x))
    return [i for i, a, r in zip(keep, amps, resid) if a > 0 and r <= TOLERANCE]


def _windowed(bank, shift, window):
    """Synthetics delayed by ``shift`` seconds, cut to the fit window: (D, S, 3, W, 5)."""
    start = round(BEFORE / DT) - round(shift / DT)
    return bank[:, :, :, start : start + window, :]


def search(data, mask, keep, grids, window_s, shifts=SHIFTS_S):
    """Grid over epicentre offset, depth and common time shift; best VR wins."""
    window = round(window_s / DT)
    obs = data[keep][:, :, round(BEFORE / DT) : round(BEFORE / DT) + window]
    weights = mask[keep][:, :, None].astype(float)
    obs = np.where(weights, obs, 0.0)
    energy = float(np.sum(obs**2))
    if not np.isfinite(energy) or energy <= 0:
        return None
    best = None
    for (north, east), (depths, bank) in grids.items():
        profile = {}
        sub = bank[:, keep]
        for shift in shifts:
            g = _windowed(sub, shift, window) * weights[None, ..., None]
            design = g.reshape(len(depths), -1, 5)
            gram = np.einsum("dni,dnj->dij", design, design)
            rhs = np.einsum("dni,n->di", design, obs.ravel())
            for k, depth in enumerate(depths):
                try:
                    m = np.linalg.solve(gram[k], rhs[k])
                except np.linalg.LinAlgError:
                    continue
                misfit = energy - 2 * m @ rhs[k] + m @ gram[k] @ m
                vr = 1 - misfit / energy
                if not np.isfinite(vr):
                    continue
                if depth not in profile or vr > profile[depth]:
                    profile[depth] = float(vr)
                if best is None or vr > best["vr"]:
                    best = dict(
                        profile=profile,
                        vr=float(vr),
                        coefficients=m,
                        north_km=north,
                        east_km=east,
                        depth_km=depth,
                        depth_index=k,
                        shift_s=float(shift),
                    )
    if best is None:
        return None
    depths, bank = grids[(best["north_km"], best["east_km"])]
    syn = (
        np.einsum(
            "sctb,b->sct",
            _windowed(
                bank[best["depth_index"] : best["depth_index"] + 1, keep], best["shift_s"], window
            )[0],
            best["coefficients"],
        )
        * weights
    )
    best["obs"], best["syn"] = obs, syn
    return best


def _station_fits(best):
    obs, syn = best["obs"], best["syn"]
    vr, cc, ratio = [], [], []
    for o, s in zip(obs, syn):
        e = np.sum(o**2)
        vr.append(1 - np.sum((o - s) ** 2) / e if e > 0 else -np.inf)
        used = [c for c in range(3) if np.any(o[c])]
        cc.append(
            np.mean(
                [
                    np.dot(o[c], s[c]) / max(np.linalg.norm(o[c]) * np.linalg.norm(s[c]), 1e-30)
                    for c in used
                ]
            )
            if used
            else 0.0
        )
        ro, rs = (
            np.sqrt(np.mean(o[used] ** 2)) if used else 0,
            np.sqrt(np.mean(s[used] ** 2)) if used else 0,
        )
        ratio.append(np.log10(ro / rs) if ro > 0 and rs > 0 else np.nan)
    return np.array(vr), np.array(cc), np.array(ratio)


def fit_screen(keep, best):
    _, cc, ratio = _station_fits(best)
    finite = ratio[np.isfinite(ratio)]
    if not len(finite):
        return list(keep)
    med = np.sort(finite)[len(finite) // 2]
    return [
        i
        for i, c, r in zip(keep, cc, ratio)
        if c >= 0.4 and np.isfinite(r) and abs(r - med) <= TOLERANCE
    ]


def drop_worst(survivors, keep, best, fraction=DROP_WORST):
    """Keep the best (1 - fraction) of ``survivors`` by single-station VR of the ``keep`` fit."""
    vr = dict(zip(keep, _station_fits(best)[0]))
    order = sorted(survivors, key=lambda i: -vr[i])
    return order[: len(order) - int(fraction * len(order))]


def grade(n_stations, vr, gap):
    if n_stations < 5 or vr < 0.5:
        return "D"
    letter = "A" if vr >= 0.8 else "B" if vr >= 0.65 else "C"
    if gap > 270 and letter != "D":
        letter = "BCD"["ABC".index(letter)]
    return letter


def stability(stations, used, mask, last, grid, tensor):
    """Refit the five coefficients at the selected centroid and shift.

    This measures influence conditional on the full-data selection. Never expose it
    as independent validation VR or use it to choose the preferred mechanism.
    """
    obs = last["obs"].reshape(len(used), -1)
    k = last["depth_index"]
    bank = _windowed(grid[k : k + 1, used], last["shift_s"], last["obs"].shape[2])[0]
    design = (bank * mask[used, :, None, None]).reshape(len(used), -1, 5)
    indices = np.arange(len(used))
    sectors = np.array([int(stations[i]["azimuth"] % 360 // 60) for i in used])
    reference = moment_magnitude(eigen_moment(tensor))
    result = {}
    for name, labels in (("site", indices), ("sector", sectors)):
        rotations, changes, errors, powers, omitted = [], [], [], [], []
        for label in np.unique(labels):
            test = labels == label
            if (~test).sum() < MIN_INPUTS:
                continue
            try:
                m, _, rank, _ = np.linalg.lstsq(
                    design[~test].reshape(-1, 5), obs[~test].ravel(), rcond=None
                )
            except np.linalg.LinAlgError:
                continue
            if rank < 5 or not np.isfinite(m).all():
                continue
            trial = from_coefficients(m)
            angle = kagan(tensor, trial)
            if angle is None:
                continue
            rotations.append(angle)
            omitted.append(stations[used[label]]["id"] if name == "site" else int(label) * 60)
            changes.append(abs(moment_magnitude(eigen_moment(trial)) - reference))
            errors.append(float(np.sum((obs[test] - design[test] @ m) ** 2)))
            powers.append(float(np.sum(obs[test] ** 2)))
        entry = dict(attempted=len(np.unique(labels)), completed=len(rotations))
        if rotations:
            entry.update(
                max_kagan_deg=max(rotations),
                most_influential=omitted[int(np.argmax(rotations))],
                max_delta_mw=max(changes),
                conditional_vr_pct=100 * (1 - sum(errors) / sum(powers)),
            )
        result[name] = entry
    return result


def depth_probe(data, mask, used, last, depths, greens, window_s, tensor):
    """Probe another 12 km on the open side at the same horizontal location."""
    z = last["depth_km"]
    edge = "shallow" if z == depths[0] else "deep" if z == depths[-1] else None
    result = dict(range_km=[depths[0], depths[-1]], edge=edge)
    # Maximize over shifts at each depth, keeping the winning horizontal grid point.
    result["curve"] = [
        dict(depth_km=d, vr_pct=100 * vr) for d, vr in sorted(last.get("profile", {}).items())
    ]
    if not edge:
        return result
    direction = -1 if edge == "shallow" else 1
    steps = np.arange(DEPTH_STEP_KM, DEPTH_SPAN_KM + 1e-6, DEPTH_STEP_KM)
    extra = tuple(sorted(float(d) for d in z + direction * steps if 2 <= d <= 100))
    if not extra:
        return dict(result, status="store_limit")
    north, east = last["north_km"], last["east_km"]
    try:
        grid = {(north, east): (extra, greens(north, east, extra))}
        fit = search(data, mask, used, grid, window_s)
    except (ValueError, OSError, RuntimeError, np.linalg.LinAlgError):
        return dict(result, status="unavailable")
    if fit is None:
        return dict(result, status="unavailable")
    trial = from_coefficients(fit["coefficients"])
    result["curve"].extend(
        dict(depth_km=d, vr_pct=100 * vr, extended=True) for d, vr in fit["profile"].items()
    )
    result["curve"].sort(key=lambda row: row["depth_km"])
    result.update(
        status="tested",
        extended_depth_km=fit["depth_km"],
        delta_vr_pct=100 * (fit["vr"] - last["vr"]),
        kagan_deg=kagan(tensor, trial),
    )
    if eigen_moment(trial) > 0:
        result["mw"] = moment_magnitude(eigen_moment(trial))
    return result


def invert(event, stations, data, greens, *, band, window_s):
    """Run the AQUA refine loop; ``greens(north_km, east_km, depths)`` -> (D, S, 3, T, 5)."""
    eligible = [i for i, s in enumerate(stations) if MIN_DIST_KM <= s["distance_km"] <= MAX_DIST_KM]
    mask = component_mask(stations, data, window_s) if eligible else None
    active = sum(bool(mask[i].any()) for i in eligible)
    counts = dict(inputs=len(eligible), snr_stations=active)
    if active < MIN_INPUTS:
        reason = "stations" if len(eligible) < MIN_INPUTS else "component_snr"
        return dict(
            version=VERSION, status="insufficient", reason=reason, station_count=active, **counts
        )
    keep = amplitude_screen(stations, data, mask, window_s, eligible)
    if len(keep) < MIN_INPUTS:
        return dict(
            version=VERSION,
            status="insufficient",
            reason="amplitude_screen",
            station_count=len(keep),
            **counts,
        )
    depths = search_depths(float(event["depth_km"]))
    if not depths:
        return dict(
            version=VERSION,
            status="insufficient",
            reason="depth",
            station_count=len(keep),
            **counts,
        )
    # Filtering needs the complete traces, but the 25 cached banks only need
    # the prefix through the latest possible end of the shifted fitting window.
    stop = round(BEFORE / DT) + round(window_s / DT) - round(min(SHIFTS_S) / DT)
    grids = {
        (north, east): (depths, greens(north, east, depths)[:, :, :, :stop, :].copy())
        for north in OFFSETS_KM
        for east in OFFSETS_KM
    }
    last, used = None, keep
    for round_index in range(ROUNDS):
        best = search(data, mask, keep, grids, window_s)
        if best is None:
            break
        survivors = fit_screen(keep, best)
        if round_index == 0 and DROP_WORST > 0:
            trimmed = drop_worst(survivors, keep, best)
            if len(trimmed) >= 4:
                survivors = trimmed
        last, used = best, keep
        if len(survivors) == len(keep) or len(survivors) < 4:
            break
        keep = survivors
    if last is None:
        return dict(version=VERSION, status="failed", station_count=0, **counts)
    tensor = from_coefficients(last["coefficients"])
    m0 = eigen_moment(tensor)
    if not np.isfinite(m0) or m0 <= 0:
        return dict(version=VERSION, status="failed", station_count=0, **counts)
    frobenius = float(np.linalg.norm(tensor) / np.sqrt(2))
    gap = azimuth_gap([stations[i]["azimuth"] for i in used])
    station_vr, cc, ratio = _station_fits(last)
    quality = grade(len(used), last["vr"], gap)
    checks = {}
    if quality in ("A", "B"):
        grid = grids[last["north_km"], last["east_km"]][1]
        checks["stability"] = stability(stations, used, mask, last, grid, tensor)
        del grid, grids
        checks["depth_probe"] = depth_probe(
            data, mask, used, last, depths, greens, window_s, tensor
        )
    reference = event.get("magnitude")
    mw = moment_magnitude(m0)
    agrees = reference is None or abs(mw - reference) < 1.0
    return dict(
        version=VERSION,
        status="published" if quality in "AB" and agrees else "withheld",
        quality=quality,
        mw_star_agrees=agrees,
        band_hz=list(band),
        window_s=window_s,
        mw=mw,
        mw_frobenius=moment_magnitude(frobenius),
        scalar_moment_nm=m0,
        tensor_ned_nm=tensor.tolist(),
        nodal_planes=nodal_planes(tensor),
        dc=double_couple_fraction(tensor),
        vr=last["vr"],
        centroid_depth_km=last["depth_km"],
        centroid_offset_km=[last["north_km"], last["east_km"]],
        shift_s=last["shift_s"],
        station_count=len(used),
        component_count=int(mask[used].sum()),
        azimuth_gap_deg=gap,
        **counts,
        **checks,
        stations=[
            dict(
                id=stations[i]["id"],
                components="".join(c for c, ok in zip("ZRT", mask[i]) if ok),
                distance_km=stations[i]["distance_km"],
                azimuth=stations[i]["azimuth"],
                vr=float(v),
                cc=float(c),
                log_obs_syn=float(r) if np.isfinite(r) else None,
            )
            for i, v, c, r in zip(used, station_vr, cc, ratio)
        ],
    )


def fixed_moment(stations, data, bank, tensor, *, window_s, shifts=SHIFTS_S, min_stations=3):
    """Scalar moment of a fixed mechanism in the data's band (e.g. a CAP double couple).

    ``bank`` is (S, 3, T, 5) at the centroid depth. Only the size is solved, with one
    common time shift; stations off the amplitude-distance line or whose obs/syn rms
    ratio is more than 3x from the median are left out once.
    """
    tensor = np.asarray(tensor, float)
    unit = tensor / eigen_moment(tensor)
    coefficients = np.array([unit[0, 0], unit[1, 1], unit[0, 1], unit[0, 2], unit[1, 2]])
    mask = component_mask(stations, data, window_s)
    keep = amplitude_screen(stations, data, mask, window_s, list(range(len(stations))))
    window = round(window_s / DT)
    begin = round(BEFORE / DT)
    obs_all = np.where(mask[:, :, None], data[:, :, begin : begin + window], 0.0)
    for attempt in range(3):
        if len(keep) < min_stations:
            return None
        obs = obs_all[keep]
        best = None
        for shift in shifts:
            syn = np.einsum(
                "sctb,b->sct", _windowed(bank[None, keep], shift, window)[0], coefficients
            )
            syn = syn * mask[keep][:, :, None]
            power = float(np.sum(syn**2))
            if power <= 0:
                continue
            m0 = float(np.sum(obs * syn) / power)
            vr = 1 - float(np.sum((obs - m0 * syn) ** 2) / np.sum(obs**2))
            if best is None or vr > best[0]:
                best = (vr, m0, shift, syn)
        if best is None:
            return None
        vr, m0, shift, syn = best
        ratio = np.array(
            [
                np.log10(np.sqrt(np.mean(o**2)) / np.sqrt(np.mean((m0 * s) ** 2)))
                if np.any(o) and np.any(s) and m0 > 0
                else np.nan
                for o, s in zip(obs, syn)
            ]
        )
        finite = ratio[np.isfinite(ratio)]
        if not len(finite):
            return None
        median = float(np.median(finite))
        survivors = [
            i for i, r in zip(keep, ratio) if np.isfinite(r) and abs(r - median) <= TOLERANCE
        ]
        if survivors == keep or attempt == 2:
            break
        keep = survivors
    if m0 <= 0:
        return None
    # Least squares shrinks the size by the waveform correlation when the fixed
    # mechanism or epicentre fits poorly; the median obs/syn rms ratio does not.
    amplitude = m0 * 10**median
    return dict(
        mw=moment_magnitude(m0),
        scalar_moment_nm=m0,
        mw_amplitude=moment_magnitude(amplitude),
        amplitude_moment_nm=float(amplitude),
        vr=vr,
        shift_s=float(shift),
        station_count=len(keep),
        stations=[stations[i]["id"] for i in keep],
    )
