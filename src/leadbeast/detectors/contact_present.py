"""contact_present detector.

Observes whether we have a reachable contact channel (phone or email) for
the business. Zero-cost, reads the resolved business row.
"""

from __future__ import annotations

from collections.abc import Iterable

from leadbeast.adapters.protocols import DetectorResult
from leadbeast.db.models import Confidence, EvidenceState


class ContactPresentDetector:
    signal = "contact_present"
    version = "0.1.0"
    cost_cents = 0
    window_days = 90
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        phone = _str(business.get("phone"))
        email = _str(business.get("email"))
        channels = [c for c, v in (("phone", phone), ("email", email)) if v]
        if channels:
            return [
                DetectorResult(
                    signal=self.signal,
                    state=EvidenceState.OBSERVED_YES,
                    value={"channels": channels, "phone": phone, "email": email},
                    confidence=Confidence.HIGH,
                    detector_version=self.version,
                )
            ]
        return [
            DetectorResult(
                signal=self.signal,
                state=EvidenceState.OBSERVED_NO,
                value={"reason": "no phone or email on business"},
                confidence=Confidence.HIGH,
                detector_version=self.version,
            )
        ]


def _str(v: object) -> str:
    return v.strip() if isinstance(v, str) and v.strip() else ""
