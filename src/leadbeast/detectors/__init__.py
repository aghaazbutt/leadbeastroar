"""Signal detectors.

Each detector implements DetectorProtocol:
    signal:        str             — unique signal key written into evidence_event
    version:       str             — bump when logic changes, triggers golden re-eval
    cost_cents:    int             — 0 for offline, >0 for paid lookups
    window_days:   int             — freshness window for fold()
    needs_render:  bool            — True if HTML rendering (playwright, etc.) is needed

    run(business)  → Iterable[DetectorResult]

Rules:
  - No detector may call another detector (keeps the Protocol flat and testable).
  - Every detector has fixtures in tests/detectors/fixtures/<signal>/.
  - "No fixtures, no merge."
"""

from leadbeast.detectors.contact_present import ContactPresentDetector
from leadbeast.detectors.has_website import HasWebsiteDetector
from leadbeast.detectors.hours import BusinessHoursDetector
from leadbeast.detectors.https import HttpsPresentDetector
from leadbeast.detectors.listing_claimed import ListingClaimedDetector
from leadbeast.detectors.operating_style import OperatingStyleDetector
from leadbeast.detectors.reachability import WebsiteReachabilityDetector
from leadbeast.detectors.review_activity import ReviewActivityDetector
from leadbeast.detectors.vitality import VitalityDetector

ALL_DETECTORS: list[type] = [
    # Offline first — never make a network call, run in ms.
    HasWebsiteDetector,
    ListingClaimedDetector,
    ContactPresentDetector,
    OperatingStyleDetector,
    ReviewActivityDetector,
    VitalityDetector,
    # Website probes — only produce a useful observation when a website exists.
    WebsiteReachabilityDetector,
    HttpsPresentDetector,
    BusinessHoursDetector,
]

__all__ = [
    "ALL_DETECTORS",
    "BusinessHoursDetector",
    "ContactPresentDetector",
    "HasWebsiteDetector",
    "HttpsPresentDetector",
    "ListingClaimedDetector",
    "OperatingStyleDetector",
    "ReviewActivityDetector",
    "VitalityDetector",
    "WebsiteReachabilityDetector",
]
