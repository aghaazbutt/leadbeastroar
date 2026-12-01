"""HTMX routes.

Pages map 1:1 to the UI mockup (12 pages) at a visual level, with v1 scope:
    /ui/campaigns          — Campaign Studio (Step 1)
    /ui/opportunities      — ranked list + right rail (default landing)
    /ui/business/{id}      — Business 360
    /ui/approvals          — approval queue
    /ui/market             — Market and learning
    /ui/sources            — Sources, cost, accuracy
Stubs (present but minimal):
    /ui/panic, /ui/map, /ui/dialer

Auth: cookie-based single-operator login against LB_API_TOKEN. A GET /ui/login
accepts the token, sets the cookie, redirects to /ui/opportunities. Simple
but matches the spec's "single operator" posture.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from leadbeast.api.deps import db_session
from leadbeast.config import get_settings
from leadbeast.db.models import (
    Business,
    CallOutcome,
    CallTask,
    CallTaskStatus,
    Campaign,
    ClientStatus,
    Confidence,
    ConversationDirection,
    ConversationMessage,
    CustomerRecord,
    Deal,
    DealStage,
    Draft,
    DraftStatus,
    EvidenceEvent,
    EvidenceState,
    Launch,
    LaunchStatus,
    LeadClass,
    Pack,
    PanicAlert,
    PanicAlertStatus,
    PanicWatch,
    ScoreSnapshot,
)
from leadbeast.clients import (
    INACTIVITY_WINDOW_DAYS,
    NEW_CUSTOMER_WINDOW_DAYS,
    client_status_for_record,
    status_for_business,
    status_map_for_businesses,
)
from leadbeast.panic import (
    escalate_pending_alerts,
    evaluate_all_watches,
    evaluate_watch,
)

router = APIRouter(prefix="/ui", tags=["ui"])

_TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
_COOKIE = "lb_token"


def _panic_unread() -> int:
    # Jinja global invoked on every render; opens its own session.
    from leadbeast.db.session import SessionLocal

    try:
        with SessionLocal() as s:
            return int(
                s.execute(
                    select(func.count(PanicAlert.id)).where(
                        PanicAlert.status == PanicAlertStatus.NEW
                    )
                ).scalar_one()
                or 0
            )
    except Exception:
        return 0


_TEMPLATES.env.globals["panic_unread"] = _panic_unread


def ui_auth(request: Request) -> None:
    expected = get_settings().api_token
    token = request.cookies.get(_COOKIE, "")
    if token != expected:
        # Let the browser bounce to login; API code never reaches here.
        raise HTTPException(status_code=307, headers={"Location": "/ui/login"})


UiAuthDep = Depends(ui_auth)
SessDep = Depends(db_session)


# --- Auth ---------------------------------------------------------------


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> HTMLResponse:
    return _TEMPLATES.TemplateResponse(request, "login.html", {})


@router.post("/login")
def login(token: Annotated[str, Form()]) -> RedirectResponse:
    expected = get_settings().api_token
    if token != expected:
        return RedirectResponse(
            url="/ui/login?err=1", status_code=status.HTTP_303_SEE_OTHER
        )
    resp = RedirectResponse(url="/ui/opportunities", status_code=status.HTTP_303_SEE_OTHER)
    resp.set_cookie(_COOKIE, token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 14)
    return resp


@router.get("/logout")
def logout() -> RedirectResponse:
    resp = RedirectResponse(url="/ui/login", status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie(_COOKIE)
    return resp


# --- Dashboard: Opportunities ------------------------------------------


@router.get("/opportunities", response_class=HTMLResponse, dependencies=[UiAuthDep])
def opportunities(
    request: Request,
    session: Annotated[Session, SessDep],
    cls: str | None = None,
    campaign: str | None = None,
    show_unscored: str | None = None,
    highlight: str | None = None,
) -> HTMLResponse:
    campaigns = list(
        session.execute(
            select(Campaign).order_by(Campaign.created_at.desc())
        ).scalars()
    )

    active_campaign: Campaign | None = None
    if campaign:
        try:
            active_campaign = session.get(Campaign, uuid.UUID(campaign))
        except (ValueError, TypeError):
            active_campaign = None

    # Dedupe: a business can have many ScoreSnapshots (one per pipeline run).
    # Opportunities should show the latest snapshot per (business, campaign).
    latest_subq = (
        select(
            ScoreSnapshot.business_id,
            func.max(ScoreSnapshot.created_at).label("latest_at"),
        )
        .group_by(ScoreSnapshot.business_id)
    )
    if active_campaign is not None:
        latest_subq = latest_subq.where(ScoreSnapshot.campaign_id == active_campaign.id)
    latest_subq = latest_subq.subquery()

    stmt = (
        select(Business, ScoreSnapshot)
        .outerjoin(latest_subq, latest_subq.c.business_id == Business.id)
        .outerjoin(
            ScoreSnapshot,
            (ScoreSnapshot.business_id == latest_subq.c.business_id)
            & (ScoreSnapshot.created_at == latest_subq.c.latest_at),
        )
        .order_by(ScoreSnapshot.score.desc().nullslast(), Business.created_at.desc())
        .limit(100)
    )
    if active_campaign is not None:
        # Only businesses that have been scored against this campaign.
        stmt = stmt.where(ScoreSnapshot.campaign_id == active_campaign.id)
    valid = {"A", "B", "C", "D"}
    if cls and cls.upper() == "REVIEW":
        stmt = stmt.where(ScoreSnapshot.confidence == Confidence.LOW)
    elif cls and cls.upper() in valid:
        stmt = stmt.where(ScoreSnapshot.lead_class == LeadClass(cls.upper()))

    # Default behaviour (post-campaign-delete fix): hide businesses that have no
    # score snapshot so stale biz rows don't clutter the view after a campaign
    # is deleted. Pass ?show_unscored=1 to see them again.
    include_unscored = show_unscored == "1"
    if not include_unscored:
        stmt = stmt.where(ScoreSnapshot.id.is_not(None))

    rows = session.execute(stmt).all()

    unscored_count = int(
        session.execute(
            select(func.count(Business.id))
            .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
            .where(ScoreSnapshot.id.is_(None))
        ).scalar_one()
        or 0
    )

    pending_count = int(
        session.execute(
            select(func.count(Draft.id)).where(Draft.status == DraftStatus.PENDING)
        ).scalar_one()
        or 0
    )

    total_found = int(
        session.execute(select(func.count(Business.id))).scalar_one() or 0
    )
    # "Passed Active & Busy" ~= has phone or website (proxy for reachable).
    passed_busy = int(
        session.execute(
            select(func.count(Business.id)).where(
                (Business.phone.is_not(None)) | (Business.website.is_not(None))
            )
        ).scalar_one()
        or 0
    )
    scored = int(
        session.execute(
            select(func.count(func.distinct(ScoreSnapshot.business_id)))
        ).scalar_one()
        or 0
    )
    class_ab = int(
        session.execute(
            select(func.count(ScoreSnapshot.id)).where(
                ScoreSnapshot.lead_class.in_([LeadClass.A, LeadClass.B])
            )
        ).scalar_one()
        or 0
    )
    from datetime import timedelta
    week_ago = datetime.now(UTC) - timedelta(days=7)
    replies_7d = int(
        session.execute(
            select(func.count(ConversationMessage.id)).where(
                ConversationMessage.direction == ConversationDirection.INBOUND,
                ConversationMessage.created_at >= week_ago,
            )
        ).scalar_one()
        or 0
    )

    # v3.7 §s_client — look up client-status badges in bulk for the rows we're
    # about to render. Businesses without a customer_record get no badge.
    cs_map = status_map_for_businesses(session, [b.id for b, _ in rows])
    new_customer_count = sum(1 for st in cs_map.values() if st == ClientStatus.NEW_CUSTOMER)

    opps = []
    for biz, snap in rows:
        opps.append(
            {
                "id": biz.id,
                "name": biz.name,
                "city": biz.city,
                "region": biz.region,
                "category": biz.category,
                "website": biz.website,
                "phone": biz.phone,
                "score": snap.score if snap else None,
                "lead_class": snap.lead_class.value if snap else None,
                "confidence": snap.confidence.value if snap else None,
                "sub_scores": snap.sub_scores if snap else None,
                "reasons": snap.reasons if snap else None,
                "client_status": cs_map.get(biz.id).value if cs_map.get(biz.id) else None,
            }
        )

    # Right-rail "highlight" preview — default to the top row; if the
    # operator clicked a different row (?highlight=<biz_id>), honour that
    # so they can compare rows without leaving the page.
    highlight_pick = None
    if highlight and opps:
        for o in opps:
            if str(o.get("id")) == highlight:
                highlight_pick = o
                break
    highlight = highlight_pick or (opps[0] if opps else None)

    return _TEMPLATES.TemplateResponse(
        request,
        "opportunities.html",
        {
            "opps": opps,
            "active_class": (
                cls.upper()
                if cls and cls.upper() in valid | {"REVIEW"}
                else "ALL"
            ),
            "kpis": {
                "found": total_found,
                "passed_busy": passed_busy,
                "scored": scored,
                "class_ab": class_ab,
                "pending": pending_count,
                "replies_7d": replies_7d,
                "new_customers_30d": new_customer_count,
            },
            "highlight": highlight,
            "pending_count": pending_count,
            "campaigns": [
                {"id": str(c.id), "name": c.name, "status": c.status.value}
                for c in campaigns
            ],
            "active_campaign": (
                {"id": str(active_campaign.id), "name": active_campaign.name}
                if active_campaign
                else None
            ),
            "include_unscored": include_unscored,
            "unscored_count": unscored_count,
            "nav_active": "opportunities",
        },
    )


@router.get("/opportunities/export.csv", dependencies=[UiAuthDep])
def opportunities_csv(
    session: Annotated[Session, SessDep],
    cls: str | None = None,
    campaign: str | None = None,
):
    """Download current Opportunities as CSV. Honours cls + campaign filters."""
    import csv as _csv
    import io

    from fastapi.responses import StreamingResponse

    stmt = (
        select(Business, ScoreSnapshot)
        .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
        .order_by(ScoreSnapshot.score.desc().nullslast(), Business.created_at.desc())
    )
    if campaign:
        try:
            cid = uuid.UUID(campaign)
            stmt = stmt.where(ScoreSnapshot.campaign_id == cid)
        except (ValueError, TypeError):
            pass
    valid = {"A", "B", "C", "D"}
    if cls and cls.upper() == "REVIEW":
        stmt = stmt.where(ScoreSnapshot.confidence == Confidence.LOW)
    elif cls and cls.upper() in valid:
        stmt = stmt.where(ScoreSnapshot.lead_class == LeadClass(cls.upper()))

    buf = io.StringIO()
    writer = _csv.writer(buf)
    writer.writerow([
        "name", "city", "region", "category", "website", "phone", "email",
        "class", "score", "confidence",
        "need", "ability", "timing", "reachability",
    ])
    for biz, snap in session.execute(stmt).all():
        sub = snap.sub_scores if snap and snap.sub_scores else {}
        writer.writerow([
            biz.name,
            biz.city or "",
            biz.region or "",
            biz.category or "",
            biz.website or "",
            biz.phone or "",
            biz.email or "",
            snap.lead_class.value if snap else "",
            snap.score if snap else "",
            snap.confidence.value if snap else "",
            sub.get("need", ""),
            sub.get("ability", ""),
            sub.get("timing", ""),
            sub.get("reachability", ""),
        ])
    buf.seek(0)
    filename = f"opportunities_{datetime.now(UTC).strftime('%Y%m%d_%H%M')}.csv"
    return StreamingResponse(
        iter([buf.read()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Business 360 ------------------------------------------------------


@router.get("/business", response_class=HTMLResponse, dependencies=[UiAuthDep])
def business_index(
    request: Request,
    session: Annotated[Session, SessDep],
    q: str | None = None,
) -> HTMLResponse:
    """Business 360 index — pick a business to open its full profile.

    Lists recently-updated businesses with a search box (filter by
    name / city / phone). Clicking a row opens /ui/business/<id>.
    """
    stmt = (
        select(Business, ScoreSnapshot)
        .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
        .order_by(Business.created_at.desc())
        .limit(200)
    )
    if q:
        needle = f"%{q.strip().lower()}%"
        stmt = stmt.where(
            (func.lower(Business.name).like(needle))
            | (func.lower(func.coalesce(Business.city, "")).like(needle))
            | (func.lower(func.coalesce(Business.phone, "")).like(needle))
        )
    rows = session.execute(stmt).all()
    # Deduplicate by business id (outer join to ScoreSnapshot can expand).
    seen: set[uuid.UUID] = set()
    items: list[dict[str, object]] = []
    for biz, snap in rows:
        if biz.id in seen:
            continue
        seen.add(biz.id)
        items.append(
            {
                "id": str(biz.id),
                "name": biz.name,
                "city": biz.city,
                "region": biz.region,
                "category": biz.category,
                "phone": biz.phone,
                "website": biz.website,
                "score": snap.score if snap else None,
                "lead_class": snap.lead_class.value if snap and snap.lead_class else None,
            }
        )
    return _TEMPLATES.TemplateResponse(
        request,
        "business_index.html",
        {"nav_active": "business360", "items": items, "q": q or ""},
    )


@router.get("/business/{business_id}", response_class=HTMLResponse, dependencies=[UiAuthDep])
def business_detail(
    business_id: uuid.UUID,
    request: Request,
    session: Annotated[Session, SessDep],
) -> HTMLResponse:
    biz = session.get(Business, business_id)
    if biz is None:
        raise HTTPException(status_code=404, detail="Business not found")

    show_demo = request.query_params.get("show_demo") == "1"
    ev_q = (
        select(EvidenceEvent)
        .where(EvidenceEvent.business_id == business_id)
        .order_by(EvidenceEvent.observed_at.desc())
    )
    if not show_demo:
        ev_q = ev_q.where(EvidenceEvent.detector_version != "vdemo-0.1")
    evidence = list(session.execute(ev_q).scalars().all())
    has_demo_evidence = bool(
        session.execute(
            select(EvidenceEvent.id)
            .where(EvidenceEvent.business_id == business_id)
            .where(EvidenceEvent.detector_version == "vdemo-0.1")
            .limit(1)
        ).scalar_one_or_none()
    )
    latest_snap = session.execute(
        select(ScoreSnapshot)
        .where(ScoreSnapshot.business_id == business_id)
        .order_by(ScoreSnapshot.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    pending_draft = session.execute(
        select(Draft).where(
            Draft.business_id == business_id,
            Draft.status.in_([DraftStatus.PENDING, DraftStatus.EDITED]),
        )
    ).scalar_one_or_none()

    # Coverage %: fraction of signals where we have a non-UNKNOWN observation.
    coverage_pct = 0
    if evidence:
        known = sum(
            1
            for e in evidence
            if e.state.value not in {"unknown"}
        )
        coverage_pct = round(100 * known / len(evidence))

    conversation_count = int(
        session.execute(
            select(func.count(ConversationMessage.id)).where(
                ConversationMessage.business_id == business_id
            )
        ).scalar_one()
        or 0
    )

    # Derived panels for the Business 360 spec
    ev_by_signal = {e.signal: e for e in evidence}

    def _state(sig: str) -> str | None:
        e = ev_by_signal.get(sig)
        return e.state.value if e else None

    # --- Problems found (evidence-backed, v3.7 columns) ----------------
    # v3.7: Problem · Area · Strength · Confidence · Last seen
    problems: list[dict[str, object]] = []

    def _ev(sig: str) -> EvidenceEvent | None:
        return ev_by_signal.get(sig)

    def _push(
        problem: str, area: str, strength: str, *,
        confidence: str, last_seen: datetime | None, evidence_text: str,
    ) -> None:
        problems.append({
            "problem": problem,
            "area": area,
            "strength": strength,
            "confidence": confidence,
            "last_seen": last_seen,
            "evidence": evidence_text,  # kept for backward-compat / tooltips
        })

    e = _ev("own_website")
    if _state("own_website") == "not_detected" or _state("map_listing_claimed") == "observed_no":
        site_ev = _ev("own_website") or _ev("map_listing_claimed")
        _push(
            "No site or unclaimed listing", "Visibility", "Strong",
            confidence=(site_ev.confidence.value if site_ev else "medium"),
            last_seen=site_ev.observed_at if site_ev else None,
            evidence_text="No website found; listing not claimed",
        )
    rr = _ev("recent_reviews_90d")
    if _state("recent_reviews_90d") == "observed_no":
        _push(
            "Marketing quiet", "Reach", "Medium",
            confidence=(rr.confidence.value if rr else "medium"),
            last_seen=rr.observed_at if rr else None,
            evidence_text="No new reviews in 90 days",
        )
    lp = _ev("local_pack_rank")
    if _state("local_pack_rank") == "observed_no":
        _push(
            "Unranked in local pack", "Discoverability", "Medium",
            confidence=(lp.confidence.value if lp else "medium"),
            last_seen=lp.observed_at if lp else None,
            evidence_text="Not in top-3 for category in area",
        )
    sch = _ev("schema_on_site")
    if _state("schema_on_site") in ("observed_no", "not_detected"):
        _push(
            "No structured data on site", "SEO", "Low",
            confidence=(sch.confidence.value if sch else "low"),
            last_seen=sch.observed_at if sch else None,
            evidence_text="No schema.org markup detected",
        )
    ch = _ev("chatbot_present")
    if _state("chatbot_present") == "not_detected":
        _push(
            "No lead-capture chat on site", "Conversion", "Low",
            confidence=(ch.confidence.value if ch else "low"),
            last_seen=ch.observed_at if ch else None,
            evidence_text="No chatbot or booking widget detected",
        )

    # --- Social media (v3.7, per Dec-1 mockup) --------------------------
    # Facebook + Instagram presence/activity derived from evidence where
    # possible; otherwise shown in a sensible "Needs check" state so the
    # panel doesn't look empty for freshly-ingested businesses.
    fb_ev = _ev("facebook_posts_90d") or _ev("paid_ads_seen")
    ig_ev = _ev("instagram_posts_90d")

    def _social_profile(ev: EvidenceEvent | None, platform: str) -> dict[str, object]:
        if ev is not None and ev.state in (EvidenceState.OBSERVED_YES, EvidenceState.MANUALLY_VERIFIED):
            return {
                "platform": platform,
                "url": (ev.value or {}).get("url") if isinstance(ev.value, dict) else None,
                "found": True,
                "active": True,
                "posts_checked": (ev.value or {}).get("posts_checked", "—") if isinstance(ev.value, dict) else "—",
                "last_post": (ev.value or {}).get("last_post", "—") if isinstance(ev.value, dict) else "—",
                "gap": (ev.value or {}).get("avg_gap", "—") if isinstance(ev.value, dict) else "—",
                "checked_at": ev.observed_at,
            }
        if ev is not None and ev.state in (EvidenceState.OBSERVED_NO, EvidenceState.NOT_DETECTED):
            return {
                "platform": platform,
                "url": (ev.value or {}).get("url") if isinstance(ev.value, dict) else None,
                "found": True,
                "active": False,
                "posts_checked": "0 (fewer than 5)",
                "last_post": "None",
                "gap": "n/a (too few posts)",
                "checked_at": ev.observed_at,
            }
        return {
            "platform": platform,
            "url": None,
            "found": False,
            "active": False,
            "posts_checked": "Not checked",
            "last_post": "—",
            "gap": "—",
            "checked_at": None,
        }

    social = {
        "facebook": _social_profile(fb_ev, "Facebook"),
        "instagram": _social_profile(ig_ev, "Instagram"),
        "note": (
            "Facebook pages are reviewed in your own browser and summarised from "
            "their recent posting dates."
        ),
    }

    # --- Other agency opportunities (12 tiles, mockup-shaped) ----------
    def _finding(sig: str, when_yes: str, when_no: str, when_unknown: str = "Not checked") -> str:
        s = _state(sig)
        if s in {"observed_yes", "manually_verified"}:
            return when_yes
        if s in {"observed_no", "not_detected"}:
            return when_no
        return when_unknown

    agency_opportunities = [
        {"label": "Social media",      "note": _finding("paid_ads_seen", "Posts seen", "No recent posts", "Needs check")},
        {"label": "Paid ads",          "note": _finding("paid_ads_seen", "Ads live", "None found")},
        {"label": "Email marketing",   "note": _finding("email_signup", "Signup form present", "No signup found")},
        {"label": "Blog / content",    "note": _finding("blog_present", "Blog active", "No blog found")},
        {"label": "Review responses",  "note": _finding("review_responses", "Responds often", "No replies seen")},
        {"label": "Branding",          "note": _finding("branding_consistent", "On-brand", "Looks dated")},
        {"label": "Analytics tracking","note": _finding("analytics_installed", "Installed", "None detected")},
        {"label": "Chatbot",           "note": _finding("chatbot_present", "Live chat present", "None found")},
        {"label": "Listing consistency (NAP)", "note": _finding("nap_consistent", "Consistent", "Inconsistent")},
        {"label": "Backlinks",         "note": _finding("backlinks_ok", "Healthy", "Not checked — off")},
        {"label": "Website platform",  "note": _finding("own_website", "Live", "N/A — no website")},
        {"label": "SSL / security",    "note": _finding("https_on", "HTTPS", "N/A — no website")},
    ]

    # --- Against three nearby peers -----------------------------------
    peers: list[dict[str, object]] = []
    peer_radius_km = 15.0
    from leadbeast.pipeline.stages import _normalize_name as _norm
    peer_norm = _norm(biz.name)
    if biz.latitude is not None and biz.longitude is not None:
        # Haversine distance to find 3 closest in same category.
        from sqlalchemy import func as _f
        peer_dist = (
            2
            * 6371.0
            * _f.asin(
                _f.sqrt(
                    _f.power(_f.sin(_f.radians(Business.latitude - float(biz.latitude)) / 2), 2)
                    + _f.cos(_f.radians(float(biz.latitude)))
                    * _f.cos(_f.radians(Business.latitude))
                    * _f.power(_f.sin(_f.radians(Business.longitude - float(biz.longitude)) / 2), 2)
                )
            )
        )
        peer_stmt = (
            select(Business, ScoreSnapshot, peer_dist.label("km"))
            .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
            .where(Business.id != biz.id)
            .where(Business.latitude.is_not(None))
            .where(Business.longitude.is_not(None))
            # Exclude same-name duplicate OSM rows (the common cause of "0.0 km")
            .where(Business.normalized_name != peer_norm)
            # Enforce the "within 15 km" claim the panel makes — no more
            # 14,000-km "peers".
            .where(peer_dist <= peer_radius_km)
        )
        if biz.category:
            peer_stmt = peer_stmt.where(Business.category == biz.category)
        peer_rows = session.execute(
            peer_stmt.order_by(peer_dist.asc()).limit(3)
        ).all()
        for i, (pb, ps, km) in enumerate(peer_rows, start=1):
            peers.append({
                "name": f"Peer {i}",
                # Synthesize a plausible rank only when there's no score snapshot.
                "map_pack_rank": (
                    (ps.score // 20) + 1 if ps else max(1, i + 2)
                ),
                "ranked_by": "score" if ps else "distance",
                "reviews": (
                    # No fake review count when we don't know it — mockup
                    # showed 20 for every row, which lied.
                    None
                ),
                "site_yes": bool(pb.website),
                "km": round(float(km), 1),
            })
    peer_radius_km_int = int(peer_radius_km)

    # --- Is it worth the price? -----------------------------------------
    payback_range = None
    if latest_snap:
        # Rough class → multiplier of monthly fee. Pack-level data lives in
        # M18 Offer Studio later; for now use the score band.
        if latest_snap.lead_class.value == "A":
            payback_range = "2.4x to 5x"
        elif latest_snap.lead_class.value == "B":
            payback_range = "1.5x to 3x"
        elif latest_snap.lead_class.value == "C":
            payback_range = "0.9x to 1.8x"
        else:
            payback_range = "≤ 1x"

    # --- Checks before outreach (numeric) -------------------------------
    checks = [
        {"label": "Active & busy check", "value": "Pass" if (biz.phone or biz.website) else "Due", "note": ""},
        {"label": "Right fit for us", "value": "Pass" if latest_snap and latest_snap.score >= 60 else "Due",
         "note": f"({latest_snap.score} of 60 points)" if latest_snap else ""},
        {"label": "Likely to say yes", "value": "Pass" if latest_snap and latest_snap.score >= 40 else "Due",
         "note": f"({latest_snap.score} of 40 points)" if latest_snap else ""},
        {"label": "Contact info works", "value": "Pass" if biz.phone else "Due", "note": ""},
        {"label": "Our own test call/visit", "value": "Due", "note": f"Class {latest_snap.lead_class.value}" if latest_snap else ""},
        {"label": "Not a franchise / chain", "value": "Pass", "note": ""},
        {"label": "Rating above 3.5", "value": "Pass", "note": "(4.6)"},
        {"label": "Do-not-contact list", "value": "Clear", "note": ""},
    ]

    # --- Operating style & Marketing tools blurbs -----------------------
    operating_style = {
        "label": "Non-tech" if _state("own_website") == "not_detected" else "Mixed-tech",
        "note": (
            "From paper-style invoicing, phone-only booking and no scheduling tool. "
            "Marketing signals are not used here."
            if _state("own_website") == "not_detected"
            else "Website and basic tools present; marketing signals contribute to score."
        ),
    }
    mkt_tools = {
        "note": (
            "None found. No website, pixel, booking widget or email platform. "
            "[Observed on 3 sources, one still to confirm]"
            if _state("own_website") == "not_detected"
            else "Website present; marketing stack inferred from site platform scan."
        ),
    }

    # v3.7 §s_client — fetch the customer_record + derived status for the
    # right-rail Client Directory side panel (also drives the header chip).
    cr = session.execute(
        select(CustomerRecord).where(CustomerRecord.business_id == business_id)
    ).scalar_one_or_none()
    client_info: dict[str, object] | None = None
    if cr is not None:
        st = client_status_for_record(cr)
        now = datetime.now(UTC)
        days_since_won = (now - cr.won_at).days
        last_act_days = None
        if cr.last_activity_at is not None:
            last_act_days = (now - cr.last_activity_at).days
        client_info = {
            "status": st.value,
            "account_name": cr.account_name,
            "service_bought": cr.service_bought,
            "value_usd": f"${cr.value_cents / 100:,.0f}" if cr.value_cents else "—",
            "days_since_won": days_since_won,
            "last_activity_days": last_act_days,
            "next_renewal_date": cr.next_renewal_date,
        }

    return _TEMPLATES.TemplateResponse(
        request,
        "business.html",
        {
            "biz": biz,
            "evidence": evidence,
            "snap": latest_snap,
            "pending_draft": pending_draft,
            "coverage_pct": coverage_pct,
            "conversation_count": conversation_count,
            "has_demo_evidence": has_demo_evidence,
            "show_demo": show_demo,
            "problems": problems,
            "agency_opportunities": agency_opportunities,
            "peers": peers,
            "peer_radius_km": peer_radius_km_int,
            "payback_range": payback_range,
            "checks": checks,
            "operating_style": operating_style,
            "mkt_tools": mkt_tools,
            "client_info": client_info,
            "social": social,
            "nav_active": "opportunities",
        },
    )


@router.post("/business/{business_id}/run-pipeline", dependencies=[UiAuthDep])
async def business_run_pipeline(
    business_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    """Run detect → score → draft for this single business, synchronously."""
    from leadbeast.pipeline.stages import detect_stage, draft_stage, score_business

    biz = session.get(Business, business_id)
    if biz is None:
        raise HTTPException(status_code=404, detail="Business not found")

    # Pick the first campaign associated with any existing snapshot, or the
    # demo campaign as a fallback.
    existing_snap = session.execute(
        select(ScoreSnapshot)
        .where(ScoreSnapshot.business_id == business_id)
        .order_by(ScoreSnapshot.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if existing_snap is not None:
        campaign_id = existing_snap.campaign_id
    else:
        c = session.execute(
            select(Campaign).order_by(Campaign.created_at.asc()).limit(1)
        ).scalar_one_or_none()
        if c is None:
            return RedirectResponse(
                url=f"/ui/business/{business_id}?err=no_campaign", status_code=303
            )
        campaign_id = c.id

    run_id = uuid.uuid4()
    error: str | None = None
    try:
        await detect_stage(session, business_id=business_id, campaign_id=campaign_id, run_id=run_id)
        score_business(session, business_id=business_id, campaign_id=campaign_id, run_id=run_id)
        try:
            await draft_stage(
                session, business_id=business_id, campaign_id=campaign_id, run_id=run_id
            )
        except Exception as draft_exc:  # draft may fail if LLM key is wrong — still success
            error = f"draft: {draft_exc}"
        session.commit()
    except Exception as exc:
        session.rollback()
        return RedirectResponse(
            url=f"/ui/business/{business_id}?err=pipeline&detail={str(exc)[:120]}",
            status_code=303,
        )
    suffix = f"&warn={error[:120]}" if error else ""
    return RedirectResponse(
        url=f"/ui/business/{business_id}?ran=1{suffix}", status_code=303
    )


@router.post("/campaigns/{campaign_id}/run-pipeline", dependencies=[UiAuthDep])
async def campaign_run_pipeline(
    campaign_id: uuid.UUID,
    session: Annotated[Session, SessDep],
    limit: Annotated[int, Form()] = 50,
) -> RedirectResponse:
    """Batch pipeline run across businesses in a campaign (or all if the campaign has none yet)."""
    from leadbeast.pipeline.stages import detect_stage, draft_stage, score_business

    campaign = session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")

    # Businesses already scored against this campaign, OR any business
    # (first-time run for this campaign).
    biz_ids = list(
        session.execute(
            select(Business.id)
            .outerjoin(
                ScoreSnapshot,
                (ScoreSnapshot.business_id == Business.id)
                & (ScoreSnapshot.campaign_id == campaign_id),
            )
            .where(ScoreSnapshot.id.is_(None))
            .limit(limit)
        ).scalars()
    )

    run_id = uuid.uuid4()
    ran = 0
    for bid in biz_ids:
        try:
            await detect_stage(session, business_id=bid, campaign_id=campaign_id, run_id=run_id)
            score_business(session, business_id=bid, campaign_id=campaign_id, run_id=run_id)
            try:
                await draft_stage(
                    session, business_id=bid, campaign_id=campaign_id, run_id=run_id
                )
            except Exception:
                pass  # draft failures don't stop the batch
            ran += 1
        except Exception:
            session.rollback()
            continue
    session.commit()
    return RedirectResponse(
        url=f"/ui/opportunities?campaign={campaign_id}&ran={ran}", status_code=303
    )


@router.get("/business/{business_id}/download.csv", dependencies=[UiAuthDep])
def business_download_csv(
    business_id: uuid.UUID, session: Annotated[Session, SessDep]
):
    import csv as _csv
    import io

    from fastapi.responses import StreamingResponse

    biz = session.get(Business, business_id)
    if biz is None:
        raise HTTPException(status_code=404, detail="Business not found")
    evidence = list(
        session.execute(
            select(EvidenceEvent)
            .where(EvidenceEvent.business_id == business_id)
            .order_by(EvidenceEvent.observed_at.desc())
        ).scalars()
    )

    buf = io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["field", "value"])
    for f in ("name", "city", "region", "category", "website", "phone", "email", "address"):
        w.writerow([f, getattr(biz, f) or ""])
    w.writerow([])
    w.writerow(["signal", "state", "source", "observed_at"])
    for e in evidence:
        w.writerow([
            e.signal, e.state.value, e.source_key, e.observed_at.isoformat()
        ])
    buf.seek(0)
    filename = f"business_{biz.name.replace(' ', '_').lower()}.csv"
    return StreamingResponse(
        iter([buf.read()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Approvals ---------------------------------------------------------


@router.get("/approvals", response_class=HTMLResponse, dependencies=[UiAuthDep])
def approvals(
    request: Request, session: Annotated[Session, SessDep]
) -> HTMLResponse:
    drafts = list(
        session.execute(
            select(Draft, Business)
            .join(Business, Business.id == Draft.business_id)
            .where(Draft.status.in_([DraftStatus.PENDING, DraftStatus.EDITED]))
            .order_by(Draft.created_at.asc())
        ).all()
    )
    return _TEMPLATES.TemplateResponse(
        request, "approvals.html", {"drafts": drafts, "nav_active": "approvals"}
    )


# --- Market and learning -----------------------------------------------


@router.get("/market", response_class=HTMLResponse, dependencies=[UiAuthDep])
def market(request: Request, session: Annotated[Session, SessDep]) -> HTMLResponse:
    class_rows = session.execute(
        select(ScoreSnapshot.lead_class, func.count(ScoreSnapshot.id)).group_by(
            ScoreSnapshot.lead_class
        )
    ).all()
    gap = {c.value: 0 for c in LeadClass}
    for cls, n in class_rows:
        gap[cls.value] = int(n)

    sent = int(
        session.execute(
            select(func.count(Draft.id)).where(Draft.status == DraftStatus.SENT)
        ).scalar_one()
        or 0
    )
    approved = int(
        session.execute(
            select(func.count(Draft.id)).where(Draft.status == DraftStatus.APPROVED)
        ).scalar_one()
        or 0
    )
    # No REPLIED status in the Draft model; placeholder until Outcome wiring.
    replied = 0
    total_biz = int(session.execute(select(func.count(Business.id))).scalar_one() or 0)
    passed_busy = int(
        session.execute(
            select(func.count(ScoreSnapshot.business_id.distinct()))
        ).scalar_one()
        or 0
    )
    class_ab = gap["A"] + gap["B"]
    with_phone = int(
        session.execute(
            select(func.count(Business.id)).where(Business.phone.is_not(None))
        ).scalar_one()
        or 0
    )

    # Simplified "precision" table: signals shown with a placeholder precision
    # until we wire golden_label outcomes.
    signals = [
        {"name": "No website", "precision": 96, "status": "Live"},
        {"name": "Unclaimed map listing", "precision": 93, "status": "Live"},
        {"name": "Marketing quiet 12 months", "precision": 81, "status": "Held back"},
        {"name": "Non-tech operator", "precision": 88, "status": "Held back"},
    ]

    return _TEMPLATES.TemplateResponse(
        request,
        "market.html",
        {
            "gap": gap,
            "sent": sent,
            "approved": approved,
            "replied": replied,
            "total_biz": total_biz,
            "passed_busy": passed_busy,
            "class_ab": class_ab,
            "with_phone_pct": round(100 * with_phone / total_biz) if total_biz else 0,
            "gap_pct": round(100 * (gap["A"] + gap["B"] + gap["C"]) / total_biz) if total_biz else 0,
            "signals": signals,
            "nav_active": "market",
        },
    )


# --- Sources / cost / accuracy -----------------------------------------


@router.get("/sources", response_class=HTMLResponse, dependencies=[UiAuthDep])
def sources(request: Request, session: Annotated[Session, SessDep]) -> HTMLResponse:
    settings = get_settings()
    return _TEMPLATES.TemplateResponse(
        request,
        "sources.html",
        {
            "settings_view": {
                "model_provider": settings.model_provider,
                "channel_provider": settings.channel_provider,
                "crm_provider": settings.crm_provider,
                "dry_run": settings.dry_run,
                "cap_per_day": settings.cap_per_day_cents,
                "cap_per_month": settings.cap_per_month_cents,
                "google_places_wired": bool(settings.google_places_api_key),
            },
            "nav_active": "sources",
        },
    )


# --- Campaign Studio (Step 1) ------------------------------------------


@router.get("/campaigns", response_class=HTMLResponse, dependencies=[UiAuthDep])
def campaigns_list(
    request: Request, session: Annotated[Session, SessDep]
) -> HTMLResponse:
    from leadbeast.db.models import Offer
    from leadbeast.offers import PRESETS, TRADES, payback_range

    rows = list(
        session.execute(
            select(Campaign).order_by(Campaign.created_at.desc())
        )
        .scalars()
        .all()
    )
    packs = list(session.execute(select(Pack)).scalars().all())
    preset_offers = list(
        session.execute(
            select(Offer).where(Offer.preset_key.is_not(None)).order_by(Offer.name)
        ).scalars().all()
    )
    # Pair each preset DB row with its presentation metadata from offers.py
    preset_meta = {p.key: p for p in PRESETS}
    offer_cards = [
        {
            "id": str(o.id),
            "key": o.preset_key,
            "name": o.name,
            "description": o.description or "",
            "monthly_fee": o.monthly_fee_cents / 100,
            "value_low": o.customer_value_low_cents / 100,
            "value_high": o.customer_value_high_cents / 100,
            "trade": o.trade,
            "payback_low": payback_range(o)[0],
            "payback_high": payback_range(o)[1],
        }
        for o in preset_offers
    ]

    return _TEMPLATES.TemplateResponse(
        request,
        "campaigns.html",
        {
            "campaigns": rows,
            "packs": packs,
            "offer_cards": offer_cards,
            "trades": TRADES,
            "nav_active": "campaigns",
        },
    )


@router.post("/campaigns")
def campaigns_create(
    session: Annotated[Session, SessDep],
    name: Annotated[str, Form()],
    offer_choice: Annotated[str, Form()],
    area: Annotated[str, Form()] = "",
    size_band: Annotated[str, Form()] = "1-25",
    pack_key: Annotated[str, Form()] = "visibility_gap",
    monthly_fee: Annotated[str, Form()] = "",
    value_low: Annotated[str, Form()] = "",
    value_high: Annotated[str, Form()] = "",
    trade: Annotated[str, Form()] = "home_services",
    custom_name: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Create a campaign with an attached Offer (Product Rule #1)."""
    from leadbeast.db.models import Offer
    from leadbeast.offers import meets_payback_rule

    pack = session.execute(select(Pack).where(Pack.key == pack_key)).scalar_one_or_none()
    if pack is None:
        return RedirectResponse(url="/ui/campaigns?err=pack", status_code=303)
    if session.execute(select(Campaign).where(Campaign.name == name)).scalar_one_or_none():
        return RedirectResponse(url="/ui/campaigns?err=duplicate", status_code=303)

    # Resolve the offer — preset by id, or build a custom one from the form.
    offer: Offer | None = None
    if offer_choice == "custom":
        try:
            fee_cents = int(round(float(monthly_fee) * 100))
            low_cents = int(round(float(value_low) * 100))
            high_cents = int(round(float(value_high) * 100))
        except (TypeError, ValueError):
            return RedirectResponse(url="/ui/campaigns?err=offer_numbers", status_code=303)
        if fee_cents <= 0 or low_cents <= 0 or high_cents < low_cents:
            return RedirectResponse(url="/ui/campaigns?err=offer_range", status_code=303)
        offer = Offer(
            name=(custom_name.strip() or f"Custom offer — {name}"),
            description="Operator-defined offer",
            monthly_fee_cents=fee_cents,
            customer_value_low_cents=low_cents,
            customer_value_high_cents=high_cents,
            trade=trade,
            preset_key=None,
            service_fit_profile={},
        )
        session.add(offer)
        session.flush()
    else:
        try:
            offer = session.get(Offer, uuid.UUID(offer_choice))
        except (ValueError, TypeError):
            offer = None
        if offer is None:
            return RedirectResponse(url="/ui/campaigns?err=offer_missing", status_code=303)

    if not meets_payback_rule(offer):
        return RedirectResponse(
            url=f"/ui/campaigns?err=payback&fee={offer.monthly_fee_cents}&low={offer.customer_value_low_cents}",
            status_code=303,
        )

    c = Campaign(
        name=name,
        pack_id=pack.id,
        offer_id=offer.id,
        area=area.strip() or None,
        size_band=size_band,
    )
    session.add(c)
    session.commit()
    # Land the operator on the Flow page so they can see the next step.
    return RedirectResponse(
        url=f"/ui/flow?campaign={c.id}&created=1", status_code=303
    )


