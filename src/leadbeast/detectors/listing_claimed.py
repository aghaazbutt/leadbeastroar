"""listing_claimed detector.

The business has a map/directory listing if any SourceRecord with a
listing-type source_key is attached. Zero-cost — reads cached ingest data.

Note: "claimed" in OSM/Places sense means the listing *exists* and we know
its place_id / node id. True "owner-claimed" (GBP verified-owner) needs an
API we don't have on the free tier; this detector returns observed_yes for
listing presence and the operator can decide if that's enough.
"""

from __future__ import annotations

from collections.abc import Iterable

from leadbeast.adapters.protocols import DetectorResult
from leadbeast.db.models import Confidence, EvidenceState

_LISTING_SOURCES = {"google_places", "osm"}


class ListingClaimedDetector:
    signal = "listing_claimed"
    version = "0.1.0"
    cost_cents = 0
    window_days = 30
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        src_records = business.get("source_records") or []
        if not isinstance(src_records, list):
            src_records = []

        listing_urls: list[str] = []
        sources_matched: list[str] = []
        for sr in src_records:
            if not isinstance(sr, dict):
                continue
            sk = sr.get("source_key")
            if sk in _LISTING_SOURCES:
                sources_matched.append(str(sk))
                raw = sr.get("raw") if isinstance(sr.get("raw"), dict) else {}
                if sk == "google_places":
                    pid = raw.get("place_id") or sr.get("external_id")
                    if pid:
                        listing_urls.append(f"https://www.google.com/maps/place/?q=place_id:{pid}")
                elif sk == "osm":
                    eid = str(sr.get("external_id") or "")
                    if eid.startswith("node/"):
                        listing_urls.append(f"https://www.openstreetmap.org/{eid}")

        if sources_matched:
            return [
                DetectorResult(
                    signal=self.signal,
                    state=EvidenceState.OBSERVED_YES,
                    value={"sources": sources_matched, "urls": listing_urls[:3]},
                    confidence=Confidence.HIGH,
                    detector_version=self.version,
                )
            ]
        return [
            DetectorResult(
                signal=self.signal,
                state=EvidenceState.OBSERVED_NO,
                value={"reason": "no listing-type source record attached"},
                confidence=Confidence.MEDIUM,
                detector_version=self.version,
            )
        ]
