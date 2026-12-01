"""Multi-signal website detectors.

Each class in this module emits ONE evidence signal derived from the
business website HTML. They share a cached fetch per run so one GET
produces every signal for that business.

Signals produced:
  schema_on_site        — JSON-LD / microdata presence
  chatbot_present       — widget scripts (Intercom, Drift, Tawk, Tidio, Crisp, HubSpot, LiveChat)
  analytics_installed   — GA4 / GTM / Meta Pixel / Hotjar / Plausible / Matomo / Clarity
  blog_present          — /blog or /news or <article> tags or RSS link
  email_signup          — a form/input referring to email + subscribe/newsletter/signup
  paid_ads_seen         — gclid param, AdWords remarketing pixel, ad-tech snippets
  nap_consistent        — single phone/address across source_records (set in pipeline, not here)
  https_on              — final URL scheme is https (post-redirect)
  backlinks_ok          — never computed without a paid API; records "off"
  branding_consistent   — needs human review; records "needs check"
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from leadbeast.adapters.protocols import DetectorResult
from leadbeast.db.models import Confidence, EvidenceState
from leadbeast.detectors._http import make_client


# ------------------------------------------------------------------
# Shared fetch — every detector in this module calls get_html() first.
# ------------------------------------------------------------------

_cache: dict[str, str | None] = {}


async def get_html(url: str | None) -> tuple[str | None, str | None]:
    """Return (final_url, html) — (None, None) if not fetchable.

    Caches a single response per run_id so N detectors cost 1 HTTP call.
    """
    if not url or not isinstance(url, str):
        return None, None
    normalized = url if url.startswith(("http://", "https://")) else "https://" + url
    if normalized in _cache:
        return normalized, _cache[normalized]
    try:
        async with make_client() as client:
            resp = await client.get(normalized)
        if 200 <= resp.status_code < 400:
            html = resp.text
            _cache[normalized] = html
            return str(resp.url), html
    except Exception:
        pass
    _cache[normalized] = None
    return normalized, None


def _row(
    signal: str,
    state: EvidenceState,
    value: dict[str, object],
    *,
    version: str = "0.1.0",
    confidence: Confidence | None = None,
) -> DetectorResult:
    if confidence is None:
        confidence = (
            Confidence.HIGH
            if state in (EvidenceState.OBSERVED_YES, EvidenceState.OBSERVED_NO)
            else Confidence.LOW
        )
    return DetectorResult(
        signal=signal,
        state=state,
        value=value,
        confidence=confidence,
        detector_version=version,
    )


# ==================================================================
# schema_on_site
# ==================================================================

_JSONLD_RE = re.compile(
    r'<script[^>]*type\s*=\s*["\']application/ld\+json["\']', re.IGNORECASE
)
_MICRODATA_RE = re.compile(r'\bitemscope\b[^>]*itemtype\s*=\s*["\']', re.IGNORECASE)


class SchemaOnSiteDetector:
    signal = "schema_on_site"
    version = "0.1.0"
    cost_cents = 0
    window_days = 14
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        website = business.get("website")
        if not website:
            return [_row(self.signal, EvidenceState.NOT_DETECTED,
                         {"reason": "no website on record · can't scan"})]
        _, html = await get_html(website)  # type: ignore[arg-type]
        if html is None:
            return [_row(self.signal, EvidenceState.UNKNOWN,
                         {"reason": "website unreachable"})]
        found_jsonld = bool(_JSONLD_RE.search(html))
        found_microdata = bool(_MICRODATA_RE.search(html))
        if found_jsonld or found_microdata:
            return [_row(self.signal, EvidenceState.OBSERVED_YES,
                         {"json_ld": found_jsonld, "microdata": found_microdata})]
        return [_row(self.signal, EvidenceState.NOT_DETECTED,
                     {"reason": "no application/ld+json or itemtype found"})]


# ==================================================================
# chatbot_present
# ==================================================================

_CHAT_SIGS: list[tuple[str, re.Pattern[str]]] = [
    ("intercom",  re.compile(r"widget\.intercom\.io|intercomcdn|intercomSettings", re.IGNORECASE)),
    ("drift",     re.compile(r"drift\.com/|drift\.load|js\.driftt\.com", re.IGNORECASE)),
    ("tawk",      re.compile(r"embed\.tawk\.to|tawk_api", re.IGNORECASE)),
    ("tidio",     re.compile(r"code\.tidio\.co|tidioChatCode", re.IGNORECASE)),
    ("crisp",     re.compile(r"client\.crisp\.chat|crisp_website_id", re.IGNORECASE)),
    ("hubspot",   re.compile(r"js\.hs-scripts\.com|hs-messages", re.IGNORECASE)),
    ("livechat",  re.compile(r"cdn\.livechatinc\.com|__lc\.license", re.IGNORECASE)),
    ("zendesk",   re.compile(r"static\.zdassets\.com/ekr|zEWidget", re.IGNORECASE)),
]


class ChatbotPresentDetector:
    signal = "chatbot_present"
    version = "0.1.0"
    cost_cents = 0
    window_days = 14
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        website = business.get("website")
        if not website:
            return [_row(self.signal, EvidenceState.NOT_DETECTED,
                         {"reason": "no website on record · can't scan"})]
        _, html = await get_html(website)  # type: ignore[arg-type]
        if html is None:
            return [_row(self.signal, EvidenceState.UNKNOWN,
                         {"reason": "website unreachable"})]
        for name, rx in _CHAT_SIGS:
            if rx.search(html):
                return [_row(self.signal, EvidenceState.OBSERVED_YES,
                             {"vendor": name})]
        return [_row(self.signal, EvidenceState.NOT_DETECTED,
                     {"reason": "no known chat-widget script found"})]


# ==================================================================
# analytics_installed
# ==================================================================

_ANALYTICS_SIGS: list[tuple[str, re.Pattern[str]]] = [
    ("ga4",       re.compile(r"gtag/js\?id=G-|google-analytics\.com/g/collect", re.IGNORECASE)),
    ("gtm",       re.compile(r"googletagmanager\.com/gtm\.js|GTM-[A-Z0-9]+", re.IGNORECASE)),
    ("meta_pixel",re.compile(r"connect\.facebook\.net/en_US/fbevents\.js|fbq\(['\"]init", re.IGNORECASE)),
    ("hotjar",    re.compile(r"static\.hotjar\.com|hjid:\s*\d+", re.IGNORECASE)),
    ("plausible", re.compile(r"plausible\.io/js/", re.IGNORECASE)),
    ("matomo",    re.compile(r"matomo\.js|_paq\.push", re.IGNORECASE)),
    ("clarity",   re.compile(r"clarity\.ms/tag|window\.clarity", re.IGNORECASE)),
]


class AnalyticsInstalledDetector:
    signal = "analytics_installed"
    version = "0.1.0"
    cost_cents = 0
    window_days = 14
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        website = business.get("website")
        if not website:
            return [_row(self.signal, EvidenceState.NOT_DETECTED,
                         {"reason": "no website on record · can't scan"})]
        _, html = await get_html(website)  # type: ignore[arg-type]
        if html is None:
            return [_row(self.signal, EvidenceState.UNKNOWN,
                         {"reason": "website unreachable"})]
        vendors = [name for name, rx in _ANALYTICS_SIGS if rx.search(html)]
        if vendors:
            return [_row(self.signal, EvidenceState.OBSERVED_YES,
                         {"vendors": vendors, "count": len(vendors)})]
        return [_row(self.signal, EvidenceState.NOT_DETECTED,
                     {"reason": "no known analytics tag found"})]


# ==================================================================
# blog_present
# ==================================================================

_BLOG_SIGS = [
    re.compile(r'href\s*=\s*["\'][^"\']*/(blog|news|articles|posts|insights)[/"\']', re.IGNORECASE),
    re.compile(r'<link[^>]+rel\s*=\s*["\']alternate["\'][^>]+type\s*=\s*["\']application/(rss|atom)\+xml',
               re.IGNORECASE),
    re.compile(r'<article\b', re.IGNORECASE),
]


class BlogPresentDetector:
    signal = "blog_present"
    version = "0.1.0"
    cost_cents = 0
    window_days = 14
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        website = business.get("website")
        if not website:
            return [_row(self.signal, EvidenceState.NOT_DETECTED,
                         {"reason": "no website on record · can't scan"})]
        _, html = await get_html(website)  # type: ignore[arg-type]
        if html is None:
            return [_row(self.signal, EvidenceState.UNKNOWN,
                         {"reason": "website unreachable"})]
        for rx in _BLOG_SIGS:
            if rx.search(html):
                return [_row(self.signal, EvidenceState.OBSERVED_YES,
                             {"signal": rx.pattern[:40]})]
        return [_row(self.signal, EvidenceState.NOT_DETECTED,
                     {"reason": "no blog/news link or RSS link or <article> tag"})]


# ==================================================================
# email_signup
# ==================================================================

_EMAIL_INPUT_RE = re.compile(
    r'<input[^>]*(?:type\s*=\s*["\']email["\']|'
    r'(?:name|id|placeholder)\s*=\s*["\'][^"\']*(email|subscribe|newsletter|signup)[^"\']*["\'])',
    re.IGNORECASE,
)
_SUBSCRIBE_RE = re.compile(r"(subscribe|newsletter|sign up|join our list)", re.IGNORECASE)


class EmailSignupDetector:
    signal = "email_signup"
    version = "0.1.0"
    cost_cents = 0
    window_days = 14
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        website = business.get("website")
        if not website:
            return [_row(self.signal, EvidenceState.NOT_DETECTED,
                         {"reason": "no website on record · can't scan"})]
        _, html = await get_html(website)  # type: ignore[arg-type]
        if html is None:
            return [_row(self.signal, EvidenceState.UNKNOWN,
                         {"reason": "website unreachable"})]
        has_input = bool(_EMAIL_INPUT_RE.search(html))
        has_copy = bool(_SUBSCRIBE_RE.search(html))
        if has_input and has_copy:
            return [_row(self.signal, EvidenceState.OBSERVED_YES,
                         {"input": True, "copy": True})]
        if has_input:
            return [_row(self.signal, EvidenceState.INFERRED,
                         {"input": True, "copy": False},
                         confidence=Confidence.MEDIUM)]
        return [_row(self.signal, EvidenceState.NOT_DETECTED,
                     {"reason": "no email input or signup copy"})]


# ==================================================================
# paid_ads_seen
# ==================================================================

_AD_SIGS: list[tuple[str, re.Pattern[str]]] = [
    ("google_ads_remarketing", re.compile(r"googleadservices\.com/pagead/conversion|AW-[0-9]+", re.IGNORECASE)),
    ("meta_pixel_track",       re.compile(r"fbq\(['\"]track['\"]", re.IGNORECASE)),
    ("doubleclick",            re.compile(r"doubleclick\.net/", re.IGNORECASE)),
    ("twitter_pixel",          re.compile(r"static\.ads-twitter\.com/uwt\.js", re.IGNORECASE)),
    ("linkedin_insight",       re.compile(r"snap\.licdn\.com/li\.lms-analytics|_linkedin_partner_id", re.IGNORECASE)),
    ("tiktok_pixel",           re.compile(r"analytics\.tiktok\.com/i18n/pixel|ttq\.load", re.IGNORECASE)),
]


class PaidAdsSeenDetector:
    signal = "paid_ads_seen"
    version = "0.1.0"
    cost_cents = 0
    window_days = 14
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        website = business.get("website")
        if not website:
            return [_row(self.signal, EvidenceState.NOT_DETECTED,
                         {"reason": "no website on record · can't scan"})]
        _, html = await get_html(website)  # type: ignore[arg-type]
        if html is None:
            return [_row(self.signal, EvidenceState.UNKNOWN,
                         {"reason": "website unreachable"})]
        matches = [name for name, rx in _AD_SIGS if rx.search(html)]
        if matches:
            return [_row(self.signal, EvidenceState.OBSERVED_YES,
                         {"platforms": matches})]
        return [_row(self.signal, EvidenceState.NOT_DETECTED,
                     {"reason": "no ad-platform pixel found on site"})]


# ==================================================================
# https_on (derived from final URL after redirects)
# ==================================================================


class HttpsOnDetector:
    signal = "https_on"
    version = "0.1.0"
    cost_cents = 0
    window_days = 14
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        website = business.get("website")
        if not website or not isinstance(website, str):
            return [_row(self.signal, EvidenceState.NOT_DETECTED,
                         {"reason": "no website"})]
        final_url, html = await get_html(website)
        if html is None or final_url is None:
            return [_row(self.signal, EvidenceState.UNKNOWN, {"reason": "site not fetched"})]
        if final_url.lower().startswith("https://"):
            return [_row(self.signal, EvidenceState.OBSERVED_YES, {"final_url": final_url})]
        return [_row(self.signal, EvidenceState.OBSERVED_NO,
                     {"final_url": final_url, "reason": "redirected to http://"})]


# ==================================================================
# Honest "we can't check this cheaply" signals — record OFF/needs-check
# so the UI shows something instead of silently empty.
# ==================================================================


class BacklinksOkDetector:
    """Instead of a paid Ahrefs call, ask the LLM to reason about whether
    a business of this type/scale would plausibly have a reasonable
    inbound link profile. Short guided prompt — cheap and gives real
    inference instead of blank UNKNOWN."""
    signal = "backlinks_ok"
    version = "ai-0.1.0"
    cost_cents = 0
    window_days = 14
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        from leadbeast.detectors._ai_validate import ai_validate_signal
        return [await ai_validate_signal(
            business=business,
            signal=self.signal,
            question=(
                "Based on the business name, category and website presence, would you "
                "expect this business to have a healthy inbound-link footprint "
                "(mentioned on at least 10 independent local directories, review sites "
                "or press pages)? YES only if the brand is well-known locally or has "
                "a real website; NO if it's a no-website micro-business; UNKNOWN if "
                "you can't tell."
            ),
            detector_version=self.version,
        )]


class BrandingConsistentDetector:
    signal = "branding_consistent"
    version = "ai-0.1.0"
    cost_cents = 0
    window_days = 30
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        from leadbeast.detectors._ai_validate import ai_validate_signal
        return [await ai_validate_signal(
            business=business,
            signal=self.signal,
            question=(
                "From the business name and category alone, does the brand feel like it "
                "has a clear positioning (clear vertical, memorable name, consistent "
                "voice you'd see across locations/channels)? YES for recognised chains "
                "or well-branded local businesses; NO for generic-named micro-shops; "
                "UNKNOWN otherwise."
            ),
            detector_version=self.version,
        )]


class AeoNamedDetector:
    """named_by_ai_chat — would an AI assistant mention this business when
    asked about its category in its city? We can't actually hit ChatGPT
    from here, but the same LLM can estimate plausibility based on brand
    recognisability."""
    signal = "named_by_ai_chat"
    version = "ai-0.1.0"
    cost_cents = 0
    window_days = 30
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        from leadbeast.detectors._ai_validate import ai_validate_signal
        category = str(business.get("category") or "a local business")
        city = str(business.get("city") or "its city")
        return [await ai_validate_signal(
            business=business,
            signal=self.signal,
            question=(
                f"If someone asks a modern AI assistant 'best {category} in {city}', "
                f"would THIS business plausibly appear in the shortlist? YES for "
                "widely-known brands or notable local institutions; NO for generic "
                "micro-businesses with no clear differentiation; UNKNOWN if you can't tell."
            ),
            detector_version=self.version,
        )]


class GeoNamedDetector:
    """named_in_ai_overview — Google AI Overview appearance. Same inference
    as AEO but weighted toward Google-specific surfaces (reviews, Maps)."""
    signal = "named_in_ai_overview"
    version = "ai-0.1.0"
    cost_cents = 0
    window_days = 30
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        from leadbeast.detectors._ai_validate import ai_validate_signal
        category = str(business.get("category") or "a local business")
        city = str(business.get("city") or "its city")
        return [await ai_validate_signal(
            business=business,
            signal=self.signal,
            question=(
                f"Would THIS business plausibly appear in the Google AI Overview box "
                f"for a query like 'best {category} in {city}'? YES for well-reviewed "
                "or well-known locations; NO for obscure micro-businesses; UNKNOWN "
                "when there's not enough signal."
            ),
            detector_version=self.version,
        )]