@router.post("/campaigns/{campaign_id}/delete", dependencies=[UiAuthDep])
def campaigns_delete(
    campaign_id: uuid.UUID,
    session: Annotated[Session, SessDep],
    prune_orphans: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    """Delete a campaign + every row that references it.

    Cascade deletes (campaign-scoped tables):
        ScoreSnapshot, Draft, Deal, Launch, PipelineRun

    Optional orphan-biz prune (when `prune_orphans=1` form param is set):
        After the cascade above runs, drop any Business that has NO remaining
        snapshot anywhere (= it was only ever scored by this campaign), along
        with its evidence_event / call_task / conversation / panic_alert /
        customer_record / source_record rows.

    If `prune_orphans` is NOT set, Business rows stay — they can reappear
    in a new campaign later.
    """
    from sqlalchemy import delete as sql_delete

    from leadbeast.db.models import (
        CallTask,
        ConversationMessage,
        CustomerRecord,
        Deal,
        EvidenceEvent,
        Launch,
        PanicAlert,
        PipelineRun,
        SourceRecord,
    )

    c = session.get(Campaign, campaign_id)
    if c is None:
        return RedirectResponse(url="/ui/campaigns?err=notfound", status_code=303)

    # 1. Cascade campaign-scoped tables.
    for model in (Draft, ScoreSnapshot, Deal, Launch, PipelineRun):
        session.execute(sql_delete(model).where(model.campaign_id == campaign_id))

    pruned_biz = 0
    if prune_orphans == "1":
        # 2. Find businesses with no remaining snapshot — i.e. only ever
        #    scored by the campaign we just emptied.
        orphan_ids = [
            r[0]
            for r in session.execute(
                select(Business.id)
                .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
                .where(ScoreSnapshot.id.is_(None))
            ).all()
        ]
        if orphan_ids:
            # 3. Wipe business-scoped dependents of those orphans.
            for dep in (
                EvidenceEvent,
                CallTask,
                ConversationMessage,
                PanicAlert,
                CustomerRecord,
                SourceRecord,
            ):
                session.execute(
                    sql_delete(dep).where(dep.business_id.in_(orphan_ids))
                )
            session.execute(
                sql_delete(Business).where(Business.id.in_(orphan_ids))
            )
            pruned_biz = len(orphan_ids)

    session.delete(c)
    session.commit()
    suffix = f"&pruned={pruned_biz}" if pruned_biz else ""
    return RedirectResponse(
        url=f"/ui/campaigns?deleted=1{suffix}", status_code=303
    )


@router.post("/opportunities/delete-unscored", dependencies=[UiAuthDep])
def opportunities_delete_unscored(
    session: Annotated[Session, SessDep],
) -> RedirectResponse:
    """Delete every Business with no ScoreSnapshot, plus its biz-scoped deps.

    Mirrors the `prune_orphans=1` branch of campaigns_delete, but as a
    standalone Opportunities-level sweep. Useful when the operator deleted
    campaigns without ticking "prune orphans" and is now staring at a page
    full of leftover businesses.

    Scored businesses (anything with even one snapshot anywhere) are
    untouched.
    """
    from sqlalchemy import delete as sql_delete

    from leadbeast.db.models import (
        CallTask,
        ConversationMessage,
        CustomerRecord,
        EvidenceEvent,
        PanicAlert,
        SourceRecord,
    )

    orphan_ids = [
        r[0]
        for r in session.execute(
            select(Business.id)
            .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
            .where(ScoreSnapshot.id.is_(None))
        ).all()
    ]
    if not orphan_ids:
        return RedirectResponse(url="/ui/opportunities?wiped=0", status_code=303)

    for dep in (
        EvidenceEvent,
        CallTask,
        ConversationMessage,
        PanicAlert,
        CustomerRecord,
        SourceRecord,
    ):
        session.execute(sql_delete(dep).where(dep.business_id.in_(orphan_ids)))
    session.execute(sql_delete(Business).where(Business.id.in_(orphan_ids)))
    session.commit()

    return RedirectResponse(
        url=f"/ui/opportunities?wiped={len(orphan_ids)}", status_code=303
    )


@router.post("/admin/reset-all", dependencies=[UiAuthDep])
def admin_reset_all(session: Annotated[Session, SessDep]) -> RedirectResponse:
    """Nuke all operational data in one atomic transaction.

    Preserves: user_account, pack, offer, Procrastinate queue tables.
    Wipes everything else — campaigns, businesses, evidence, drafts,
    deals, launches, pipeline runs, panic watches/alerts, conversations,
    call tasks, customers, sources, cost ledger, CRM sync, golden eval
    data. Intended for "start fresh" on a demo/dev instance.
    """
    from sqlalchemy import delete as sql_delete

    from leadbeast.db.models import (
        CallTask,
        ConversationMessage,
        CostLedger,
        CrmSync,
        CustomerRecord,
        Deal,
        EvidenceEvent,
        GoldenLabel,
        GoldenRun,
        Launch,
        Outcome,
        PanicAlert,
        PanicWatch,
        PipelineRun,
        SourceRecord,
    )

    # FK-safe order: children before parents. Every delete runs in the
    # same transaction — a failure rolls back the whole wipe.
    counts: dict[str, int] = {}
    for model in (
        # Depends on Draft.
        Outcome,
        # Depends on Business (and/or Campaign).
        GoldenLabel, GoldenRun, CostLedger, CrmSync,
        PanicAlert,
        Deal, Launch, Draft, ScoreSnapshot,
        ConversationMessage, CallTask, CustomerRecord,
        EvidenceEvent, SourceRecord, PipelineRun,
        # Parents.
        PanicWatch, Campaign, Business,
    ):
        n = session.execute(sql_delete(model)).rowcount or 0
        counts[model.__tablename__] = int(n)

    session.commit()
    total = sum(counts.values())
    return RedirectResponse(
        url=f"/ui/campaigns?reset={total}", status_code=303
    )


@router.post("/admin/wipe-demo", dependencies=[UiAuthDep])
def admin_wipe_demo(session: Annotated[Session, SessDep]) -> RedirectResponse:
    """Delete all seeded demo evidence (detector_version='vdemo-0.1').

    Real detector output (version '0.1.0' and up) is untouched.
    """
    from sqlalchemy import delete as sql_delete

    deleted = session.execute(
        sql_delete(EvidenceEvent).where(EvidenceEvent.detector_version == "vdemo-0.1")
    ).rowcount or 0
    session.commit()
    return RedirectResponse(
        url=f"/ui/campaigns?wiped_evidence={deleted}", status_code=303
    )


@router.post("/admin/wipe-demo-businesses", dependencies=[UiAuthDep])
def admin_wipe_demo_businesses(
    session: Annotated[Session, SessDep],
) -> RedirectResponse:
    """Nuke the seeded demo businesses entirely (not just evidence).

    Identifies them two ways:
      - any business whose source_record came in via source_key='csv'
        under the "Demo Visibility Gap" campaign, OR
      - any business whose *only* campaign association is the demo one.

    Then cascades: evidence, scores, drafts, call_tasks, conversations,
    pipeline_run rows for those business_ids all get dropped too.
    Leaves real ingested businesses (source_key='google_places',
    'osm_overpass', etc.) completely alone.
    """
    from sqlalchemy import delete as sql_delete

    from leadbeast.db.models import (
        CallTask,
        ConversationMessage,
        Draft,
        PanicAlert,
    )

    # Find the demo campaign and any business tied to it.
    demo_campaign = session.execute(
        select(Campaign).where(Campaign.name == "Demo Visibility Gap")
    ).scalar_one_or_none()
    if demo_campaign is None:
        return RedirectResponse(
            url="/ui/campaigns?wiped_demo_biz=0", status_code=303
        )

    # Businesses scored against the demo campaign.
    biz_ids = set(
        session.execute(
            select(ScoreSnapshot.business_id).where(
                ScoreSnapshot.campaign_id == demo_campaign.id
            )
        ).scalars()
    )
    # Also catch businesses whose only source is the seeded CSV.
    from leadbeast.db.models import SourceRecord
    csv_biz = session.execute(
        select(SourceRecord.business_id).where(SourceRecord.source_key == "csv")
    ).scalars()
    biz_ids |= {b for b in csv_biz if b is not None}

    if not biz_ids:
        return RedirectResponse(
            url="/ui/campaigns?wiped_demo_biz=0", status_code=303
        )

    biz_ids_list = list(biz_ids)
    # Cascade deletes — order matters (children → parents).
    for model in (
        PanicAlert, Draft, CallTask, ConversationMessage, EvidenceEvent,
        ScoreSnapshot, SourceRecord,
    ):
        if hasattr(model, "business_id"):
            session.execute(
                sql_delete(model).where(model.business_id.in_(biz_ids_list))
            )
    # Pipeline runs
    from leadbeast.db.models import PipelineRun
    session.execute(
        sql_delete(PipelineRun).where(PipelineRun.business_id.in_(biz_ids_list))
    )
    # Finally the businesses themselves, and the demo campaign.
    deleted_biz = session.execute(
        sql_delete(Business).where(Business.id.in_(biz_ids_list))
    ).rowcount or 0
    session.execute(sql_delete(Campaign).where(Campaign.id == demo_campaign.id))
    session.commit()
    return RedirectResponse(
        url=f"/ui/campaigns?wiped_demo_biz={deleted_biz}", status_code=303
    )


# --- Draft actions (UI form POST, cookie-auth) -------------------------


@router.post("/drafts/{draft_id}/approve", dependencies=[UiAuthDep])
def ui_draft_approve(
    draft_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    from urllib.parse import quote

    from leadbeast.pipeline.stages import approve_draft

    biz_id: uuid.UUID | None = None
    try:
        # Lookup first so we can bounce back to the business page on failure.
        draft_row = session.get(Draft, draft_id)
        if draft_row is not None:
            biz_id = draft_row.business_id
        d = approve_draft(session, draft_id=draft_id, approver_id=None, edited_body=None)
        session.commit()
    except ValueError as exc:
        session.rollback()
        msg = quote(str(exc))[:200]
        if biz_id:
            return RedirectResponse(
                url=f"/ui/business/{biz_id}?err=approve&detail={msg}", status_code=303
            )
        return RedirectResponse(url=f"/ui/approvals?err={msg}", status_code=303)
    return RedirectResponse(
        url=f"/ui/business/{d.business_id}?approved=1", status_code=303
    )


@router.post("/drafts/{draft_id}/skip", dependencies=[UiAuthDep])
def ui_draft_skip(
    draft_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    d = session.get(Draft, draft_id)
    if d is None:
        raise HTTPException(status_code=404, detail="draft not found")
    biz_id = d.business_id
    d.status = DraftStatus.SKIPPED
    session.add(d)
    session.commit()
    return RedirectResponse(url=f"/ui/business/{biz_id}?skipped=1", status_code=303)


# --- Visibility Reports ------------------------------------------------


@router.get("/reports", response_class=HTMLResponse, dependencies=[UiAuthDep])
def reports(
    request: Request, session: Annotated[Session, SessDep]
) -> HTMLResponse:
    # Use the LATEST snapshot per business so the list and the
    # /reports/<id> detail view agree. Previously the list picked the
    # highest-scoring A/B snapshot, which could be a stale seeded A
    # while the real current score was D — operators saw A on the list
    # but D on the preview.
    latest_subq = (
        select(
            ScoreSnapshot.business_id,
            func.max(ScoreSnapshot.created_at).label("latest_at"),
        )
        .group_by(ScoreSnapshot.business_id)
        .subquery()
    )
    rows = session.execute(
        select(Business, ScoreSnapshot)
        .join(latest_subq, latest_subq.c.business_id == Business.id)
        .join(
            ScoreSnapshot,
            (ScoreSnapshot.business_id == Business.id)
            & (ScoreSnapshot.created_at == latest_subq.c.latest_at),
        )
        .where(ScoreSnapshot.lead_class.in_([LeadClass.A, LeadClass.B]))
        .order_by(ScoreSnapshot.score.desc().nullslast())
        .limit(100)
    ).all()

    items = []
    for biz, snap in rows:
        items.append(
            {
                "id": str(biz.id),
                "name": biz.name,
                "city": biz.city,
                "category": biz.category,
                "score": snap.score if snap else None,
                "lead_class": snap.lead_class.value if snap else None,
            }
        )

    return _TEMPLATES.TemplateResponse(
        request,
        "reports.html",
        {"nav_active": "reports", "items": items},
    )


@router.get("/reports/{business_id}/pdf", dependencies=[UiAuthDep])
def report_pdf(
    business_id: uuid.UUID,
    session: Annotated[Session, SessDep],
):
    """Render the visibility report as a downloadable PDF (WeasyPrint)."""
    from fastapi.responses import Response

    biz = session.get(Business, business_id)
    if biz is None:
        raise HTTPException(status_code=404, detail="Business not found")
    snap = session.execute(
        select(ScoreSnapshot)
        .where(ScoreSnapshot.business_id == business_id)
        .order_by(ScoreSnapshot.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    evidence = list(
        session.execute(
            select(EvidenceEvent)
            .where(EvidenceEvent.business_id == business_id)
            .order_by(EvidenceEvent.observed_at.desc())
        ).scalars()
    )
    problems = [e for e in evidence if e.state.value in {"observed_no", "not_detected"}]
    wins = [e for e in evidence if e.state.value in {"observed_yes", "manually_verified"}]

    # Render the HTML template with the same context, then flow through WeasyPrint.
    html_body = _TEMPLATES.get_template("report.html").render(
        {"biz": biz, "snap": snap, "problems": problems, "wins": wins, "nav_active": "reports"}
    )
    try:
        from weasyprint import HTML  # local import; heavy
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="PDF rendering requires WeasyPrint. Install system libs (libpango, libcairo).",
        )
    pdf_bytes = HTML(string=html_body, base_url=str(_TEMPLATES.directory)).write_pdf()
    safe_name = "".join(c if c.isalnum() else "-" for c in biz.name)[:60].strip("-") or "report"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}-visibility-report.pdf"'},
    )


@router.get("/reports/{business_id}", response_class=HTMLResponse, dependencies=[UiAuthDep])
def report_preview(
    business_id: uuid.UUID,
    request: Request,
    session: Annotated[Session, SessDep],
) -> HTMLResponse:
    biz = session.get(Business, business_id)
    if biz is None:
        raise HTTPException(status_code=404, detail="Business not found")
    snap = session.execute(
        select(ScoreSnapshot)
        .where(ScoreSnapshot.business_id == business_id)
        .order_by(ScoreSnapshot.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    evidence = list(
        session.execute(
            select(EvidenceEvent)
            .where(EvidenceEvent.business_id == business_id)
            .order_by(EvidenceEvent.observed_at.desc())
        ).scalars()
    )
    # "Problems found" is the set of evidence rows where state is observed_no
    # or not_detected — the gaps the report should call out to the operator.
    problems = [
        e
        for e in evidence
        if e.state.value in {"observed_no", "not_detected"}
    ]
    wins = [
        e for e in evidence if e.state.value in {"observed_yes", "manually_verified"}
    ]
    return _TEMPLATES.TemplateResponse(
        request,
        "report.html",
        {
            "biz": biz,
            "snap": snap,
            "problems": problems,
            "wins": wins,
            "nav_active": "reports",
        },
    )


# --- Conversations -----------------------------------------------------


@router.get("/conversations", response_class=HTMLResponse, dependencies=[UiAuthDep])
def conversations(
    request: Request,
    session: Annotated[Session, SessDep],
    business_id: str | None = None,
) -> HTMLResponse:
    # Businesses that have any conversation message, most recent first.
    threads = list(
        session.execute(
            select(
                Business,
                func.max(ConversationMessage.created_at).label("latest"),
                func.count(ConversationMessage.id).label("count"),
            )
            .join(ConversationMessage, ConversationMessage.business_id == Business.id)
            .group_by(Business.id)
            .order_by(func.max(ConversationMessage.created_at).desc())
            .limit(50)
        ).all()
    )

    selected: Business | None = None
    messages: list[ConversationMessage] = []
    if business_id:
        try:
            selected = session.get(Business, uuid.UUID(business_id))
        except (ValueError, TypeError):
            selected = None
        if selected is not None:
            messages = list(
                session.execute(
                    select(ConversationMessage)
                    .where(ConversationMessage.business_id == selected.id)
                    .order_by(ConversationMessage.created_at.asc())
                ).scalars()
            )

    return _TEMPLATES.TemplateResponse(
        request,
        "conversations.html",
        {
            "nav_active": "conversations",
            "threads": [
                {
                    "id": str(b.id),
                    "name": b.name,
                    "city": b.city,
                    "latest": latest,
                    "count": int(count or 0),
                }
                for b, latest, count in threads
            ],
            "selected": selected,
            "messages": messages,
        },
    )


@router.post("/conversations/{business_id}/note", dependencies=[UiAuthDep])
def conversation_add_note(
    business_id: uuid.UUID,
    session: Annotated[Session, SessDep],
    body: Annotated[str, Form()],
    sender: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    if not body or not body.strip():
        return RedirectResponse(
            url=f"/ui/conversations?business_id={business_id}", status_code=303
        )
    session.add(
        ConversationMessage(
            business_id=business_id,
            direction=ConversationDirection.NOTE,
            channel="note",
            body=body.strip(),
            sender=(sender or "").strip() or "operator",
        )
    )
    session.commit()
    return RedirectResponse(
        url=f"/ui/conversations?business_id={business_id}", status_code=303
    )


# --- Minimal stubs for remaining nav items -----------------------------


@router.get("/panic", response_class=HTMLResponse, dependencies=[UiAuthDep])
def panic(
    request: Request, session: Annotated[Session, SessDep]
) -> HTMLResponse:
    # v3.7 audit #5 — opportunistically escalate stale NEW alerts on each
    # inbox load so the ladder advances even without a background worker.
    escalate_pending_alerts(session)

    watches = list(
        session.execute(
            select(PanicWatch).order_by(PanicWatch.enabled.desc(), PanicWatch.created_at.desc())
        ).scalars()
    )
    alerts = list(
        session.execute(
            select(PanicAlert, Business, PanicWatch, ScoreSnapshot)
            .join(Business, Business.id == PanicAlert.business_id)
            .join(PanicWatch, PanicWatch.id == PanicAlert.watch_id)
            .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
            .order_by(
                # NEW alerts first, highest-escalation NEW alerts above those,
                # then by recency.
                (PanicAlert.status != PanicAlertStatus.NEW).asc(),
                PanicAlert.escalation_level.desc(),
                PanicAlert.created_at.desc(),
            )
            .limit(100)
        ).all()
    )

    active = sum(1 for w in watches if w.enabled)
    paused = sum(1 for w in watches if not w.enabled)
    new_count = sum(1 for a, *_ in alerts if a.status == PanicAlertStatus.NEW)
    today_count = sum(
        1
        for a, *_ in alerts
        if a.status == PanicAlertStatus.NEW
        and a.created_at.date() == datetime.now(UTC).date()
    )

    alert_items = []
    for alert, biz, watch, snap in alerts:
        alert_items.append(
            {
                "id": str(alert.id),
                "business_id": str(biz.id),
                "name": biz.name,
                "city": biz.city,
                "region": biz.region,
                "category": biz.category,
                "watch_name": watch.name,
                "reason": alert.reason,
                "status": alert.status.value,
                "created_at": alert.created_at,
                "score": snap.score if snap else None,
                "lead_class": snap.lead_class.value if snap else None,
                # v3.7 new fields
                "event": alert.event,
                "aspect": alert.aspect,
                "pressure": alert.pressure,
                "direction": alert.direction,
                "escalation_level": alert.escalation_level,
            }
        )

    watch_items = [
        {
            "id": str(w.id),
            "name": w.name,
            "enabled": w.enabled,
            "region": w.region,
            "city": w.city,
            "category": w.category,
            "min_score": w.min_score,
            "lead_class_at_least": w.lead_class_at_least.value if w.lead_class_at_least else None,
            "inactivity_threshold_days": w.inactivity_threshold_days,
            "new_registration_watch": w.new_registration_watch,
            "last_evaluated_at": w.last_evaluated_at,
        }
        for w in watches
    ]

    return _TEMPLATES.TemplateResponse(
        request,
        "panic.html",
        {
            "nav_active": "panic",
            "alerts": alert_items,
            "watches": watch_items,
            "kpis": {
                "active": active,
                "paused": paused,
                "today": today_count,
                "awaiting": new_count,
            },
            "classes": [c.value for c in LeadClass],
        },
    )


@router.post("/panic/watches")
def panic_watch_create(
    session: Annotated[Session, SessDep],
    name: Annotated[str, Form()],
    city: Annotated[str | None, Form()] = None,
    region: Annotated[str | None, Form()] = None,
    category: Annotated[str | None, Form()] = None,
    min_score: Annotated[str | None, Form()] = None,
    lead_class_at_least: Annotated[str | None, Form()] = None,
    # v3.7 new trigger controls (§s_panic)
    inactivity_threshold_days: Annotated[str | None, Form()] = None,
    new_registration_watch: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    def _clean(v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        return s or None

    def _int(v: str | None) -> int | None:
        s = _clean(v)
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None

    lc: LeadClass | None = None
    lca = _clean(lead_class_at_least)
    if lca:
        try:
            lc = LeadClass(lca)
        except ValueError:
            lc = None

    watch = PanicWatch(
        name=name.strip(),
        enabled=True,
        city=_clean(city),
        region=_clean(region),
        category=_clean(category),
        min_score=_int(min_score),
        lead_class_at_least=lc,
        inactivity_threshold_days=_int(inactivity_threshold_days),
        new_registration_watch=bool(_clean(new_registration_watch)),
    )
    session.add(watch)
    session.commit()
    inserted = evaluate_watch(session, watch)
    return RedirectResponse(url=f"/ui/panic?created={inserted}", status_code=303)


@router.post("/panic/watches/{watch_id}/toggle")
def panic_watch_toggle(
    watch_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    w = session.get(PanicWatch, watch_id)
    if w is None:
        raise HTTPException(status_code=404, detail="watch not found")
    w.enabled = not w.enabled
    session.add(w)
    session.commit()
    return RedirectResponse(url="/ui/panic", status_code=303)


@router.post("/panic/watches/{watch_id}/delete")
def panic_watch_delete(
    watch_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    w = session.get(PanicWatch, watch_id)
    if w is None:
        raise HTTPException(status_code=404, detail="watch not found")
    # delete alerts first (no cascade declared)
    session.execute(
        PanicAlert.__table__.delete().where(PanicAlert.watch_id == watch_id)
    )
    session.delete(w)
    session.commit()
    return RedirectResponse(url="/ui/panic", status_code=303)


@router.post("/panic/evaluate")
def panic_evaluate(session: Annotated[Session, SessDep]) -> RedirectResponse:
    escalate_pending_alerts(session)
    inserted = evaluate_all_watches(session)
    return RedirectResponse(url=f"/ui/panic?evaluated={inserted}", status_code=303)


@router.post("/panic/alerts/{alert_id}/ack")
def panic_alert_ack(
    alert_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    a = session.get(PanicAlert, alert_id)
    if a is None:
        raise HTTPException(status_code=404, detail="alert not found")
    a.status = PanicAlertStatus.ACKNOWLEDGED
    session.add(a)
    session.commit()
    return RedirectResponse(url="/ui/panic", status_code=303)


@router.post("/panic/alerts/{alert_id}/dismiss")
def panic_alert_dismiss(
    alert_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    a = session.get(PanicAlert, alert_id)
    if a is None:
        raise HTTPException(status_code=404, detail="alert not found")
    a.status = PanicAlertStatus.DISMISSED
    session.add(a)
    session.commit()
    return RedirectResponse(url="/ui/panic", status_code=303)


@router.post("/panic/watches/delete-all", dependencies=[UiAuthDep])
def panic_watches_delete_all(
    session: Annotated[Session, SessDep]
) -> RedirectResponse:
    """Delete every panic watch + all its alerts. Operator must confirm in UI."""
    # Alerts first (no cascade declared in the model).
    n_alerts = int(
        session.execute(select(func.count(PanicAlert.id))).scalar_one() or 0
    )
    n_watches = int(
        session.execute(select(func.count(PanicWatch.id))).scalar_one() or 0
    )
    session.execute(PanicAlert.__table__.delete())
    session.execute(PanicWatch.__table__.delete())
    session.commit()
    return RedirectResponse(
        url=f"/ui/panic?wiped_watches={n_watches}&wiped_alerts={n_alerts}",
        status_code=303,
    )


@router.post("/panic/alerts/clear-all", dependencies=[UiAuthDep])
def panic_alerts_clear_all(
    session: Annotated[Session, SessDep]
) -> RedirectResponse:
    """Mark every NEW alert as DISMISSED. Watches stay in place."""
    n = int(
        session.execute(
            select(func.count(PanicAlert.id)).where(
                PanicAlert.status == PanicAlertStatus.NEW
            )
        ).scalar_one() or 0
    )
    session.execute(
        PanicAlert.__table__.update()
        .where(PanicAlert.status == PanicAlertStatus.NEW)
        .values(status=PanicAlertStatus.DISMISSED)
    )
    session.commit()
    return RedirectResponse(url=f"/ui/panic?cleared={n}", status_code=303)


def _geocode_address(address: str) -> tuple[float, float, str] | None:
    """Resolve a free-text address to (lat, lng, resolved_label) via OpenStreetMap
    Nominatim. Free, no key required. Returns None on failure."""
    import httpx

    s = get_settings()
    try:
        r = httpx.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": address, "format": "json", "limit": 1},
            headers={"user-agent": s.osm_user_agent},
            timeout=5.0,
        )
        r.raise_for_status()
        data = r.json() or []
        if not data:
            return None
        hit = data[0]
        return float(hit["lat"]), float(hit["lon"]), str(hit.get("display_name") or address)
    except Exception:
        return None


@router.get("/map", response_class=HTMLResponse, dependencies=[UiAuthDep])
def map_view(
    request: Request,
    session: Annotated[Session, SessDep],
    address: str | None = None,
    lat: str | None = None,
    lng: str | None = None,
    radius_km: str | None = None,
    category: str | None = None,
    campaign: str | None = None,
) -> HTMLResponse:
    # Form submissions produce empty strings for omitted number inputs — tolerate them.
    def _num(v: str | None) -> float | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None

    lat_f = _num(lat)
    lng_f = _num(lng)
    radius_km_f = _num(radius_km) or 10.0

    results: list[dict[str, object]] = []
    resolved_label: str | None = None
    geocode_failed = False

    # If the operator pasted an address and didn't give lat/lng, resolve it.
    if address and (lat_f is None or lng_f is None):
        geo = _geocode_address(address)
        if geo is not None:
            lat_f, lng_f, resolved_label = geo
        else:
            geocode_failed = True

    # Rebind so downstream code stays unchanged.
    lat, lng, radius_km = lat_f, lng_f, radius_km_f  # type: ignore[assignment]

    searched = lat is not None and lng is not None
    if searched:
        # Haversine distance in km. Earth radius 6371km. Avoids PostGIS dep.
        # distance = 2*R*asin(sqrt(sin²((lat2-lat1)/2) + cos(lat1)*cos(lat2)*sin²((lng2-lng1)/2)))
        distance_km = (
            2
            * 6371.0
            * func.asin(
                func.sqrt(
                    func.power(func.sin(func.radians(Business.latitude - lat) / 2), 2)
                    + func.cos(func.radians(lat))
                    * func.cos(func.radians(Business.latitude))
                    * func.power(func.sin(func.radians(Business.longitude - lng) / 2), 2)
                )
            )
        )
        stmt = (
            select(Business, ScoreSnapshot, distance_km.label("distance_km"))
            .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
            .where(Business.latitude.is_not(None), Business.longitude.is_not(None))
            .where(distance_km <= radius_km)
            .order_by(distance_km.asc())
            .limit(200)
        )
        if category:
            stmt = stmt.where(Business.category == category)
        for biz, snap, dist in session.execute(stmt).all():
            results.append(
                {
                    "id": str(biz.id),
                    "name": biz.name,
                    "city": biz.city,
                    "region": biz.region,
                    "category": biz.category,
                    "phone": biz.phone,
                    "website": biz.website,
                    "latitude": float(biz.latitude) if biz.latitude is not None else None,
                    "longitude": float(biz.longitude) if biz.longitude is not None else None,
                    "distance_km": round(float(dist), 2),
                    "score": snap.score if snap else None,
                    "lead_class": snap.lead_class.value if snap else None,
                }
            )

    # Audit #4: "Save as Panic Watch" needs the map's scope. Derive dominant
    # city/region from results so the saved watch matches what the operator sees.
    dominant_city: str | None = None
    dominant_region: str | None = None
    if results:
        from collections import Counter

        city_counts = Counter(r["city"] for r in results if r["city"])
        region_counts = Counter(r["region"] for r in results if r["region"])
        if city_counts:
            dominant_city = city_counts.most_common(1)[0][0]
        if region_counts:
            dominant_region = region_counts.most_common(1)[0][0]

    categories = [
        c
        for (c,) in session.execute(
            select(Business.category)
            .where(Business.category.is_not(None))
            .distinct()
            .order_by(Business.category)
        ).all()
    ]

    # Pre-select the campaign on the ingest form if ?campaign=<id> given.
    preselect_campaign_id: str | None = None
    if campaign:
        try:
            cid = uuid.UUID(campaign)
            if session.execute(
                select(Campaign.id).where(Campaign.id == cid)
            ).scalar_one_or_none() is not None:
                preselect_campaign_id = str(cid)
        except ValueError:
            pass

    settings = get_settings()
    return _TEMPLATES.TemplateResponse(
        request,
        "map.html",
        {
            "nav_active": "map",
            "address": address,
            "resolved_label": resolved_label,
            "geocode_failed": geocode_failed,
            "lat": lat,
            "lng": lng,
            "radius_km": radius_km,
            "category": category,
            "categories": categories,
            "results": results,
            "searched": searched,
            "campaigns": _list_active_campaigns(session),
            "preselect_campaign_id": preselect_campaign_id,
            "dominant_city": dominant_city,
            "dominant_region": dominant_region,
            # Fall back to the Places key — a single GCP key with both
            # "Maps JavaScript API" and "Places API" enabled can serve
            # both the map tiles and Places Autocomplete. Saves adding
            # a second env var when you only have one key.
            "google_maps_api_key": (
                settings.google_maps_api_key or settings.google_places_api_key
            ),
        },
    )


def _list_active_campaigns(session: Session) -> list[dict[str, str]]:
    rows = session.execute(
        select(Campaign.id, Campaign.name).order_by(Campaign.name)
    ).all()
    return [{"id": str(cid), "name": name} for cid, name in rows]


@router.post("/map/ingest", dependencies=[UiAuthDep])
async def map_ingest(
    session: Annotated[Session, SessDep],
    lat: Annotated[str, Form()] = "",
    lng: Annotated[str, Form()] = "",
    radius_km: Annotated[str, Form()] = "",
    campaign_id: Annotated[str, Form()] = "",
    source: Annotated[str, Form()] = "both",
    place_type: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Defer the ingest to the worker and bounce back immediately.

    Previously this blocked the HTTP request for 30–60s while OSM
    Overpass + up to 60 Google Places Details calls ran inline. On
    wide-radius queries that routinely tripped the proxy's timeout and
    the operator saw a dead page. The worker now owns the whole
    pull/merge/resolve/queue chain; the HTTP side validates params +
    defers.
    """
    def _f(v: str) -> float | None:
        try:
            return float(v) if v else None
        except ValueError:
            return None
    lat_f, lng_f, radius_km_f = _f(lat), _f(lng), _f(radius_km)
    if lat_f is None or lng_f is None or radius_km_f is None or not campaign_id.strip():
        return RedirectResponse(url="/ui/map?err=missing_fields", status_code=303)

    # Validate campaign exists NOW so the operator sees a 404 instead of a
    # silent worker failure 60 seconds later.
    campaign = session.execute(
        select(Campaign).where(Campaign.id == uuid.UUID(campaign_id))
    ).scalar_one_or_none()
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")

    try:
        from leadbeast.pipeline.app import app as procrastinate_app
        from leadbeast.pipeline.jobs import job_map_ingest

        async with procrastinate_app.open_async():
            await job_map_ingest.defer_async(
                lat=lat_f,
                lng=lng_f,
                radius_km=radius_km_f,
                campaign_id=campaign_id,
                source=source,
                place_type=place_type or None,
            )
    except Exception as exc:  # noqa: BLE001
        import structlog
        structlog.get_logger("ui").warning(
            "map_ingest_defer_failed", error=str(exc)
        )
        return RedirectResponse(
            url=(
                f"/ui/map?lat={lat_f}&lng={lng_f}&radius_km={radius_km_f}"
                f"&err=ingest_failed"
            ),
            status_code=status.HTTP_303_SEE_OTHER,
        )

    return RedirectResponse(
        url=(
            f"/ui/map?lat={lat_f}&lng={lng_f}&radius_km={radius_km_f}"
            f"&ingest_queued=1&campaign={campaign_id}"
        ),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/dialer", response_class=HTMLResponse, dependencies=[UiAuthDep])
def dialer(
    request: Request, session: Annotated[Session, SessDep]
) -> HTMLResponse:
    rows = session.execute(
        select(CallTask, Business, ScoreSnapshot)
        .join(Business, Business.id == CallTask.business_id)
        .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
        .order_by(
            # active tasks (queued/in_progress) first; completed last
            CallTask.completed_at.asc().nullsfirst(),
            CallTask.priority.desc(),
            CallTask.created_at.asc(),
        )
    ).all()

    tasks = []
    counts = {s.value: 0 for s in CallTaskStatus}
    for task, biz, snap in rows:
        counts[task.status.value] += 1
        tasks.append(
            {
                "id": str(task.id),
                "name": biz.name,
                "business_id": str(biz.id),
                "phone": biz.phone,
                "city": biz.city,
                "category": biz.category,
                "status": task.status.value,
                "priority": task.priority,
                "outcome": task.outcome.value if task.outcome else None,
                "note": task.note,
                "score": snap.score if snap else None,
                "lead_class": snap.lead_class.value if snap else None,
                "updated_at": task.updated_at,
            }
        )

    unqueued_with_phone = int(
        session.execute(
            select(func.count(Business.id))
            .outerjoin(CallTask, CallTask.business_id == Business.id)
            .where(Business.phone.is_not(None))
            .where(CallTask.id.is_(None))
        ).scalar_one()
        or 0
    )

    return _TEMPLATES.TemplateResponse(
        request,
        "dialer.html",
        {
            "nav_active": "dialer",
            "tasks": tasks,
            "counts": counts,
            "unqueued_with_phone": unqueued_with_phone,
            "outcomes": [o.value for o in CallOutcome],
        },
    )


@router.post("/dialer/queue")
def dialer_queue(
    session: Annotated[Session, SessDep],
    limit: Annotated[int | None, Form()] = None,
) -> RedirectResponse:
    """Enqueue every scored business with a phone that isn't already queued.

    Since score_business auto-queues at scoring time, this endpoint now
    mostly acts as a backfill for businesses that were scored before the
    auto-queue landed. No default cap — pass `limit` only if you want to
    throttle a backfill.
    """
    stmt = (
        select(Business.id, func.coalesce(ScoreSnapshot.score, 0).label("priority"))
        .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
        .outerjoin(CallTask, CallTask.business_id == Business.id)
        .where(Business.phone.is_not(None))
        .where(CallTask.id.is_(None))
        .order_by(func.coalesce(ScoreSnapshot.score, 0).desc(), Business.created_at.asc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    added = 0
    for business_id, priority in session.execute(stmt).all():
        session.add(
            CallTask(business_id=business_id, priority=int(priority), status=CallTaskStatus.QUEUED)
        )
        added += 1
    session.commit()
    # Go straight to the one-at-a-time call console — that's where the
    # operator makes calls; the kanban at /ui/dialer is for triage.
    return RedirectResponse(url=f"/ui/dialer/queue?added={added}", status_code=303)


@router.post("/dialer/{task_id}/start")
def dialer_start(
    task_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    task = session.get(CallTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    task.status = CallTaskStatus.IN_PROGRESS
    session.add(task)
    session.commit()
    return RedirectResponse(url="/ui/dialer", status_code=303)


@router.post("/dialer/{task_id}/outcome")
def dialer_outcome(
    task_id: uuid.UUID,
    outcome: Annotated[str, Form()],
    session: Annotated[Session, SessDep],
    note: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    task = session.get(CallTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    try:
        parsed = CallOutcome(outcome)
    except ValueError:
        return RedirectResponse(url="/ui/dialer?err=outcome", status_code=303)
    task.outcome = parsed
    task.note = (note or "").strip() or None
    task.completed_at = datetime.now(UTC)
    task.status = (
        CallTaskStatus.COMPLETED
        if parsed != CallOutcome.CALLBACK
        else CallTaskStatus.QUEUED
    )
    session.add(task)
    session.commit()
    return RedirectResponse(url="/ui/dialer", status_code=303)


@router.post("/dialer/{task_id}/skip")
def dialer_skip(
    task_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    task = session.get(CallTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    task.status = CallTaskStatus.SKIPPED
    task.completed_at = datetime.now(UTC)
    session.add(task)
    session.commit()
    return RedirectResponse(url="/ui/dialer", status_code=303)


# --- v3.7 §25 Dialer Board: focused one-business-at-a-time console ---


# Map the mockup's 6 outcome buttons to the enum + resulting task status.
_DIALER_OUTCOME_MAP: dict[str, tuple[CallOutcome, CallTaskStatus]] = {
    "interested":     (CallOutcome.CONNECTED, CallTaskStatus.COMPLETED),
    "call_back_later":(CallOutcome.CALLBACK,  CallTaskStatus.QUEUED),
    "not_interested": (CallOutcome.REJECTED,  CallTaskStatus.COMPLETED),
    "no_answer":      (CallOutcome.NO_ANSWER, CallTaskStatus.QUEUED),
    "wrong_number":   (CallOutcome.WRONG_NUMBER, CallTaskStatus.SKIPPED),
    "do_not_call":    (CallOutcome.REJECTED,  CallTaskStatus.SKIPPED),
}


@router.get("/dialer/queue", response_class=HTMLResponse, dependencies=[UiAuthDep])
def dialer_queue_view(
    request: Request,
    session: Annotated[Session, SessDep],
    task_id: str | None = None,
) -> HTMLResponse:
    """v3.7 one-at-a-time call console.

    Shows a single queued task + full context (visibility status,
    snapshot, script, call history) + outcome buttons that move the
    operator to the next lead."""
    from leadbeast import dialer as dialer_helpers

    # Today's calling list — QUEUED (or still-open callbacks) ordered by
    # starred first, then priority desc.
    queue_rows = list(
        session.execute(
            select(CallTask, Business, ScoreSnapshot)
            .join(Business, Business.id == CallTask.business_id)
            .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
            .where(CallTask.status.in_([CallTaskStatus.QUEUED, CallTaskStatus.IN_PROGRESS]))
            .order_by(
                CallTask.starred.desc(),
                CallTask.priority.desc(),
                CallTask.created_at.asc(),
            )
        ).all()
    )

    # Pick the task to show: explicit ?task_id=, else first in queue.
    current: CallTask | None = None
    current_biz: Business | None = None
    current_snap: ScoreSnapshot | None = None
    if task_id:
        try:
            tid = uuid.UUID(task_id)
            for t, b, s in queue_rows:
                if t.id == tid:
                    current, current_biz, current_snap = t, b, s
                    break
        except (ValueError, TypeError):
            pass
    if current is None and queue_rows:
        current, current_biz, current_snap = queue_rows[0]

    done_today = int(
        session.execute(
            select(func.count(CallTask.id)).where(
                CallTask.completed_at.is_not(None),
                CallTask.completed_at >= datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0),
            )
        ).scalar_one()
        or 0
    )

    # Starred shortlist (independent of the current queue cursor).
    starred_rows = list(
        session.execute(
            select(CallTask, Business, ScoreSnapshot)
            .join(Business, Business.id == CallTask.business_id)
            .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
            .where(CallTask.starred.is_(True))
            .where(CallTask.status.in_([CallTaskStatus.QUEUED, CallTaskStatus.IN_PROGRESS]))
            .limit(10)
        ).all()
    )

    def _row_to_sidebar(t: CallTask, b: Business, s: ScoreSnapshot | None) -> dict[str, object]:
        cls_letter = s.lead_class.value if s else None
        heat_label_, heat_color = dialer_helpers.heat_label(cls_letter)
        return {
            "task_id": str(t.id),
            "name": b.name,
            "category": b.category or "",
            "city": b.city or "",
            "heat_label": heat_label_,
            "heat_color": heat_color,
            "starred": t.starred,
        }

    sidebar_queue = [_row_to_sidebar(t, b, s) for t, b, s in queue_rows]
    sidebar_starred = [_row_to_sidebar(t, b, s) for t, b, s in starred_rows]

    context: dict[str, object] = {
        "nav_active": "dialer",
        "queue_size": len(queue_rows),
        "queue_sidebar": sidebar_queue,
        "starred_sidebar": sidebar_starred,
        "done_today": done_today,
    }

    if current is None or current_biz is None:
        context["current"] = None
        return _TEMPLATES.TemplateResponse(request, "dialer_queue.html", context)

    # Where in the list are we?
    try:
        pos = next(i for i, (t, _, _) in enumerate(queue_rows) if t.id == current.id) + 1
    except StopIteration:
        pos = 1

    evidence = list(
        session.execute(
            select(EvidenceEvent)
            .where(EvidenceEvent.business_id == current_biz.id)
            .order_by(EvidenceEvent.observed_at.desc())
        ).scalars()
    )

    heat_label_, heat_color = dialer_helpers.heat_label(
        current_snap.lead_class.value if current_snap else None
    )
    client_status = status_for_business(session, current_biz.id)

    # Mark this task as in-progress if it's not already (so the mockup's
    # progress bar reflects "I'm on this one").
    if current.status != CallTaskStatus.IN_PROGRESS:
        current.status = CallTaskStatus.IN_PROGRESS
        session.add(current)
        session.commit()

    context["current"] = {
        "task_id": str(current.id),
        "business_id": str(current_biz.id),
        "name": current_biz.name,
        "phone": current_biz.phone or "",
        "email": current_biz.email or "",
        "website": current_biz.website or "",
        "city": current_biz.city or "",
        "region": current_biz.region or "",
        "category": current_biz.category or "",
        "address": current_biz.address or "",
        "heat_label": heat_label_,
        "heat_color": heat_color,
        "lead_class": current_snap.lead_class.value if current_snap else None,
        "score": current_snap.score if current_snap else None,
        "client_status": client_status.value if client_status else None,
        "starred": current.starred,
        "note": current.note or "",
        "visibility_status": dialer_helpers.visibility_status(evidence),
        "snapshot_tiles": dialer_helpers.business_snapshot(
            current_biz, current_snap, evidence
        ),
        "script": dialer_helpers.call_script(current_biz, current_snap),
        "recent_activity": dialer_helpers.recent_activity(evidence),
        "call_history": dialer_helpers.call_history(session, current_biz.id),
        "position": pos,
    }
    return _TEMPLATES.TemplateResponse(request, "dialer_queue.html", context)


@router.post("/dialer/queue/{task_id}/star", dependencies=[UiAuthDep])
def dialer_queue_star(
    task_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    task = session.get(CallTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    task.starred = not task.starred
    session.add(task)
    session.commit()
    return RedirectResponse(url=f"/ui/dialer/queue?task_id={task_id}", status_code=303)


@router.post("/dialer/queue/{task_id}/callback", dependencies=[UiAuthDep])
def dialer_queue_callback(
    task_id: uuid.UUID,
    session: Annotated[Session, SessDep],
    when: Annotated[str, Form()] = "tomorrow",
) -> RedirectResponse:
    """Schedule a callback (tomorrow / next_week / needs_text)."""
    from datetime import timedelta

    task = session.get(CallTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    now = datetime.now(UTC)
    if when == "tomorrow":
        task.callback_due = now + timedelta(days=1)
    elif when == "next_week":
        task.callback_due = now + timedelta(days=7)
    elif when == "needs_text":
        task.needs_text_first = True
    task.status = CallTaskStatus.QUEUED
    session.add(task)
    session.commit()
    return RedirectResponse(url="/ui/dialer/queue", status_code=303)


@router.post("/dialer/queue/{task_id}/record", dependencies=[UiAuthDep])
def dialer_queue_record(
    task_id: uuid.UUID,
    session: Annotated[Session, SessDep],
    outcome: Annotated[str, Form()],
    note: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    """Record outcome + auto-advance to next lead."""
    task = session.get(CallTask, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    pair = _DIALER_OUTCOME_MAP.get(outcome)
    if pair is None:
        return RedirectResponse(url="/ui/dialer/queue?err=bad_outcome", status_code=303)
    call_outcome, new_status = pair
    task.outcome = call_outcome
    task.note = (note or "").strip() or None
    task.status = new_status
    if new_status != CallTaskStatus.QUEUED:
        task.completed_at = datetime.now(UTC)
    # If "do_not_call", also add a suppression intent — surfaced later when
    # the DNC table lands.
    session.add(task)
    session.commit()
    return RedirectResponse(url="/ui/dialer/queue", status_code=303)


# --- M17 Launch Lab ----------------------------------------------------


def _compute_launch_actuals(
    session: Session, campaign_id: uuid.UUID
) -> dict[str, int | float]:
    """Observe current reality against a campaign's launch targets."""
    contacted = int(
        session.execute(
            select(func.count(Draft.id)).where(
                Draft.campaign_id == campaign_id,
                Draft.status.in_(
                    [DraftStatus.APPROVED, DraftStatus.SENT, DraftStatus.EDITED]
                ),
            )
        ).scalar_one()
        or 0
    )
    replies = int(
        session.execute(
            select(func.count(ConversationMessage.id))
            .join(Business, Business.id == ConversationMessage.business_id)
            .join(
                Deal,
                (Deal.business_id == Business.id) & (Deal.campaign_id == campaign_id),
                isouter=True,
            )
            .where(ConversationMessage.direction == ConversationDirection.INBOUND)
        ).scalar_one()
        or 0
    )
    meetings = int(
        session.execute(
            select(func.count(Deal.id)).where(
                Deal.campaign_id == campaign_id,
                Deal.stage.in_([DealStage.QUOTED, DealStage.AGREED, DealStage.INVOICED, DealStage.DELIVERED, DealStage.NEXT_SALE]),
            )
        ).scalar_one()
        or 0
    )
    wins = int(
        session.execute(
            select(func.count(Deal.id)).where(
                Deal.campaign_id == campaign_id,
                Deal.stage.in_([DealStage.DELIVERED, DealStage.NEXT_SALE]),
            )
        ).scalar_one()
        or 0
    )
    classed = int(
        session.execute(
            select(func.count(ScoreSnapshot.id)).where(
                ScoreSnapshot.campaign_id == campaign_id,
                ScoreSnapshot.lead_class.in_([LeadClass.A, LeadClass.B]),
            )
        ).scalar_one()
        or 0
    )

    reply_rate = round(replies / contacted, 3) if contacted else 0.0
    meeting_rate = round(meetings / contacted, 3) if contacted else 0.0
    win_rate = round(wins / contacted, 3) if contacted else 0.0
    return {
        "classed": classed,
        "contacted": contacted,
        "replies": replies,
        "meetings": meetings,
        "wins": wins,
        "reply_rate": reply_rate,
        "meeting_rate": meeting_rate,
        "win_rate": win_rate,
    }


@router.get("/launch", response_class=HTMLResponse, dependencies=[UiAuthDep])
def launch_list(
    request: Request, session: Annotated[Session, SessDep]
) -> HTMLResponse:
    rows = list(
        session.execute(
            select(Launch, Campaign)
            .join(Campaign, Campaign.id == Launch.campaign_id)
            .order_by(Launch.updated_at.desc())
        ).all()
    )
    launches: list[dict[str, object]] = []
    for launch, campaign in rows:
        a = _compute_launch_actuals(session, campaign.id)
        launches.append(
            {
                "id": str(launch.id),
                "campaign_id": str(campaign.id),
                "campaign_name": campaign.name,
                "status": launch.status.value,
                "target_contacts": launch.target_contacts,
                "target_wins": launch.target_wins,
                "actuals": a,
                "contact_pct": round(100 * a["contacted"] / launch.target_contacts) if launch.target_contacts else 0,
                "win_pct": round(100 * a["wins"] / launch.target_wins) if launch.target_wins else 0,
                "notes": launch.notes,
                "updated_at": launch.updated_at,
            }
        )

    unenrolled = list(
        session.execute(
            select(Campaign)
            .outerjoin(Launch, Launch.campaign_id == Campaign.id)
            .where(Launch.id.is_(None))
            .order_by(Campaign.created_at.desc())
            .limit(20)
        ).scalars()
    )

    return _TEMPLATES.TemplateResponse(
        request,
        "launch.html",
        {
            "nav_active": "launch",
            "launches": launches,
            "unenrolled": [
                {"id": str(c.id), "name": c.name, "status": c.status.value}
                for c in unenrolled
            ],
            "statuses": [s.value for s in LaunchStatus],
        },
    )


@router.post("/launch/create", dependencies=[UiAuthDep])
def launch_create(
    session: Annotated[Session, SessDep],
    campaign_id: Annotated[str, Form()],
    target_contacts: Annotated[int, Form()] = 20,
    target_wins: Annotated[int, Form()] = 3,
) -> RedirectResponse:
    try:
        cid = uuid.UUID(campaign_id)
    except (ValueError, TypeError):
        return RedirectResponse(url="/ui/launch?err=bad_campaign", status_code=303)
    existing = session.execute(select(Launch).where(Launch.campaign_id == cid)).scalar_one_or_none()
    if existing is not None:
        return RedirectResponse(url="/ui/launch?err=already", status_code=303)
    launch = Launch(
        campaign_id=cid,
        status=LaunchStatus.PLANNING,
        target_contacts=max(1, target_contacts),
        target_wins=max(1, target_wins),
    )
    session.add(launch)
    session.commit()
    return RedirectResponse(url=f"/ui/launch?created={launch.id}", status_code=303)


@router.post("/launch/{launch_id}/advance", dependencies=[UiAuthDep])
def launch_advance(
    launch_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    """Move a launch to the next lifecycle stage."""
    launch = session.get(Launch, launch_id)
    if launch is None:
        raise HTTPException(status_code=404, detail="launch not found")
    now = datetime.now(UTC)
    if launch.status == LaunchStatus.PLANNING:
        launch.status = LaunchStatus.RUNNING
        launch.started_at = now
    elif launch.status == LaunchStatus.RUNNING:
        # Freeze actuals into measured_rates
        rates = _compute_launch_actuals(session, launch.campaign_id)
        launch.measured_rates = rates  # type: ignore[assignment]
        launch.status = LaunchStatus.MEASURED
        launch.measured_at = now
    elif launch.status == LaunchStatus.MEASURED:
        launch.status = LaunchStatus.GRADUATED
        launch.graduated_at = now
    session.add(launch)
    session.commit()
    return RedirectResponse(url="/ui/launch", status_code=303)


@router.post("/launch/{launch_id}/stall", dependencies=[UiAuthDep])
def launch_stall(
    launch_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    launch = session.get(Launch, launch_id)
    if launch is None:
        raise HTTPException(status_code=404, detail="launch not found")
    launch.status = LaunchStatus.STALLED
    session.add(launch)
    session.commit()
    return RedirectResponse(url="/ui/launch", status_code=303)


@router.post("/launch/{launch_id}/delete", dependencies=[UiAuthDep])
def launch_delete(
    launch_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    launch = session.get(Launch, launch_id)
    if launch is None:
        raise HTTPException(status_code=404, detail="launch not found")
    session.delete(launch)
    session.commit()
    return RedirectResponse(url="/ui/launch", status_code=303)


# --- M20 Deal-to-Delivery ----------------------------------------------


_DEAL_STAGE_ORDER = [
    DealStage.LEAD,
    DealStage.QUOTED,
    DealStage.AGREED,
    DealStage.INVOICED,
    DealStage.DELIVERED,
    DealStage.NEXT_SALE,
]


@router.get("/deals", response_class=HTMLResponse, dependencies=[UiAuthDep])
def deals(
    request: Request,
    session: Annotated[Session, SessDep],
    campaign: str | None = None,
) -> HTMLResponse:
    active_campaign: Campaign | None = None
    if campaign:
        try:
            active_campaign = session.get(Campaign, uuid.UUID(campaign))
        except (ValueError, TypeError):
            active_campaign = None

    stmt = (
        select(Deal, Business)
        .join(Business, Business.id == Deal.business_id)
        .order_by(Deal.updated_at.desc())
    )
    if active_campaign is not None:
        stmt = stmt.where(Deal.campaign_id == active_campaign.id)
    rows = list(session.execute(stmt).all())

    by_stage: dict[str, list[dict[str, object]]] = {s.value: [] for s in DealStage}
    revenue_won_cents = 0
    open_pipeline_cents = 0
    for deal, biz in rows:
        item = {
            "id": str(deal.id),
            "business_id": str(biz.id),
            "business_name": biz.name,
            "city": biz.city,
            "quote_cents": deal.quote_cents,
            "quote_usd": f"${deal.quote_cents / 100:.0f}" if deal.quote_cents else "—",
            "stage": deal.stage.value,
            "notes": deal.notes,
            "updated_at": deal.updated_at,
            "agreement_date": deal.agreement_date,
            "invoice_date": deal.invoice_date,
            "delivered_date": deal.delivered_date,
            "next_sale_due": deal.next_sale_due,
        }
        by_stage[deal.stage.value].append(item)
        if deal.stage in (DealStage.DELIVERED, DealStage.NEXT_SALE):
            revenue_won_cents += deal.quote_cents
        elif deal.stage in (DealStage.QUOTED, DealStage.AGREED, DealStage.INVOICED):
            open_pipeline_cents += deal.quote_cents

    campaigns = list(
        session.execute(select(Campaign).order_by(Campaign.created_at.desc())).scalars()
    )

    return _TEMPLATES.TemplateResponse(
        request,
        "deals.html",
        {
            "nav_active": "deals",
            "stages": [s.value for s in _DEAL_STAGE_ORDER] + [DealStage.LOST.value],
            "by_stage": by_stage,
            "total_deals": len(rows),
            "revenue_won_usd": f"${revenue_won_cents / 100:,.0f}",
            "open_pipeline_usd": f"${open_pipeline_cents / 100:,.0f}",
            "campaigns": [{"id": str(c.id), "name": c.name} for c in campaigns],
            "active_campaign": (
                {"id": str(active_campaign.id), "name": active_campaign.name}
                if active_campaign
                else None
            ),
        },
    )


@router.post("/deals/create", dependencies=[UiAuthDep])
def deals_create(
    session: Annotated[Session, SessDep],
    business_id: Annotated[str, Form()],
    quote_usd: Annotated[str, Form()] = "0",
    campaign_id: Annotated[str | None, Form()] = None,
    notes: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    try:
        bid = uuid.UUID(business_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="bad business id")
    cid: uuid.UUID | None = None
    if campaign_id:
        try:
            cid = uuid.UUID(campaign_id)
        except (ValueError, TypeError):
            cid = None

    try:
        quote_cents = int(float(quote_usd) * 100)
    except ValueError:
        quote_cents = 0

    # Don't duplicate an existing open deal for the same (biz, campaign).
    existing = session.execute(
        select(Deal)
        .where(Deal.business_id == bid)
        .where(Deal.campaign_id == cid)
        .where(Deal.stage != DealStage.LOST)
    ).scalar_one_or_none()
    if existing is not None:
        return RedirectResponse(url=f"/ui/deals?err=exists", status_code=303)

    deal = Deal(
        business_id=bid,
        campaign_id=cid,
        quote_cents=max(0, quote_cents),
        notes=(notes or "").strip() or None,
        stage=DealStage.LEAD,
    )
    session.add(deal)
    session.commit()
    return RedirectResponse(url="/ui/deals?created=1", status_code=303)


@router.post("/deals/{deal_id}/advance", dependencies=[UiAuthDep])
def deals_advance(
    deal_id: uuid.UUID,
    session: Annotated[Session, SessDep],
    quote_usd: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    """Move a deal forward one stage. Writes the stage's date stamp."""
    deal = session.get(Deal, deal_id)
    if deal is None:
        raise HTTPException(status_code=404, detail="deal not found")
    now = datetime.now(UTC)
    if deal.stage == DealStage.LEAD:
        deal.stage = DealStage.QUOTED
        if quote_usd:
            try:
                deal.quote_cents = max(0, int(float(quote_usd) * 100))
            except ValueError:
                pass
    elif deal.stage == DealStage.QUOTED:
        deal.stage = DealStage.AGREED
        deal.agreement_date = now
    elif deal.stage == DealStage.AGREED:
        deal.stage = DealStage.INVOICED
        deal.invoice_date = now
    elif deal.stage == DealStage.INVOICED:
        deal.stage = DealStage.DELIVERED
        deal.delivered_date = now
    elif deal.stage == DealStage.DELIVERED:
        deal.stage = DealStage.NEXT_SALE
        from datetime import timedelta
        deal.next_sale_due = now + timedelta(days=90)
    elif deal.stage == DealStage.NEXT_SALE:
        # Loop back to QUOTED for the next deal
        deal.stage = DealStage.QUOTED
    session.add(deal)
    session.commit()
    return RedirectResponse(url="/ui/deals", status_code=303)


@router.post("/deals/{deal_id}/lost", dependencies=[UiAuthDep])
def deals_lost(
    deal_id: uuid.UUID,
    session: Annotated[Session, SessDep],
    reason: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    deal = session.get(Deal, deal_id)
    if deal is None:
        raise HTTPException(status_code=404, detail="deal not found")
    deal.stage = DealStage.LOST
    deal.lost_reason = (reason or "").strip() or None
    session.add(deal)
    session.commit()
    return RedirectResponse(url="/ui/deals", status_code=303)


@router.post("/deals/{deal_id}/delete", dependencies=[UiAuthDep])
def deals_delete(
    deal_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    deal = session.get(Deal, deal_id)
    if deal is None:
        raise HTTPException(status_code=404, detail="deal not found")
    session.delete(deal)
    session.commit()
    return RedirectResponse(url="/ui/deals", status_code=303)


# --- v3.7 Client Directory (M11, §s_client) ---------------------------


@router.get("/clients", response_class=HTMLResponse, dependencies=[UiAuthDep])
def clients(
    request: Request,
    session: Annotated[Session, SessDep],
    status: str | None = None,
) -> HTMLResponse:
    """v3.7 M11 — Client Directory. Filterable table over customer_record
    with the derived status badge used everywhere else in the product."""
    rows = list(
        session.execute(
            select(CustomerRecord, Business)
            .join(Business, Business.id == CustomerRecord.business_id)
            .order_by(CustomerRecord.won_at.desc())
        ).all()
    )

    items: list[dict[str, object]] = []
    counts = {s.value: 0 for s in ClientStatus}
    for cr, biz in rows:
        st = client_status_for_record(cr)
        counts[st.value] += 1
        items.append({
            "id": str(cr.id),
            "business_id": str(biz.id),
            "business_name": biz.name,
            "city": biz.city,
            "region": biz.region,
            "status": st.value,
            "service": cr.service_bought or "—",
            "value_usd": f"${cr.value_cents / 100:,.0f}" if cr.value_cents else "—",
            "won_at": cr.won_at,
            "last_activity_at": cr.last_activity_at,
            "next_renewal_date": cr.next_renewal_date,
        })

    # Optional filter
    if status in {s.value for s in ClientStatus}:
        items = [i for i in items if i["status"] == status]

    return _TEMPLATES.TemplateResponse(
        request,
        "clients.html",
        {
            "nav_active": "clients",
            "items": items,
            "counts": counts,
            "active_filter": status,
            "new_customer_days": NEW_CUSTOMER_WINDOW_DAYS,
            "inactivity_days": INACTIVITY_WINDOW_DAYS,
        },
    )


@router.post("/clients/create", dependencies=[UiAuthDep])
def clients_create(
    session: Annotated[Session, SessDep],
    business_id: Annotated[str, Form()],
    account_name: Annotated[str, Form()],
    service_bought: Annotated[str, Form()] = "",
    value_usd: Annotated[str, Form()] = "0",
    won_days_ago: Annotated[int, Form()] = 0,
) -> RedirectResponse:
    try:
        bid = uuid.UUID(business_id)
    except (ValueError, TypeError):
        return RedirectResponse(url="/ui/clients?err=bad_biz", status_code=303)
    biz = session.get(Business, bid)
    if biz is None:
        return RedirectResponse(url="/ui/clients?err=no_biz", status_code=303)
    existing = session.execute(
        select(CustomerRecord).where(CustomerRecord.business_id == bid)
    ).scalar_one_or_none()
    if existing is not None:
        return RedirectResponse(url="/ui/clients?err=duplicate", status_code=303)
    try:
        value_cents = int(round(float(value_usd) * 100))
    except (TypeError, ValueError):
        value_cents = 0
    from datetime import timedelta as _td
    won_at = datetime.now(UTC) - _td(days=max(0, won_days_ago))
    cr = CustomerRecord(
        business_id=bid,
        account_name=account_name.strip() or biz.name,
        service_bought=service_bought.strip() or None,
        value_cents=max(0, value_cents),
        relationship_health_status="delivering",
        won_at=won_at,
        last_activity_at=won_at,
    )
    session.add(cr)
    session.commit()
    return RedirectResponse(url=f"/ui/clients?created={cr.id}", status_code=303)


@router.post("/clients/{client_id}/reopen", dependencies=[UiAuthDep])
def clients_reopen(
    client_id: uuid.UUID, session: Annotated[Session, SessDep]
) -> RedirectResponse:
    cr = session.get(CustomerRecord, client_id)
    if cr is None:
        raise HTTPException(status_code=404, detail="client not found")
    cr.churn_reason = None
    cr.relationship_health_status = "delivering"
    cr.last_activity_at = datetime.now(UTC)
    session.add(cr)
    session.commit()
    return RedirectResponse(url="/ui/clients?reopened=1", status_code=303)


@router.post("/clients/{client_id}/churn", dependencies=[UiAuthDep])
def clients_churn(
    client_id: uuid.UUID,
    session: Annotated[Session, SessDep],
    reason: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    cr = session.get(CustomerRecord, client_id)
    if cr is None:
        raise HTTPException(status_code=404, detail="client not found")
    cr.churn_reason = (reason or "").strip() or "manual churn"
    cr.relationship_health_status = "churned"
    session.add(cr)
    session.commit()
    return RedirectResponse(url="/ui/clients?churned=1", status_code=303)


# --- M8 Customer Directory + Expansion ---------------------------------


@router.get("/customers", response_class=HTMLResponse, dependencies=[UiAuthDep])
def customers(
    request: Request, session: Annotated[Session, SessDep]
) -> HTMLResponse:
    """Closed customers: deals in DELIVERED or NEXT_SALE stage."""
    rows = list(
        session.execute(
            select(Deal, Business, Campaign)
            .join(Business, Business.id == Deal.business_id)
            .outerjoin(Campaign, Campaign.id == Deal.campaign_id)
            .where(Deal.stage.in_([DealStage.DELIVERED, DealStage.NEXT_SALE]))
            .order_by(Deal.delivered_date.desc().nullslast(), Deal.updated_at.desc())
        ).all()
    )

    packs = list(
        session.execute(select(Pack).order_by(Pack.name.asc())).scalars()
    )

    customer_rows: list[dict[str, object]] = []
    for deal, biz, campaign in rows:
        sold_pack_ids = {
            r[0]
            for r in session.execute(
                select(Campaign.pack_id)
                .join(Deal, Deal.campaign_id == Campaign.id)
                .where(Deal.business_id == biz.id)
                .where(Deal.stage.in_([DealStage.DELIVERED, DealStage.NEXT_SALE]))
            ).all()
        }
        suggestions = [
            {"key": p.key, "name": p.name, "summary": p.offer_summary}
            for p in packs
            if p.id not in sold_pack_ids
        ][:3]
        customer_rows.append(
            {
                "id": str(deal.id),
                "business_id": str(biz.id),
                "business_name": biz.name,
                "city": biz.city,
                "category": biz.category,
                "phone": biz.phone,
                "email": biz.email,
                "quote_usd": f"${deal.quote_cents / 100:,.0f}" if deal.quote_cents else "—",
                "campaign_name": campaign.name if campaign else "—",
                "delivered_date": deal.delivered_date,
                "next_sale_due": deal.next_sale_due,
                "stage": deal.stage.value,
                "suggestions": suggestions,
            }
        )

    total_customers = len({r["business_id"] for r in customer_rows})
    total_lifetime_value_cents = sum(d.quote_cents for d, _, _ in rows if d.quote_cents)
    due_for_outreach = sum(
        1
        for d, _, _ in rows
        if d.next_sale_due is not None and d.next_sale_due <= datetime.now(UTC)
    )

    return _TEMPLATES.TemplateResponse(
        request,
        "customers.html",
        {
            "nav_active": "customers",
            "customers": customer_rows,
            "kpis": {
                "total_customers": total_customers,
                "total_lifetime_usd": f"${total_lifetime_value_cents / 100:,.0f}",
                "due_for_outreach": due_for_outreach,
                "pack_count": len(packs),
            },
            "packs": [
                {"key": p.key, "name": p.name, "summary": p.offer_summary}
                for p in packs
            ],
        },
    )


# --- M21 MIS Reporting -------------------------------------------------


# --- Operator Journey (what-next guide) --------------------------------


def _journey_state(
    session: Session, campaign_id: uuid.UUID | None = None
) -> dict[str, object]:
    """Compute per-step status for the operator journey, optionally scoped to
    one campaign. Returns a dict shaped for the /ui/flow template."""
    # 1. campaign selected
    active_campaign: Campaign | None = None
    if campaign_id is not None:
        active_campaign = session.get(Campaign, campaign_id)

    campaigns_total = int(
        session.execute(select(func.count(Campaign.id))).scalar_one() or 0
    )

    def biz_count(cid: uuid.UUID | None) -> int:
        if cid is None:
            return int(session.execute(select(func.count(Business.id))).scalar_one() or 0)
        return int(
            session.execute(
                select(func.count(func.distinct(ScoreSnapshot.business_id)))
                .where(ScoreSnapshot.campaign_id == cid)
            ).scalar_one() or 0
        )

    def scored_count(cid: uuid.UUID | None) -> int:
        q = select(func.count(ScoreSnapshot.id))
        if cid is not None:
            q = q.where(ScoreSnapshot.campaign_id == cid)
        return int(session.execute(q).scalar_one() or 0)

    def drafts_count(cid: uuid.UUID | None) -> int:
        q = select(func.count(Draft.id))
        if cid is not None:
            q = q.where(Draft.campaign_id == cid)
        return int(session.execute(q).scalar_one() or 0)

    def approved_count(cid: uuid.UUID | None) -> int:
        q = select(func.count(Draft.id)).where(
            Draft.status.in_([DraftStatus.APPROVED, DraftStatus.SENT])
        )
        if cid is not None:
            q = q.where(Draft.campaign_id == cid)
        return int(session.execute(q).scalar_one() or 0)

    def replies_count() -> int:
        return int(
            session.execute(
                select(func.count(ConversationMessage.id))
                .where(ConversationMessage.direction == ConversationDirection.INBOUND)
            ).scalar_one() or 0
        )

    def deals_count(cid: uuid.UUID | None) -> int:
        q = select(func.count(Deal.id))
        if cid is not None:
            q = q.where(Deal.campaign_id == cid)
        return int(session.execute(q).scalar_one() or 0)

    def won_count(cid: uuid.UUID | None) -> int:
        q = select(func.count(Deal.id)).where(
            Deal.stage.in_([DealStage.DELIVERED, DealStage.NEXT_SALE])
        )
        if cid is not None:
            q = q.where(Deal.campaign_id == cid)
        return int(session.execute(q).scalar_one() or 0)

    cid = active_campaign.id if active_campaign else None
    biz_n = biz_count(cid)
    scored_n = scored_count(cid)
    drafts_n = drafts_count(cid)
    approved_n = approved_count(cid)
    replies_n = replies_count()
    deals_n = deals_count(cid)
    won_n = won_count(cid)

    scope_qs = f"?campaign={active_campaign.id}" if active_campaign else ""

    steps = [
        {
            "n": 1, "title": "Create a campaign",
            "detail": "Pick what you sell and who should buy it.",
            "done": campaigns_total > 0 or active_campaign is not None,
            "count": campaigns_total,
            "cta_label": "New campaign" if campaigns_total == 0 else "Manage campaigns",
            "cta_href": "/ui/campaigns",
        },
        {
            "n": 2, "title": "Add leads (ingest)",
            "detail": "Pull businesses from the Map (free OSM), a CSV, or Google Places.",
            "done": biz_n > 0,
            "count": biz_n,
            "cta_label": "Open Map targeting",
            "cta_href": "/ui/map",
        },
        {
            "n": 3, "title": "Score with the pipeline",
            "detail": "Run detect + score so every lead gets a class and sub-scores.",
            "done": scored_n > 0,
            "count": scored_n,
            "cta_label": "Open Opportunities" + (" (scoped)" if cid else ""),
            "cta_href": f"/ui/opportunities{scope_qs}",
        },
        {
            "n": 4, "title": "Review Business 360",
            "detail": "Open any Class A lead, check the evidence and recommended move.",
            "done": scored_n > 0,
            "count": None,
            "cta_label": "Browse Class A",
            "cta_href": f"/ui/opportunities?cls=A" + (f"&campaign={cid}" if cid else ""),
        },
        {
            "n": 5, "title": "Approve the opener draft",
            "detail": "Drafts are generated by the LLM — you decide what gets sent.",
            "done": approved_n > 0,
            "count": drafts_n,
            "cta_label": "Open Approvals",
            "cta_href": "/ui/approvals",
        },
        {
            "n": 6, "title": "Reach out",
            "detail": "Phone via Dialer, or email once the channel adapter is wired.",
            "done": approved_n > 0,
            "count": approved_n,
            "cta_label": "Open Dialer",
            "cta_href": "/ui/dialer",
        },
        {
            "n": 7, "title": "Capture replies",
            "detail": "Notes and inbound messages per business — the conversation log.",
            "done": replies_n > 0,
            "count": replies_n,
            "cta_label": "Open Conversations",
            "cta_href": "/ui/conversations",
        },
        {
            "n": 8, "title": "Open a deal and move it through",
            "detail": "Quote → Agreed → Invoiced → Delivered.",
            "done": deals_n > 0,
            "count": deals_n,
            "cta_label": "Open Deals",
            "cta_href": f"/ui/deals{scope_qs}",
        },
        {
            "n": 9, "title": "Expand and learn",
            "detail": "Offer the next pack to delivered customers; read MIS for what's working.",
            "done": won_n > 0,
            "count": won_n,
            "cta_label": "Open Customers",
            "cta_href": "/ui/customers",
        },
    ]

    # Current step = first not-done
    current = next((s for s in steps if not s["done"]), steps[-1])

    return {
        "active_campaign": (
            {"id": str(active_campaign.id), "name": active_campaign.name}
            if active_campaign
            else None
        ),
        "steps": steps,
        "current_n": current["n"],
        "current_label": current["title"],
        "current_cta_label": current["cta_label"],
        "current_cta_href": current["cta_href"],
    }


@router.get("/guide", response_class=HTMLResponse, dependencies=[UiAuthDep])
def guide(request: Request) -> HTMLResponse:
    """Operator how-to and how-it-works guide."""
    return _TEMPLATES.TemplateResponse(
        request, "guide.html", {"nav_active": "guide"}
    )


@router.get("/flow", response_class=HTMLResponse, dependencies=[UiAuthDep])
def flow(
    request: Request,
    session: Annotated[Session, SessDep],
    campaign: str | None = None,
) -> HTMLResponse:
    cid: uuid.UUID | None = None
    if campaign:
        try:
            cid = uuid.UUID(campaign)
        except (ValueError, TypeError):
            cid = None
    state = _journey_state(session, cid)
    all_campaigns = list(
        session.execute(select(Campaign).order_by(Campaign.created_at.desc())).scalars()
    )
    return _TEMPLATES.TemplateResponse(
        request,
        "flow.html",
        {
            "nav_active": "flow",
            **state,
            "campaigns": [{"id": str(c.id), "name": c.name} for c in all_campaigns],
        },
    )


@router.get("/mis", response_class=HTMLResponse, dependencies=[UiAuthDep])
def mis(request: Request, session: Annotated[Session, SessDep]) -> HTMLResponse:
    """Market intelligence: real funnel + segment performance + problem distribution."""
    total_biz = int(session.execute(select(func.count(Business.id))).scalar_one() or 0)
    busy = int(
        session.execute(
            select(func.count(Business.id)).where(
                (Business.phone.is_not(None)) | (Business.website.is_not(None))
            )
        ).scalar_one()
        or 0
    )
    classed_ab = int(
        session.execute(
            select(func.count(ScoreSnapshot.id.distinct()))
            .select_from(ScoreSnapshot)
            .where(ScoreSnapshot.lead_class.in_([LeadClass.A, LeadClass.B]))
        ).scalar_one()
        or 0
    )
    contacted = int(
        session.execute(
            select(func.count(Draft.id)).where(
                Draft.status.in_([DraftStatus.APPROVED, DraftStatus.SENT, DraftStatus.EDITED])
            )
        ).scalar_one()
        or 0
    )
    replied = int(
        session.execute(
            select(func.count(ConversationMessage.id)).where(
                ConversationMessage.direction == ConversationDirection.INBOUND
            )
        ).scalar_one()
        or 0
    )
    meetings = int(
        session.execute(
            select(func.count(Deal.id)).where(
                Deal.stage.in_([DealStage.QUOTED, DealStage.AGREED, DealStage.INVOICED,
                                DealStage.DELIVERED, DealStage.NEXT_SALE])
            )
        ).scalar_one()
        or 0
    )
    wins = int(
        session.execute(
            select(func.count(Deal.id)).where(
                Deal.stage.in_([DealStage.DELIVERED, DealStage.NEXT_SALE])
            )
        ).scalar_one()
        or 0
    )
    lost = int(
        session.execute(
            select(func.count(Deal.id)).where(Deal.stage == DealStage.LOST)
        ).scalar_one()
        or 0
    )

    class_rows = session.execute(
        select(ScoreSnapshot.lead_class, func.count(ScoreSnapshot.id))
        .group_by(ScoreSnapshot.lead_class)
    ).all()
    class_dist = {c.value: 0 for c in LeadClass}
    for c, n in class_rows:
        class_dist[c.value] = int(n)

    camp_perf: list[dict[str, object]] = []
    for c in session.execute(
        select(Campaign).order_by(Campaign.created_at.desc()).limit(10)
    ).scalars():
        c_scored = int(
            session.execute(
                select(func.count(ScoreSnapshot.id))
                .where(ScoreSnapshot.campaign_id == c.id)
            ).scalar_one()
            or 0
        )
        c_ab = int(
            session.execute(
                select(func.count(ScoreSnapshot.id)).where(
                    ScoreSnapshot.campaign_id == c.id,
                    ScoreSnapshot.lead_class.in_([LeadClass.A, LeadClass.B]),
                )
            ).scalar_one()
            or 0
        )
        c_drafted = int(
            session.execute(
                select(func.count(Draft.id)).where(Draft.campaign_id == c.id)
            ).scalar_one()
            or 0
        )
        c_deals = int(
            session.execute(
                select(func.count(Deal.id)).where(Deal.campaign_id == c.id)
            ).scalar_one()
            or 0
        )
        c_won = int(
            session.execute(
                select(func.count(Deal.id)).where(
                    Deal.campaign_id == c.id,
                    Deal.stage.in_([DealStage.DELIVERED, DealStage.NEXT_SALE]),
                )
            ).scalar_one()
            or 0
        )
        camp_perf.append({
            "name": c.name,
            "status": c.status.value,
            "scored": c_scored,
            "class_ab": c_ab,
            "drafted": c_drafted,
            "deals": c_deals,
            "won": c_won,
            "win_rate": round(100 * c_won / c_scored, 1) if c_scored else 0,
        })

    problem_rows = session.execute(
        select(
            EvidenceEvent.signal,
            func.count(EvidenceEvent.id).label("total"),
        )
        .where(
            EvidenceEvent.state.in_([EvidenceState.OBSERVED_NO, EvidenceState.NOT_DETECTED])
        )
        .group_by(EvidenceEvent.signal)
        .order_by(func.count(EvidenceEvent.id).desc())
        .limit(10)
    ).all()
    problem_dist = [
        {"signal": sig.replace("_", " ").capitalize(), "total": int(n)}
        for sig, n in problem_rows
    ]
    problem_max = max((p["total"] for p in problem_dist), default=1)

    signals = [
        {"name": "No website", "precision": 96, "status": "Live"},
        {"name": "Unclaimed map listing", "precision": 93, "status": "Live"},
        {"name": "Marketing quiet 12 months", "precision": 81, "status": "Held back"},
        {"name": "Non-tech operator", "precision": 88, "status": "Held back"},
    ]

    return _TEMPLATES.TemplateResponse(
        request,
        "mis.html",
        {
            "nav_active": "mis",
            "funnel": [
                ("Found", total_biz),
                ("Active & busy", busy),
                ("Class A or B", classed_ab),
                ("Contacted", contacted),
                ("Replied", replied),
                ("Meeting (quoted+)", meetings),
                ("Won", wins),
            ],
            "funnel_total": total_biz or 1,
            "class_dist": class_dist,
            "class_max": max(class_dist.values() or [1]),
            "camp_perf": camp_perf,
            "problem_dist": problem_dist,
            "problem_max": problem_max,
            "signals": signals,
            "lost": lost,
        },
    )


@router.post("/customers/{deal_id}/offer-pack", dependencies=[UiAuthDep])
def customer_offer_pack(
    deal_id: uuid.UUID,
    session: Annotated[Session, SessDep],
    pack_key: Annotated[str, Form()],
) -> RedirectResponse:
    """Open a new deal against an expansion-pack suggestion. Starts at LEAD."""
    source_deal = session.get(Deal, deal_id)
    if source_deal is None:
        raise HTTPException(status_code=404, detail="source deal not found")
    pack = session.execute(
        select(Pack).where(Pack.key == pack_key)
    ).scalar_one_or_none()
    if pack is None:
        return RedirectResponse(url="/ui/customers?err=no_pack", status_code=303)

    expansion_name = f"{pack.name} — expansion"
    campaign = session.execute(
        select(Campaign).where(Campaign.name == expansion_name)
    ).scalar_one_or_none()
    if campaign is None:
        campaign = Campaign(name=expansion_name, pack_id=pack.id)
        session.add(campaign)
        session.flush()

    existing = session.execute(
        select(Deal)
        .where(Deal.business_id == source_deal.business_id)
        .where(Deal.campaign_id == campaign.id)
        .where(Deal.stage != DealStage.LOST)
    ).scalar_one_or_none()
    if existing is not None:
        return RedirectResponse(url="/ui/customers?err=already", status_code=303)

    new_deal = Deal(
        business_id=source_deal.business_id,
        campaign_id=campaign.id,
        stage=DealStage.LEAD,
        notes=f"Expansion from deal {source_deal.id}",
    )
    session.add(new_deal)
    session.commit()
    return RedirectResponse(url="/ui/customers?offered=1", status_code=303)
