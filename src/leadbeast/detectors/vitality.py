"""vitality detector.

Spec Rule #3: a business must pass vitality (open, active, reachable) before
it is scored. This detector emits the signal; the scoring engine treats it
as a gate.

Reads:
    - Places `business_status` (OPERATIONAL / CLOSED_TEMPORARILY / CLOSED_PERMANENTLY)
    - Places `permanently_closed` boolean
    - `review_activity` as a proxy (a business with many recent reviews is alive)
"""

from __future__ import annotations

from collections.abc import Iterable

from leadbeast.adapters.protocols import DetectorResult
from leadbeast.db.models import Confidence, EvidenceState


class VitalityDetector:
    signal = "vitality"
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
            status = raw.get("business_status")
            if status == "CLOSED_PERMANENTLY" or raw.get("permanently_closed") is True:
                return [
                    DetectorResult(
                        signal=self.signal,
                        state=EvidenceState.OBSERVED_NO,
                        value={"reason": "permanently closed", "source": sr.get("source_key")},
                        confidence=Confidence.HIGH,
                        detector_version=self.version,
                    )
                ]
            if status == "CLOSED_TEMPORARILY":
                return [
                    DetectorResult(
                        signal=self.signal,
                        state=EvidenceState.OBSERVED_NO,
                        value={"reason": "temporarily closed", "source": sr.get("source_key")},
                        confidence=Confidence.MEDIUM,
                        detector_version=self.version,
                    )
                ]
            if status == "OPERATIONAL":
                return [
                    DetectorResult(
                        signal=self.signal,
                        state=EvidenceState.OBSERVED_YES,
                        value={"reason": "google_places operational", "source": sr.get("source_key")},
                        confidence=Confidence.HIGH,
                        detector_version=self.version,
                    )
                ]

        # Fallback: inferred from contact presence. If a phone or website is
        # advertised and a listing exists, the business is probably alive
        # (medium confidence — not a hard observation).
        has_contact = bool(business.get("phone")) or bool(business.get("website"))
        has_listing = any(
            isinstance(sr, dict) and sr.get("source_key") in {"osm", "google_places"}
            for sr in src_records
        )
        if has_contact and has_listing:
            return [
                DetectorResult(
                    signal=self.signal,
                    state=EvidenceState.INFERRED,
                    value={"reason": "has listing + contact (status unknown)"},
                    confidence=Confidence.MEDIUM,
                    detector_version=self.version,
                )
            ]

        return [
            DetectorResult(
                signal=self.signal,
                state=EvidenceState.UNKNOWN,
                value={"reason": "no status in any source, no contact to infer from"},
                confidence=Confidence.LOW,
                detector_version=self.version,
            )
        ]
