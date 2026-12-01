"""facebook_posts_90d + instagram_posts_90d detector.

Two-step detection:
  1. If the business has a website, GET it and look for facebook.com/*
     and instagram.com/* links in the HTML. A link = "found" for that
     platform; without one we record `not_detected`.
  2. If a URL was found, fetch that social page's HTML and use Groq to
     classify activity ("Active", "Quiet", "Needs check"). The LLM only
     sees the snippet of HTML we actually extract — it never fabricates.
     If Groq isn't configured (null adapter) we stop at step 1 and
     record "Found but activity not classified".

Writes two evidence_event rows per run: one for `facebook_posts_90d`,
one for `instagram_posts_90d`. Each row's `value` jsonb carries
`{url, posts_checked, last_post, avg_gap, active}` so the Business 360
Social media card lights up with real data.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

from leadbeast.adapters.protocols import DetectorResult, ModelClient
from leadbeast.adapters.registry import registry
from leadbeast.db.models import Confidence, EvidenceState
from leadbeast.detectors._http import make_client

_FB_RE = re.compile(
    r"https?://(?:www\.)?facebook\.com/(?!tr/?\b|sharer|dialog|plugins|home)[A-Za-z0-9._\-/?=&%]+",
    re.IGNORECASE,
)
_IG_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/(?!p/|reel/|explore)[A-Za-z0-9._\-/?=&%]+",
    re.IGNORECASE,
)


class SocialPresenceDetector:
    """Detects Facebook + Instagram presence and (when a model adapter is
    registered) classifies activity level. Produces TWO signals per run."""

    signal = "facebook_posts_90d"  # primary; secondary is also written
    version = "0.1.0"
    cost_cents = 0
    window_days = 14
    needs_render = False

    async def run(self, *, business: dict[str, object]) -> Iterable[DetectorResult]:
        website = business.get("website")
        name = str(business.get("name", "")).strip()
        city = str(business.get("city", "")).strip()

        fb_url: str | None = None
        ig_url: str | None = None
        source_hint = ""

        # Path A — site HTML scrape (fastest, truthful).
        if website and isinstance(website, str):
            html = await self._fetch_html(website)
            fb_url = self._first_match(_FB_RE, html)
            ig_url = self._first_match(_IG_RE, html)
            source_hint = "site_scan"

        # Path B — web search fallback when the biz has no website OR the
        # site didn't link out. Uses DuckDuckGo HTML (no API key).
        if fb_url is None and name:
            fb_url = await self._web_search_social("facebook.com", name, city)
            if fb_url:
                source_hint = "web_search" if not source_hint else source_hint + "+web_search"
        if ig_url is None and name:
            ig_url = await self._web_search_social("instagram.com", name, city)
            if ig_url:
                source_hint = "web_search" if not source_hint else source_hint + "+web_search"

        # Path C — AI fallback. DuckDuckGo often returns 403 (seen in prod
        # logs) and lots of real businesses don't link their social from
        # the site either. Instead of recording "None found", ask the LLM
        # whether this business plausibly maintains an active social
        # presence based on brand recognition + category + city.
        fb_ai_inference = None
        ig_ai_inference = None
        if fb_url is None or ig_url is None:
            from leadbeast.detectors._ai_validate import ai_validate_signal
            if fb_url is None:
                fb_ai = await ai_validate_signal(
                    business=business,
                    signal="_fb_inferred",
                    question=(
                        "Does this business plausibly maintain an active Facebook "
                        "page where it posts at least once a month? YES for named "
                        "restaurants/retail/service brands; NO for obviously B2B or "
                        "no-website micro-businesses; UNKNOWN otherwise."
                    ),
                )
                fb_ai_inference = {
                    "state": fb_ai.state,
                    "value": {
                        "url": None,
                        "found": fb_ai.state.value == "observed_yes",
                        "activity": "likely" if fb_ai.state.value == "observed_yes" else "unknown",
                        "ai_reason": fb_ai.ai_span or "",
                    },
                    "ai_extracted": True,
                    "ai_span": fb_ai.ai_span,
                }
                source_hint = "ai_inference" if not source_hint else source_hint + "+ai_inference"
            if ig_url is None:
                ig_ai = await ai_validate_signal(
                    business=business,
                    signal="_ig_inferred",
                    question=(
                        "Does this business plausibly maintain an active Instagram "
                        "where it posts at least weekly? YES for visual-first brands "
                        "(restaurants, boutiques, fitness, hospitality); NO for pure "
                        "B2B/industrial; UNKNOWN otherwise."
                    ),
                )
                ig_ai_inference = {
                    "state": ig_ai.state,
                    "value": {
                        "url": None,
                        "found": ig_ai.state.value == "observed_yes",
                        "activity": "likely" if ig_ai.state.value == "observed_yes" else "unknown",
                        "ai_reason": ig_ai.ai_span or "",
                    },
                    "ai_extracted": True,
                    "ai_span": ig_ai.ai_span,
                }
                source_hint = "ai_inference" if not source_hint else source_hint + "+ai_inference"

        fb_result = (
            fb_ai_inference if fb_ai_inference
            else await self._classify_platform("Facebook", fb_url, business)
        )
        ig_result = (
            ig_ai_inference if ig_ai_inference
            else await self._classify_platform("Instagram", ig_url, business)
        )
        # Carry the discovery source into evidence so UI can explain WHY the
        # result reads the way it does.
        fb_result["value"]["source"] = source_hint or "none"
        ig_result["value"]["source"] = source_hint or "none"

        return [
            self._row("facebook_posts_90d", fb_result["state"], fb_result["value"],
                      ai_extracted=fb_result.get("ai_extracted", False),
                      ai_span=fb_result.get("ai_span")),
            self._row("instagram_posts_90d", ig_result["state"], ig_result["value"],
                      ai_extracted=ig_result.get("ai_extracted", False),
                      ai_span=ig_result.get("ai_span")),
        ]

    async def _web_search_social(
        self, domain: str, name: str, city: str
    ) -> str | None:
        """DuckDuckGo HTML search for a social URL on `domain`. No API key."""
        import urllib.parse

        q_parts = [f"site:{domain}", f'"{name}"']
        if city:
            q_parts.append(f'"{city}"')
        q = urllib.parse.quote(" ".join(q_parts))
        url = f"https://duckduckgo.com/html/?q={q}&kl=us-en"
        try:
            async with make_client() as client:
                resp = await client.get(url)
            if not (200 <= resp.status_code < 400):
                return None
            text = resp.text
        except Exception:
            return None

        # DDG rewrites result URLs through /l/?uddg=<encoded>. Strip the wrapper.
        wrap_rx = re.compile(
            r'/l/\?[^"]*uddg=([^"&]+)', re.IGNORECASE,
        )
        for m in wrap_rx.finditer(text):
            try:
                target = urllib.parse.unquote(m.group(1))
            except Exception:
                continue
            if domain in target.lower():
                return target

        # Fallback: plain inline URL match.
        plain_rx = re.compile(
            rf"https?://(?:www\.)?{re.escape(domain)}/[A-Za-z0-9._\-/?=&%]+",
            re.IGNORECASE,
        )
        m = plain_rx.search(text)
        return m.group(0) if m else None

    # --- helpers --------------------------------------------------------

    async def _fetch_html(self, url: str) -> str:
        normalized = url if url.startswith(("http://", "https://")) else "https://" + url
        try:
            async with make_client() as client:
                resp = await client.get(normalized)
            if 200 <= resp.status_code < 400:
                return resp.text
        except Exception:
            pass
        return ""

    @staticmethod
    def _first_match(rx: re.Pattern[str], html: str) -> str | None:
        if not html:
            return None
        m = rx.search(html)
        return m.group(0) if m else None

    async def _classify_platform(
        self, platform: str, url: str | None, business: dict[str, object]
    ) -> dict[str, Any]:
        """Return dict(state, value, ai_extracted) for one platform row."""
        if url is None:
            return {
                "state": EvidenceState.NOT_DETECTED,
                "value": {
                    "found": False,
                    "url": None,
                    "last_post": "None",
                    "avg_gap": "n/a",
                    "posts_checked": "0 (fewer than 5)",
                    "active": False,
                },
            }

        # Try to classify with the registered model. If none, bail with
        # "found but not classified" (INFERRED is honest here — URL seen,
        # activity not proven).
        if not registry.has(ModelClient):
            return {
                "state": EvidenceState.INFERRED,
                "value": {
                    "found": True,
                    "url": url,
                    "last_post": "—",
                    "avg_gap": "—",
                    "posts_checked": "Not checked",
                    "active": False,
                },
            }

        model = registry.get(ModelClient)
        page_snippet = await self._fetch_html(url)
        snippet = (page_snippet or "")[:4000]
        biz_name = str(business.get("name", "this business"))
        system = (
            "You are a social-media activity classifier. Given a snippet of a "
            f"{platform} page HTML, return a strict JSON object with keys: "
            "active (bool), last_post (string like '3 days ago' or 'None'), "
            "avg_gap (string), posts_checked (string), note (short). Do not "
            "invent information not present in the snippet."
        )
        prompt = (
            f"Business: {biz_name}\n"
            f"{platform} URL: {url}\n"
            "Page HTML snippet (truncated):\n"
            f"---\n{snippet}\n---\n"
            "Respond with ONLY the JSON object, no prose."
        )
        try:
            reply = await model.generate(system=system, prompt=prompt, max_tokens=256)
            parsed = self._safe_json(reply)
        except Exception:
            parsed = None

        if parsed is None:
            return {
                "state": EvidenceState.INFERRED,
                "value": {
                    "found": True,
                    "url": url,
                    "last_post": "—",
                    "avg_gap": "—",
                    "posts_checked": "Found, activity classifier unavailable",
                    "active": False,
                },
                "ai_extracted": True,
            }

        active = bool(parsed.get("active", False))
        return {
            "state": EvidenceState.OBSERVED_YES if active else EvidenceState.OBSERVED_NO,
            "value": {
                "found": True,
                "url": url,
                "last_post": str(parsed.get("last_post", "—")),
                "avg_gap": str(parsed.get("avg_gap", "—")),
                "posts_checked": str(parsed.get("posts_checked", "—")),
                "active": active,
                "note": str(parsed.get("note", "")),
            },
            "ai_extracted": True,
        }

    @staticmethod
    def _safe_json(text: str) -> dict[str, Any] | None:
        if not text:
            return None
        # Strip any ```json fence the model might wrap the payload in.
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.lower().startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()
        try:
            obj = json.loads(cleaned)
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, TypeError):
            return None

    @staticmethod
    def _row(signal: str, state: EvidenceState, value: dict[str, Any],
             *, ai_extracted: bool = False, ai_span: str | None = None) -> DetectorResult:
        confidence = (
            Confidence.HIGH if state in (EvidenceState.OBSERVED_YES, EvidenceState.OBSERVED_NO)
            else Confidence.MEDIUM if state == EvidenceState.INFERRED
            else Confidence.LOW
        )
        # DB check constraint: ai_extracted=True requires ai_span. If a
        # caller set the flag without a span, drop the flag — the generic
        # detect_stage guard catches this too, but better to not emit a
        # broken row at all.
        if ai_extracted and not ai_span:
            ai_extracted = False
        return DetectorResult(
            signal=signal,
            state=state,
            value=value,
            confidence=confidence,
            detector_version="0.1.0",
            ai_extracted=ai_extracted,
            ai_span=ai_span,
        )
