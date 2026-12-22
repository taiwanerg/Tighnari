"""Versioned public read API (/api/v1) for other sites, projects and programs.

Unlike the dashboard endpoints, every field here is listed explicitly: internal
payload keys never leak, and renaming one does not break outside consumers.
Only located, visible, live events appear; replay and historical runs never do.
"""

from datetime import datetime, timezone
import hashlib
import json
import math

from fastapi import APIRouter, HTTPException, Query, Request, Response

from .records import APPROXIMATE, UNKNOWN_DEPTH, UPPER_BOUND, VERY_SHALLOW, is_mechanism_label
from .review import review_of
from .seo import event_path, public_base

API_VERSION = "1.0"
DISCLAIMER = (
    "Automatic research solutions from Tighnari SeisLOC; not official Central Weather "
    "Administration information. Not for early warning or safety decisions. Events are "
    "revised as data arrive; ML is preliminary until confirmed by review."
)
CACHE_SECONDS = 15


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _num(value, digits=None):
    if not _finite(value):
        return None
    return round(float(value), digits) if digits is not None else value


def _iso(timestamp):
    if not _finite(timestamp):
        return None
    moment = datetime.fromtimestamp(timestamp, timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _depth(event):
    """Public depth: a number only where the catalogue itself would print one."""
    label = event.get("depth_display")
    depth = _num(event.get("depth_km"), 1)
    if label == VERY_SHALLOW:
        quality, depth = "very_shallow", None
    elif not label or label == UNKNOWN_DEPTH:
        quality, depth = "unresolved", None
    elif is_mechanism_label(label):
        # Not a located depth: the centroid of the public CAP mechanism, published apart.
        quality, depth = "mechanism_centroid", None
    elif label.startswith(UPPER_BOUND):
        # The best fit runs shallow of the truth here; only the bound is published.
        quality, depth = "upper_bound", None
    elif label.startswith(APPROXIMATE):
        quality = "approximate"
    else:
        quality = "resolved"
    fields = dict(depth_km=depth, depth_quality=quality, depth_status=event.get("depth_status"))
    if quality == "upper_bound":
        fields["depth_max_km"] = _num(float(label[2:-3]), 1)
    if quality == "mechanism_centroid":
        fields["centroid_depth_km"] = _num(event.get("mechanism_depth_km"), 1)
    if event.get("depth_note"):
        fields["depth_note"] = event["depth_note"]
    return fields


def _magnitude(event, review_status):
    value = _num(event.get("magnitude"), 1)
    kind = event.get("magnitude_type") if value is not None else None
    count = next(
        (
            m.get("count")
            for m in event.get("magnitudes") or []
            if m.get("type") == kind and _finite(m.get("value"))
        ),
        None,
    )
    return dict(
        value=value,
        type=kind,
        station_count=count,
        # Station corrections for ML are pending; only a human-confirmed event is final.
        preliminary=value is not None and review_status != "confirmed",
    )


def summary_fields(event, base):
    """The stable catalogue record shared by list, detail and GeoJSON."""
    review_status = review_of(event).get("status")
    return dict(
        id=event["id"],
        revision=event.get("revision"),
        updated_at=_iso(event.get("saved_at")),
        origin_time=_iso(event.get("origin")),
        latitude=_num(event.get("lat"), 4),
        longitude=_num(event.get("lon"), 4),
        **_depth(event),
        magnitude=_magnitude(event, review_status),
        place=event.get("place"),
        quality=dict(
            grade=event.get("quality_grade"),
            reasons=list(event.get("quality_reasons") or []),
            station_count=event.get("count"),
            phase_count=event.get("phase_count"),
            rms_s=_num(event.get("rms_s"), 3),
        ),
        review_status=review_status,
        details_expired=bool(event.get("summary_only")),
        url=base + event_path(event["id"]),
    )


def _planes(rows):
    planes = []
    for row in rows or []:
        if isinstance(row, dict):
            row = (row.get("strike"), row.get("dip"), row.get("rake"))
        if isinstance(row, (list, tuple)) and len(row) == 3 and all(map(_finite, row)):
            planes.append(dict(zip(("strike", "dip", "rake"), (round(v, 1) for v in row))))
    return planes or None


def _mechanism(event):
    """The representative mechanism the event page shows, or None."""
    method = event.get("preferred_mechanism")
    if method == "regional_cmt":
        result = event.get("regional_cmt") or {}
        return dict(
            method="regional_cmt",
            nodal_planes=_planes(result.get("nodal_planes")),
            mw=_num(result.get("mw"), 2),
            centroid_depth_km=_num(result.get("centroid_depth_km"), 1),
            variance_reduction_pct=_num(result.get("vr_pct"), 1),
            station_count=result.get("station_count"),
        )
    if method == "first_motion":
        result = event.get("focal_mechanism") or {}
        return dict(
            method="first_motion",
            nodal_planes=_planes(result.get("nodal_planes")),
            quality_grade=result.get("quality_grade"),
            azimuth_gap_deg=_num(result.get("azimuth_gap_deg"), 1),
        )
    return None


def _intensity(event):
    digest = event.get("intensity")
    if not isinstance(digest, dict):
        return None
    # The strongest station's identity stays private; only the network-wide digest is public.
    return {
        key: digest.get(key)
        for key in ("scale", "max_intensity", "max_pga_gal", "felt_count", "station_count")
    } | dict(computed_at=_iso(digest.get("computed_at")))


def detail_fields(event, base):
    record = summary_fields(event, base)
    if event.get("summary_only"):
        return record
    depth_range = event.get("depth_range_km")
    record["location_uncertainty"] = dict(
        azimuthal_gap_deg=_num(event.get("gap_deg"), 1),
        horizontal_p90_km=_num(event.get("horizontal_resampling_p90_km"), 1),
        depth_range_km=(
            [_num(v, 1) for v in depth_range]
            if isinstance(depth_range, list) and len(depth_range) == 2
            else None
        ),
        nearest_station_km=_num(event.get("nearest_station_km"), 1),
    )
    record["magnitudes"] = [
        dict(type=m.get("type"), value=_num(m.get("value"), 2), station_count=m.get("count"))
        for m in event.get("magnitudes") or []
        if _finite(m.get("value"))
    ]
    record["mechanism"] = _mechanism(event)
    record["intensity"] = _intensity(event)
    return record


def feature(record):
    """GeoJSON Feature; depth stays in properties (RFC 7946 altitude is metres up)."""
    return dict(
        type="Feature",
        id=record["id"],
        geometry=(
            dict(type="Point", coordinates=[record["longitude"], record["latitude"]])
            if record["latitude"] is not None and record["longitude"] is not None
            else None
        ),
        properties={k: v for k, v in record.items() if k not in ("id", "latitude", "longitude")},
    )


def _respond(request, content, media_type):
    body = json.dumps(
        content, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
    tag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": f"public, max-age={CACHE_SECONDS}",
        "ETag": tag,
    }
    if tag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type=media_type, headers=headers)


