"""has_website detector.

Pure presence check over the resolved business row. No network call. The
Visibility Gap pack scores observed_no high (that is the whole target).
"""

from __future__ import annotations

from collections.abc import Iterable

from leadbeast.adapters.protocols import DetectorResult
from leadbeast.db.models import Confidence, EvidenceState


class HasWebsiteDetector:
    signal = "has_website"
    version = "0.1.0"
    cost_cents = 0
    window_days = 30
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        website = business.get("website")
        if website and isinstance(website, str) and website.strip():
            return [
                DetectorResult(
                    signal=self.signal,
                    state=EvidenceState.OBSERVED_YES,
                    value={"url": website.strip()},
                    confidence=Confidence.HIGH,
                    detector_version=self.version,
                )
            ]
        return [
            DetectorResult(
                signal=self.signal,
                state=EvidenceState.OBSERVED_NO,
                value={"reason": "no website on business or source records"},
                confidence=Confidence.HIGH,
                detector_version=self.version,
            )
        ]
