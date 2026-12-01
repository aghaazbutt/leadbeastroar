"""Map-pin ingest, as a reusable async op.

Extracted from `/ui/map/ingest` so the HTTP handler can defer the whole
thing to the Procrastinate worker instead of blocking for 30–60 s while
OSM Overpass + Google Places + per-place Details calls run inline.

Shape:

    counts = await run_map_ingest(
        session,
        lat=..., lng=..., radius_km=..., campaign_id=...,
        source="both", place_type=None,
    )
    # counts == {"new": 7, "enrolled": 18, "queued": 18}

The function owns no session lifecycle — the caller commits/rolls back.
The worker task wrapping it (pipeline.jobs.job_map_ingest) uses a fresh
SessionLocal() so a single ingest failure can't poison the HTTP session.
"""

from __future__ import annotations

import uuid
from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.orm import Session

from leadbeast.db.models import Campaign, SourceRecord


class MapIngestCounts(TypedDict):
    new: int
    enrolled: int
    queued: int


async def run_map_ingest(
    session: Session,
    *,
    lat: float,
    lng: float,
    radius_km: float,
    campaign_id: str,
    source: str = "both",
    place_type: str | None = None,
) -> MapIngestCounts:
    """Pull records from the chosen sources, merge, write SourceRecords,
    resolve businesses, queue the detect/score/draft pipeline per business.
    """
    from leadbeast.adapters.source.osm import OsmOverpassAdapter
    from leadbeast.adapters.source.places import GooglePlacesAdapter
    from leadbeast.ingest_merge import merge_streams
    from leadbeast.pipeline.stages import resolve_business

    campaign = session.execute(
        select(Campaign).where(Campaign.id == uuid.UUID(campaign_id))
    ).scalar_one_or_none()
    if campaign is None:
        raise ValueError(f"Campaign {campaign_id} not found")

    radius_m = int(max(100.0, min(50000.0, radius_km * 1000.0)))

    osm_query: dict[str, object] = {
        "lat": lat, "lon": lng, "radius_m": radius_m,
    }
    places_query: dict[str, object] = {
        "lat": lat, "lon": lng, "radius_m": radius_m,
        "max_pages": 3,
        "enrich_details": True,
    }
    if place_type:
        places_query["type"] = place_type

    streams = []
    if source in ("both", "osm"):
        streams.append(OsmOverpassAdapter().fetch(query=osm_query))
    if source in ("both", "places"):
        streams.append(GooglePlacesAdapter().fetch(query=places_query))

    merged = list(await merge_streams(*streams))

    new_count = 0
    business_ids: list[uuid.UUID] = []
    for rec in merged:
        existing = session.execute(
            select(SourceRecord).where(
                SourceRecord.source_key == rec.source_key,
                SourceRecord.external_id == rec.external_id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            # Already in DB from an earlier ingest — still enroll in the
            # current campaign so Opportunities populates.
            if existing.business_id is not None:
                business_ids.append(existing.business_id)
            continue
        sr = SourceRecord(
            source_key=rec.source_key,
            external_id=rec.external_id,
            raw={
                "name": rec.name,
                "website": rec.website,
                "phone": rec.phone,
                "email": rec.email,
                "address": rec.address,
                "city": rec.city,
                "region": rec.region,
                "country": rec.country,
                "category": rec.category,
                "latitude": str(rec.latitude) if rec.latitude is not None else None,
                "longitude": str(rec.longitude) if rec.longitude is not None else None,
                "employee_count_est": rec.employee_count_est,
            },
        )
        session.add(sr)
        session.flush()
        business_ids.append(resolve_business(session, source_record_id=sr.id))
        new_count += 1
    session.commit()

    queued = 0
    try:
        from leadbeast.pipeline.app import app as procrastinate_app
        from leadbeast.pipeline.jobs import job_detect, job_draft, job_score

        async with procrastinate_app.open_async():
            for bid in business_ids:
                run_id = str(uuid.uuid4())
                await job_detect.defer_async(
                    business_id=str(bid), campaign_id=campaign_id, run_id=run_id
                )
                await job_score.defer_async(
                    business_id=str(bid), campaign_id=campaign_id, run_id=run_id
                )
                await job_draft.defer_async(
                    business_id=str(bid), campaign_id=campaign_id, run_id=run_id
                )
                queued += 1
    except Exception:  # noqa: BLE001
        import structlog

        structlog.get_logger("map_ingest").warning(
            "pipeline_defer_failed", campaign_id=campaign_id
        )

    return {"new": new_count, "enrolled": len(business_ids), "queued": queued}
