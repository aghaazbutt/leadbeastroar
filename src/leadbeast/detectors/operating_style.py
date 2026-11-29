"""operating_style detector.

Classifies how the business runs (tech / mixed_tech / non_tech / unknown)
using ONLY non-marketing signals, per spec Rule #7:
    "Using marketing-gap signals here would be circular (a weak website
     would make a business look non-tech, which then explains the weak
     website)."

Signals we may use (all cached in SourceRecord.raw or Business fields):
    - Business email domain: own-domain (has own domain name) vs personal webmail
    - Presence of a booking widget hint (OSM tag `booking` or Places type)
    - Payment acceptance tags (OSM `payment:credit_cards`, `payment:online`)
    - Opening hours encoded on listing (structured vs none)

Signals we must NOT use (would make it circular):
    website_quality, marketing_activity, marketing_stack, listing_claimed,
    review activity.
"""

from __future__ import annotations

from collections.abc import Iterable

from leadbeast.adapters.protocols import DetectorResult
from leadbeast.db.models import Confidence, EvidenceState

_WEBMAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com",
    "aol.com", "icloud.com", "proton.me", "protonmail.com", "mail.com",
    "yandex.com", "msn.com",
}


class OperatingStyleDetector:
    signal = "operating_style"
    version = "0.1.0"
    cost_cents = 0
    window_days = 180
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        tech_points = 0
        non_tech_points = 0
        reasons: list[str] = []

        email = _str(business.get("email"))
        if email and "@" in email:
            domain = email.split("@", 1)[1].lower().strip()
            if domain in _WEBMAIL_DOMAINS:
                non_tech_points += 1
                reasons.append(f"email on webmail ({domain})")
            else:
                tech_points += 1
                reasons.append(f"email on own domain ({domain})")

        phone = _str(business.get("phone"))
        if phone and not email:
            non_tech_points += 1
            reasons.append("phone-only contact, no email")

        # SourceRecord-derived hints
        src_records = business.get("source_records") or []
        if not isinstance(src_records, list):
            src_records = []
        for sr in src_records:
            if not isinstance(sr, dict):
                continue
            raw = sr.get("raw") if isinstance(sr.get("raw"), dict) else {}
            tags = raw.get("tags") if isinstance(raw.get("tags"), dict) else {}
            # OSM payment:online / payment:credit_cards is a tech signal
            for k in tags:
                if k == "payment:online" and tags[k] == "yes":
                    tech_points += 1
                    reasons.append("accepts online payment")
                elif k.startswith("payment:credit_") and tags[k] == "yes":
                    tech_points += 1
                    reasons.append(f"accepts {k.split(':', 1)[1]}")
            # Opening hours in machine-readable OSM form implies some operational tooling
            if tags.get("opening_hours"):
                tech_points += 1
                reasons.append("machine-readable opening_hours on listing")

        if tech_points == 0 and non_tech_points == 0:
            return [
                DetectorResult(
                    signal=self.signal,
                    state=EvidenceState.UNKNOWN,
                    value={"reasons": ["no usable non-marketing signals"]},
                    confidence=Confidence.LOW,
                    detector_version=self.version,
                )
            ]

        if tech_points > non_tech_points:
            style = "tech"
        elif non_tech_points > tech_points:
            style = "non_tech"
        else:
            style = "mixed_tech"

        conf = Confidence.HIGH if abs(tech_points - non_tech_points) >= 2 else Confidence.MEDIUM

        return [
            DetectorResult(
                signal=self.signal,
                state=EvidenceState.INFERRED,
                value={
                    "style": style,
                    "tech_points": tech_points,
                    "non_tech_points": non_tech_points,
                    "reasons": reasons,
                },
                confidence=conf,
                detector_version=self.version,
            )
        ]


def _str(v: object) -> str:
    return v.strip() if isinstance(v, str) and v.strip() else ""
