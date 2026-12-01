"""Google Places SourceAdapter (legacy Nearby Search + Details enrichment).

Nearby Search returns up to 20 results per page and never includes contact
info. To get phone/website/formatted_address we follow each result with a
Place Details call. Without this, every ingested business has phone=None
and the Dialer filter (`phone IS NOT NULL`) silently drops them all.

Pricing: Nearby Search (Basic) ~$32/1000; Details (Basic+Contact) ~$20/1000.
Combined ≈ 5 cents per record. Details calls are gated behind the
`enrich_details` flag (default True) so callers can opt out when they
only need location pins (e.g. the Map browse view, not ingest).

Expected query:
    {
        "lat": 31.5204,
        "lon": 74.3587,
        "radius_m": 5000,      # optional, default 5000, max 50000
        "type": "dentist",      # optional, Google Places type
        "keyword": "clinic",   # optional, free-text match
        "max_pages": 1,         # optional, 1..3 (20/40/60 results)
        "enrich_details": True, # optional, follow with Details calls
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
DETAILS_URL = "https://maps.googleapis.com/maps/api/place/details/json"

# Minimum field set we need for the Dialer + detectors to work. Basic fields
# are free of extra cost; Contact fields (website, phone) are ~$3/1000.
_DETAILS_FIELDS = (
    "place_id,name,formatted_address,address_component,geometry,types,"
    "business_status,"
    "website,formatted_phone_number,international_phone_number,"
    "opening_hours,url"
)

# How many Details calls to fire concurrently per Nearby page. 10 keeps us
# well under Google's 50 QPS default limit while being 10× faster than
# serial calls.
_DETAILS_CONCURRENCY = 10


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
        enrich = bool(query.get("enrich_details", True))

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

            data = await self._get(NEARBY_URL, page_params)
            results = data.get("results", []) or []

            # Build the base record from Nearby, then overlay Details per place
            # in parallel so we actually get phone/website/formatted_address.
            # Without this the Dialer filter (phone IS NOT NULL) drops every
            # ingested biz.
            details_map: dict[str, dict[str, object]] = {}
            if enrich and results:
                place_ids = [
                    p.get("place_id") for p in results
                    if isinstance(p.get("place_id"), str)
                ]
                details_map = await self._fetch_details_batch(place_ids)

            for p in results:
                record = _place_to_record(p, details_map.get(str(p.get("place_id"))))
                if record is not None:
                    yield record

            next_token = data.get("next_page_token")
            if not next_token:
                break

    async def _fetch_details_batch(
        self, place_ids: list[str]
    ) -> dict[str, dict[str, object]]:
        """Fan out Details calls with a concurrency cap. Failures per place
        are swallowed — a Details timeout shouldn't lose the Nearby record,
        just degrade it to no contact info."""
        sem = asyncio.Semaphore(_DETAILS_CONCURRENCY)
        out: dict[str, dict[str, object]] = {}

        async def _one(pid: str) -> None:
            async with sem:
                try:
                    data = await self._get(
                        DETAILS_URL,
                        {
                            "place_id": pid,
                            "fields": _DETAILS_FIELDS,
                            "key": self._api_key,
                        },
                    )
                    result = data.get("result")
                    if isinstance(result, dict):
                        out[pid] = result
                except Exception:  # noqa: BLE001
                    # Degrade silently — caller falls back to Nearby fields.
                    pass

        await asyncio.gather(*(_one(pid) for pid in place_ids))
        return out

    async def _get(self, url: str, params: dict[str, str]) -> dict[str, object]:
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=2, max=15),
            retry=retry_if_exception_type((httpx.HTTPError, httpx.TimeoutException)),
            reraise=True,
        ):
            with attempt:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.get(url, params=params)
                    resp.raise_for_status()
                    data = resp.json()
        status = data.get("status")
        if status not in {"OK", "ZERO_RESULTS", "NOT_FOUND"}:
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


def _place_to_record(
    p: dict[str, object],
    details: dict[str, object] | None = None,
) -> SourceRecordIn | None:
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

    # Contact + address come from the Details payload. Nearby never returns
    # them. Degrade to None if Details failed for this place.
    website: str | None = None
    phone: str | None = None
    address: str | None = _opt(p.get("vicinity"))
    city: str | None = None
    region: str | None = None
    country: str | None = None
    if details:
        website = _opt(details.get("website"))
        phone = _opt(details.get("formatted_phone_number")) or _opt(
            details.get("international_phone_number")
        )
        address = _opt(details.get("formatted_address")) or address
        city, region, country = _address_components_to_locality(
            details.get("address_components") or details.get("address_component")
        )
        # Override enrichment fields from Details if Nearby didn't have them.
        if business_status is None:
            business_status = (
                details.get("business_status")
                if isinstance(details.get("business_status"), str)
                else None
            )
        if opening_hours is None:
            det_hours = details.get("opening_hours")
            if isinstance(det_hours, dict):
                opening_hours = det_hours

    return SourceRecordIn(
        source_key="google_places",
        external_id=place_id,
        name=name.strip(),
        website=website,
        phone=phone,
        email=None,
        address=address,
        city=city,
        region=region,
        country=country,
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
            "google_maps_url": _opt(details.get("url")) if details else None,
        },
    )


def _address_components_to_locality(
    components: object,
) -> tuple[str | None, str | None, str | None]:
    """Reduce Google's address_components list to (city, region, country)."""
    if not isinstance(components, list):
        return None, None, None
    city: str | None = None
    region: str | None = None
    country: str | None = None
    for c in components:
        if not isinstance(c, dict):
            continue
        types = c.get("types") or []
        long_name = c.get("long_name") if isinstance(c.get("long_name"), str) else None
        short_name = c.get("short_name") if isinstance(c.get("short_name"), str) else None
        if "locality" in types or "postal_town" in types:
            city = city or long_name
        elif "sublocality" in types and city is None:
            city = long_name
        elif "administrative_area_level_1" in types:
            region = region or short_name or long_name
        elif "country" in types:
            country = country or short_name or long_name
    return city, region, country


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
