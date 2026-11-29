"""Google Places SourceAdapter (legacy Nearby Search).

Uses `maps.googleapis.com/maps/api/place/nearbysearch/json`. The legacy API
is deprecated but still live and cheaper to call than the New Places API.
To upgrade later: enable "Places API (New)" in Google Cloud Console and
swap the endpoint + request shape.

Pricing: Nearby Search (Basic) is ~$32/1000 calls. Each call returns up to
20 results, so one record ≈ $0.0016 → 2 cents is a safe upper bound.

Expected query:
    {
        "lat": 31.5204,
        "lon": 74.3587,
        "radius_m": 5000,      # optional, default 5000, max 50000
        "type": "dentist",      # optional, Google Places type
        "keyword": "clinic",   # optional, free-text match
        "max_pages": 1,         # optional, 1..3 (20/40/60 results)
    }
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from decimal import Decimal

import httpx
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from leadbeast.adapters.protocols import HealthReport, SourceAdapter, SourceRecordIn
from leadbeast.config import get_settings

NEARBY_URL = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"


class GooglePlacesAdapter(SourceAdapter):
    key = "google_places"
    cost_cents_per_record = 2

    def __init__(self, timeout_s: float = 30.0) -> None:
        self._api_key = get_settings().google_places_api_key
        self._timeout = timeout_s

    async def fetch(self, *, query: dict[str, object]) -> AsyncIterator[SourceRecordIn]:
        if not self._api_key:
            return
            yield  # pragma: no cover

        lat = _as_float(query.get("lat"))
        lon = _as_float(query.get("lon"))
        if lat is None or lon is None:
            raise ValueError("google_places.fetch requires numeric 'lat' and 'lon'")

        radius_m = int(_as_float(query.get("radius_m")) or 5000)
        if radius_m > 50000:
            raise ValueError("Google Places caps radius at 50000 metres")

        max_pages = max(1, min(3, int(_as_float(query.get("max_pages")) or 1)))
        place_type = _opt(query.get("type"))
        keyword = _opt(query.get("keyword"))

        params: dict[str, str] = {
            "location": f"{lat},{lon}",
            "radius": str(radius_m),
            "key": self._api_key,
        }
        if place_type:
            params["type"] = place_type
        if keyword:
            params["keyword"] = keyword

        next_token: str | None = None
        for page in range(max_pages):
            if next_token:
                # Google requires a short delay after issuing next_page_token.
                await asyncio.sleep(2.0)
                page_params = {"key": self._api_key, "pagetoken": next_token}
            else:
                page_params = params

            data = await self._get(page_params)
            for p in data.get("results", []) or []:
                record = _place_to_record(p)
                if record is not None:
                    yield record

            next_token = data.get("next_page_token")
            if not next_token:
                break

    async def _get(self, params: dict[str, str]) -> dict[str, object]:
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=2, max=15),
            retry=retry_if_exception_type((httpx.HTTPError, httpx.TimeoutException)),
            reraise=True,
        ):
            with attempt:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.get(NEARBY_URL, params=params)
                    resp.raise_for_status()
                    data = resp.json()
        status = data.get("status")
        if status not in {"OK", "ZERO_RESULTS"}:
            raise RuntimeError(
                f"Places API error status={status} msg={data.get('error_message', '')}"
            )
        return data

    async def health(self) -> HealthReport:
        if not self._api_key:
            return HealthReport(key=self.key, status="off", detail="GOOGLE_PLACES_API_KEY unset")
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    NEARBY_URL,
                    params={
                        "location": "0,0",
                        "radius": "100",
                        "key": self._api_key,
                    },
                )
            if resp.status_code != 200:
                return HealthReport(
                    key=self.key,
                    status="degraded",
                    detail=f"places api returned {resp.status_code}",
                )
            status = resp.json().get("status")
            if status in {"OK", "ZERO_RESULTS"}:
                return HealthReport(key=self.key, status="healthy", detail="legacy places reachable")
            return HealthReport(
                key=self.key, status="degraded", detail=f"places status={status}"
            )
        except httpx.HTTPError as exc:
            return HealthReport(key=self.key, status="off", detail=str(exc))


def _place_to_record(p: dict[str, object]) -> SourceRecordIn | None:
    place_id = p.get("place_id")
    if not isinstance(place_id, str) or not place_id:
        return None
    name = p.get("name")
    if not isinstance(name, str) or not name.strip():
        return None

    geom = p.get("geometry") if isinstance(p.get("geometry"), dict) else {}
    loc = geom.get("location") if isinstance(geom, dict) else {}  # type: ignore[assignment]
    lat = _as_decimal(loc.get("lat")) if isinstance(loc, dict) else None
    lon = _as_decimal(loc.get("lng")) if isinstance(loc, dict) else None

    types = p.get("types") if isinstance(p.get("types"), list) else []
    category = str(types[0]) if types else None

    # Enriched fields for downstream detectors (review_activity, vitality).
    rating = p.get("rating") if isinstance(p.get("rating"), (int, float)) else None
    user_ratings_total = (
        int(p.get("user_ratings_total")) if isinstance(p.get("user_ratings_total"), (int, float)) else None
    )
    business_status = p.get("business_status") if isinstance(p.get("business_status"), str) else None
    opening_hours = p.get("opening_hours") if isinstance(p.get("opening_hours"), dict) else None
    price_level = p.get("price_level") if isinstance(p.get("price_level"), int) else None
    permanently_closed = bool(p.get("permanently_closed")) if "permanently_closed" in p else None

    return SourceRecordIn(
        source_key="google_places",
        external_id=place_id,
        name=name.strip(),
        website=None,
        phone=None,
        email=None,
        address=_opt(p.get("vicinity")),
        city=None,
        region=None,
        country=None,
        latitude=lat,
        longitude=lon,
        category=category,
        employee_count_est=None,
        raw={
            "place_id": place_id,
            "types": types,
            "rating": rating,
            "user_ratings_total": user_ratings_total,
            "business_status": business_status,
            "opening_hours": opening_hours,
            "price_level": price_level,
            "permanently_closed": permanently_closed,
        },
    )


def _as_float(v: object) -> float | None:
    if v is None:
        return None
    try:
        return float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _as_decimal(v: object) -> Decimal | None:
    f = _as_float(v)
    if f is None:
        return None
    return Decimal(str(f))


def _opt(v: object) -> str | None:
    if not isinstance(v, str):
        return None
    s = v.strip()
    return s or None
