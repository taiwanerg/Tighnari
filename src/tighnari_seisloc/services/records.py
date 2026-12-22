"""Compact earthquake catalogue and Taiwan-calendar detection statistics."""

from collections import Counter
from datetime import datetime, time, timedelta
import json
import math
from zoneinfo import ZoneInfo
from .review import visible_sql

TZ = ZoneInfo("Asia/Taipei")


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# Like JMA's ごく浅い: a focus the data place near the surface without resolving a value.
VERY_SHALLOW = "很淺"
UNKNOWN_DEPTH = "不明"
APPROXIMATE = "約"
UPPER_BOUND = "<"
VERY_SHALLOW_MAX_KM = 10
# A profile that reaches the surface but runs deeper than VERY_SHALLOW_MAX_KM gives only an
# upper bound ("< 20 km"). With a station within 25 km the truth stayed inside 0-upper in
# the 2026-12-01 removal test (upper 15-25 km), though the best fit ran 4-5 km shallow, so
# the bound is shown and the best fit is not. Wider profiles say too little to print.
UPPER_BOUND_MAX_KM = 40
# A depth is shown only when a full-weight station lies within max(25 km, 1.5 x the
# shallowest plausible depth). Calibrated on the November 2026 live catalogue by removing
# near stations from events with a station within 10 km: up to 25 km the best-fit depth
# stayed within 3 km for 80% of events; from 30 km on, half were pulled more than 5 km
# toward the surface. Rechecked 2026-12-14 with the TW-PS-H14 locator on 684 live events
# (87 with a station within 10 km): within 3 km for 85-94% up to 25 km, 71% at 25-30 km.
# The ratio uses the profile's lower bound, not the best fit: a spuriously deep fit
# otherwise admits its own distant stations (errors over 10 km fell from 18 to 10 of 1139).
DEPTH_STATION_MIN_KM = 25
DEPTH_STATION_RATIO = 1.5
# Below this the best fit sits on the surface and only "very shallow" is meaningful.
SURFACE_KM = 1
# A public CAP mechanism's centroid depth stands in for an unresolved (不明) depth, labelled
# "約 19 km（機制解）". 2026-12-21 replay of 39 depth-resolved CAP solutions against catalogue
# depths: median |dz| 4 km, bias -0.6 km, 6/39 off by more than 10 km. Unresolved locator
# depths were 9.4 km off CWA (median), resolved ones 2.9 km, so it beats hiding the
# depth but is not given as a located value. A centroid is not a hypocentre either.
MECHANISM_DEPTH_SPAN_KM = 10
MECHANISM_SUFFIX = "（機制解）"


def shallow_range(value, limit=VERY_SHALLOW_MAX_KM):
    """Depth profile whose plausible range reaches the surface and stays above `limit`."""
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(finite(v) for v in value)
        and value[0] <= 0
        and value[1] <= limit
    )


