"""review_activity detector.

Reports review count and rating when a Places SourceRecord has them cached.
Zero-cost — no network call, pure read of raw payload.
"""

from __future__ import annotations

from collections.abc import Iterable

from leadbeast.adapters.protocols import DetectorResult
from leadbeast.db.models import Confidence, EvidenceState


class ReviewActivityDetector:
    signal = "review_activity"
    version = "0.1.0"
    cost_cents = 0
    window_days = 30
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        src_records = business.get("source_records") or []
        if not isinstance(src_records, list):
            src_records = []

        for sr in src_records:
            if not isinstance(sr, dict):
                continue
            raw = sr.get("raw") if isinstance(sr.get("raw"), dict) else {}
            if sr.get("source_key") != "google_places":
                continue
            count = raw.get("user_ratings_total")
            rating = raw.get("rating")
            if isinstance(count, int):
                return [
                    DetectorResult(
                        signal=self.signal,
                        state=EvidenceState.OBSERVED_YES,
                        value={
                            "count": count,
                            "rating": rating,
                            "source": "google_places",
                        },
                        confidence=Confidence.HIGH,
                        detector_version=self.version,
                    )
                ]

        return [
            DetectorResult(
                signal=self.signal,
                state=EvidenceState.UNKNOWN,
                value={"reason": "no cached Places record with ratings"},
                confidence=Confidence.LOW,
                detector_version=self.version,
            )
        ]