def _base(request, configured):
    try:
        return public_base(request, configured)
    except ValueError:
        return str(request.base_url).rstrip("/")


def _timestamp(moment):
    if moment is None:
        return None
    if moment.tzinfo is None:  # Naive times are UTC, as in FDSN web services.
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


PUBLIC_SQL = "visible=1 AND mode='live' AND json_extract(payload,'$.status')='located'"


def create_router(store, settings, detail_source):
    """``detail_source(event)`` returns the app's enriched event (intensity, mechanism)."""
    router = APIRouter(prefix="/api/v1", tags=["public v1"])

    @router.get("/events")
    def events(
        request: Request,
        starttime: datetime | None = Query(None, description="ISO 8601; naive means UTC"),
        endtime: datetime | None = Query(None, description="ISO 8601; naive means UTC"),
        updated_after: datetime | None = Query(None, description="Revisions saved after this"),
        min_magnitude: float | None = Query(None, ge=-2, le=10, allow_inf_nan=False),
        min_quality: str | None = Query(None, pattern="^[ABC]$"),
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0, le=100_000),
        format: str = Query("json", pattern="^(json|geojson)$"),
    ):
        clauses, params = [PUBLIC_SQL], []
        if (since := _timestamp(starttime)) is not None:
            clauses.append("origin>=?")
            params.append(since)
        if (until := _timestamp(endtime)) is not None:
            clauses.append("origin<?")
            params.append(until)
        if since is not None and until is not None and since >= until:
            raise HTTPException(422, "starttime must be earlier than endtime")
        if (updated := _timestamp(updated_after)) is not None:
            clauses.append("json_extract(payload,'$.saved_at')>?")
            params.append(updated)
        if min_magnitude is not None:
            # Compare at the published one decimal, so 3.0 keeps an event shown as 3.0.
            clauses.append("round(json_extract(payload,'$.magnitude'),1)>=?")
            params.append(min_magnitude)
        if min_quality is not None:
            grades = "ABC"[: "ABC".index(min_quality) + 1]
            clauses.append(
                "json_extract(payload,'$.quality_grade') IN (%s)" % ",".join("?" * len(grades))
            )
            params.extend(grades)
        condition = " AND ".join(clauses)
        with store.connect() as db:
            db.execute("BEGIN")
            total = db.execute(
                "SELECT count(*) FROM event_summaries WHERE " + condition, params
            ).fetchone()[0]
            rows = db.execute(
                "SELECT payload FROM event_summaries WHERE " + condition
                + " ORDER BY origin DESC,event_order LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        base = _base(request, settings.public_url)
        records = [summary_fields(json.loads(row[0]), base) for row in rows]
        metadata = dict(
            api_version=API_VERSION,
            total=total,
            limit=limit,
            offset=offset,
            disclaimer=DISCLAIMER,
        )
        if format == "geojson":
            content = dict(
                type="FeatureCollection",
                metadata=metadata,
                features=[feature(r) for r in records],
            )
            return _respond(request, content, "application/geo+json")
        return _respond(request, dict(metadata=metadata, events=records), "application/json")

    @router.get("/events/{eid}")
    def event(
        request: Request,
        eid: str,
        format: str = Query("json", pattern="^(json|geojson)$"),
    ):
        current = store.get(eid)
        review = review_of(current or {})
        if (
            current is None
            or current.get("mode") != "live"
            or current.get("status") != "located"
            or review.get("deleted")
            or review.get("error")
        ):
            raise HTTPException(404, "event not found")
        record = detail_fields(detail_source(current), _base(request, settings.public_url))
        if format == "geojson":
            return _respond(request, feature(record), "application/geo+json")
        return _respond(
            request,
            dict(api_version=API_VERSION, disclaimer=DISCLAIMER, event=record),
            "application/json",
        )

    return router