def _km(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


def nearest_station_km(event):
    """Epicentral distance of the nearest full-weight station, or None when unknown.

    Events located before the locator stored the value are measured from their residuals.
    """
    value = event.get("nearest_station_km")
    if finite(value):
        return value
    if not (finite(event.get("lat")) and finite(event.get("lon"))):
        return None
    distances = [
        _km(event["lat"], event["lon"], p["lat"], p["lon"])
        for p in event.get("residuals") or []
        if isinstance(p, dict)
        and p.get("used")
        and p.get("location_weight", 1.0) >= 1.0
        and finite(p.get("lat"))
        and finite(p.get("lon"))
    ]
    return min(distances) if distances else None


def plausible_top(event, depth):
    """The shallowest depth the profile allows, or `depth` when there is no range."""
    value = event.get("depth_range_km")
    if isinstance(value, (list, tuple)) and len(value) == 2 and finite(value[0]):
        return min(depth, value[0])
    return depth


def station_resolves(event, depth):
    """Whether a station is near enough for a depth near `depth` to be resolved.

    An event without station distances (an old summary) keeps its earlier label.
    """
    nearest = nearest_station_km(event)
    if nearest is None:
        return True
    return nearest <= max(DEPTH_STATION_MIN_KM, DEPTH_STATION_RATIO * max(depth, 0.0))


def surface_range(event, limit):
    """Upper end of a profile reaching the surface, within `limit`, which a near-station-only
    check agrees with; None otherwise. A check that disagrees widens it to its own end."""
    value = event.get("depth_range_km")
    if not shallow_range(value, limit):
        return None
    near = event.get("near_solution")
    if isinstance(near, dict) and "depth_range_km" in near:
        if not shallow_range(near["depth_range_km"], limit):
            return None
        return max(value[1], near["depth_range_km"][1])
    return value[1]


def very_shallow(event):
    # A near-station-only check that downgraded the depth must agree as well.
    return (
        event.get("depth_status") != "constrained"
        and surface_range(event, VERY_SHALLOW_MAX_KM) is not None
    )


def upper_bound(event):
    """Upper end of a surface-reaching profile too deep for 很淺, or None."""
    if event.get("depth_status") == "constrained" or very_shallow(event):
        return None
    return surface_range(event, UPPER_BOUND_MAX_KM)


def mechanism_depth(solution):
    """Centroid depth of a public CAP solution when it can stand in for an unresolved depth.

    The grid search must bound the centroid on both sides and its near-optimum depths may
    span at most MECHANISM_DEPTH_SPAN_KM.
    """
    if not isinstance(solution, dict) or solution.get("centroid_depth_resolved") is not True:
        return None
    depth = solution.get("centroid_depth_km")
    near = [v for v in solution.get("near_optimum_depth_km") or [] if finite(v)]
    if not finite(depth) or depth <= 0 or not near:
        return None
    if max(near) - min(near) > MECHANISM_DEPTH_SPAN_KM:
        return None
    return float(depth)


def is_mechanism_label(label):
    return isinstance(label, str) and label.endswith(MECHANISM_SUFFIX)


def depth_label(event):
    """Catalogue depth: "12.3 km", "約 4 km", "很淺", "< 20 km", "約 19 km（機制解）" or "不明"."""
    label = located_depth_label(event)
    depth = event.get("mechanism_depth_km")
    if label == UNKNOWN_DEPTH and finite(depth) and depth > 0:
        return f"{APPROXIMATE} {depth:.0f} km{MECHANISM_SUFFIX}"
    return label


def located_depth_label(event):
    """depth_label from the hypocentre alone."""
    depth = event.get("depth_km")
    if event.get("depth_status") == "constrained" and finite(depth) and depth > 0:
        resolved = station_resolves(event, plausible_top(event, depth))
        return f"{depth:.1f} km" if resolved else UNKNOWN_DEPTH
    if very_shallow(event):
        if not station_resolves(event, VERY_SHALLOW_MAX_KM):
            return UNKNOWN_DEPTH
        # The profile cannot exclude the surface, so the value is approximate.
        if finite(depth) and depth >= SURFACE_KM:
            return f"{APPROXIMATE} {depth:.0f} km"
        return VERY_SHALLOW
    bound = upper_bound(event)
    if bound is not None and station_resolves(event, 0.0):
        return f"{UPPER_BOUND} {bound:g} km"
    return UNKNOWN_DEPTH


def depth_unresolved_reason(event):
    """Why a located depth is hidden, when the cause is station geometry."""
    if located_depth_label(event) != UNKNOWN_DEPTH:
        return None
    depth = event.get("depth_km")
    candidate = (
        event.get("depth_status") == "constrained" and finite(depth) and depth > 0
    ) or very_shallow(event) or upper_bound(event) is not None
    return "最近測站過遠，深度無法解析" if candidate else None


def depth_fields(event):
    """Depth label and, when station geometry hides the value, the reason."""
    fields = {"depth_display": depth_label(event)}
    if is_mechanism_label(fields["depth_display"]):
        fields["mechanism_depth_km"] = event["mechanism_depth_km"]
    note = depth_unresolved_reason(event)
    if note:
        fields["depth_note"] = note
    return fields


def preferred_magnitude(event):
    values = [m for m in event.get("magnitudes", []) if finite(m.get("value"))]
    ml = next((m for m in values if m.get("type") == "ML"), None)
    if ml is not None:
        return ml["value"], "ML"
    if event.get("magnitude_type") == "ML" and finite(event.get("magnitude")):
        return event["magnitude"], "ML"
    if finite(event.get("magnitude")):
        return event["magnitude"], event.get("magnitude_type") or "M"
    if values:
        return values[0]["value"], values[0].get("type") or "M"
    return None, None


def data_sources(event):
    """Waveform providers and networks behind a solution, kept after details expire."""
    if event.get("summary_only"):
        return event.get("data_sources")
    providers, networks = set(), set()
    for station in event.get("stations") or []:
        if not isinstance(station, dict):
            continue
        if station.get("source"):
            providers.add(str(station["source"]))
        network = str(station.get("id") or "").split(".")[0]
        if network:
            networks.add(network)
    if isinstance(event.get("gdms_enrichment"), dict):
        providers.add("gdms")
    if not providers and not networks:
        return None
    return dict(providers=sorted(providers), networks=sorted(networks))


def compact_event(event):
    result = {
        k: event[k]
        for k in (
            "id",
            "origin",
            "lat",
            "lon",
            "place",
            "quality_grade",
            "mode",
            "status",
            "revision",
            "review",
            "automatic_magnitude",
            "magnitude_method",
            "depth_status",
            "quality_reasons",
            "count",
            "phase_count",
            "p_count",
            "s_count",
            "gap_deg",
            "travel_model",
        )
        if k in event
    }
    result["summary_only"] = True
    # Residuals are dropped, so keep the distance the depth label depends on.
    nearest = nearest_station_km(event)
    if nearest is not None:
        result["nearest_station_km"] = nearest
    if finite(event.get("rms_s")):
        result["rms_s"] = event["rms_s"]
    magnitudes = [
        {
            key: (m[key] if key not in ("value", "uncertainty") or finite(m[key]) else None)
            for key in (
                "type",
                "value",
                "count",
                "method",
                "uncertainty",
                "saturation_risk",
                "reason",
            )
            if key in m
        }
        for m in event.get("magnitudes") or []
        if isinstance(m, dict)
    ]
    if magnitudes:
        result["magnitudes"] = magnitudes
    sources = data_sources(event)
    if sources:
        result["data_sources"] = sources
    enrichment = event.get("enrichment")
    if isinstance(enrichment, dict):
        result["enrichment"] = {
            key: enrichment[key]
            for key in ("source", "updated_at", "adopted_stations")
            if key in enrichment
        }
    result.update(depth_fields(event))
    gdms = event.get("gdms_enrichment")
    if isinstance(gdms, dict):
        result["gdms_enrichment"] = {
            key: gdms[key]
            for key in (
                "source",
                "updated_at",
                "previous_revision",
                "station_count",
                "files",
                "window",
                "location_changed",
            )
            if key in gdms
        }
    value, kind = preferred_magnitude(event)
    if value is not None:
        result.update(magnitude=value, magnitude_type=kind)
    if finite(event.get("depth_km")):
        result["depth_km"] = event["depth_km"]
    if shallow_range(event.get("depth_range_km")):
        result["depth_range_km"] = list(event["depth_range_km"])
    near = event.get("near_solution")
    if isinstance(near, dict) and "depth_range_km" in near:
        result["near_solution"] = {"depth_range_km": near["depth_range_km"]}
    return result


QUALITY_RANKS = {"A": 3, "B": 2, "C": 1, "D": 0}


# Stored P-Alert records are large; keep only each one's maximum, refreshed when the file changes.
_palert_maxima = {}


def palert_maximum(root, eid):
    """(label, index) of an event's stored P-Alert maximum intensity, or (None, None)."""
    from .palert import load_record, record_path, record_stamp

    path = record_path(root, eid) if root is not None else None
    # The record file and its manual station exclusions both change the maximum.
    stamp = record_stamp(root, eid) if path is not None else None
    if stamp is None:
        _palert_maxima.pop(path, None)
        return None, None
    cached = _palert_maxima.get(path)
    if cached is None or cached[0] != stamp:
        record = load_record(root, eid) or {}
        cached = stamp, (record.get("max_intensity"), record.get("max_intensity_index"))
        _palert_maxima[path] = cached
    return cached[1]


def catalogue(
    store, start, end, mode="live", status="located", exclude_no_magnitude=False, min_quality="all",
    min_magnitude=None, palert_root=None,
):
    floor = QUALITY_RANKS.get(min_quality)
    since = datetime.combine(start, time.min, TZ).timestamp()
    until = datetime.combine(end + timedelta(days=1), time.min, TZ).timestamp()
    clauses, params = ["origin>=?", "origin<?", visible_sql()], [since, until]
    if mode != "all":
        clauses.append("mode=?")
        params.append(mode)
    if status != "all":
        clauses.append("status=?")
        params.append(status)
    items = []
    daily, quality = Counter(), Counter()
    distribution = dict(under3=0, from3to4=0, from4to5=0, at_least5=0, unknown=0)
    largest = None
    summary_count = 0
    with store.connect() as db:
        for row in db.execute(
            "SELECT payload FROM events WHERE "
            + " AND ".join(clauses)
            + " ORDER BY origin DESC,id",
            params,
        ):
            event = json.loads(row["payload"])
            value, kind = preferred_magnitude(event)
            if (exclude_no_magnitude or min_magnitude is not None) and value is None:
                continue
            # Compare at the one decimal the page displays, so "≥3.0" keeps an event shown as 3.0.
            if min_magnitude is not None and math.floor(value * 10 + 0.5) / 10 < min_magnitude:
                continue
            # Ungraded events only appear when no quality floor is requested.
            if floor is not None and QUALITY_RANKS.get(event.get("quality_grade"), -1) < floor:
                continue
            item = {
                k: event.get(k)
                for k in (
                    "id",
                    "origin",
                    "lat",
                    "lon",
                    "place",
                    "quality_grade",
                    "status",
                    "mode",
                    "review",
                    "depth_status",
                    "quality_reasons",
                )
            }
            item.update(
                magnitude=value,
                magnitude_type=kind,
                depth_km=event.get("depth_km"),
                **depth_fields(event),
                summary_only=bool(event.get("summary_only")),
                # Published GDMS revision; summaries keep the provenance block.
                gdms_enriched=isinstance(event.get("gdms_enrichment"), dict),
            )
            item["palert_intensity"], item["palert_intensity_index"] = palert_maximum(
                palert_root, event.get("id")
            )
            items.append(item)
            day = datetime.fromtimestamp(event["origin"], TZ).date().isoformat()
            daily[day] += 1
            quality[event.get("quality_grade") or "unknown"] += 1
            summary_count += int(item["summary_only"])
            if value is None:
                distribution["unknown"] += 1
            else:
                key = (
                    "under3"
                    if value < 3
                    else "from3to4"
                    if value < 4
                    else "from4to5"
                    if value < 5
                    else "at_least5"
                )
                distribution[key] += 1
                if largest is None or value > largest["magnitude"]:
                    largest = item
    return dict(
        start=start.isoformat(),
        end=end.isoformat(),
        timezone="Asia/Taipei",
        mode=mode,
        status=status,
        min_quality=min_quality,
        min_magnitude=min_magnitude,
        total=len(items),
        with_magnitude=len(items) - distribution["unknown"],
        without_magnitude=distribution["unknown"],
        summary_count=summary_count,
        largest=largest,
        magnitude_counts=distribution,
        quality_counts=dict(quality),
        daily=[dict(date=day, count=count) for day, count in sorted(daily.items())],
        items=items,
    )
