"""Pipeline stage implementations.

Each stage is a plain async function that takes (session, business_id,
campaign_id, run_id) and progresses one unit of work. Workers wrap these in
a `pipeline_run` row for idempotency and error capture.

Side-effect split:
    Collect:  SourceAdapter.fetch → source_record rows
    Resolve:  dedupe/upsert → business row
    Vitality: cheap liveness check (website present) — gates expensive stages
    Detect:   run registered DetectorProtocol instances → evidence_event rows
    Audit:    enforce product rule 12 (AI-cited span) — rechecks persisted data
    Score:    fold() + score() → score_snapshot row (immutable)
    Contact:  ContactProvider.enrich (stub for v1)
    Draft:    ModelClient.generate → draft row (PENDING)
    Approve:  operator action from UI; worker just enforces policy.check()
    Send:     ChannelAdapter.send → marks draft SENT, emits outcome stub
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from leadbeast.adapters import ChannelAdapter, ModelClient
from leadbeast.adapters.registry import registry
from leadbeast.db.models import (
    Business,
    CallTask,
    CallTaskStatus,
    Campaign,
    Draft,
    DraftStatus,
    EvidenceEvent,
    EvidenceState,
    PipelineRun,
    ScoreSnapshot,
    SourceRecord,
    StageName,
)
from leadbeast.detectors import ALL_DETECTORS
from leadbeast.evidence import fold
from leadbeast.logging import get_logger
from leadbeast.policy import PolicyProfile, check as policy_check
from leadbeast.scoring import score as score_fn

log = get_logger("pipeline.stages")


def _begin_stage(
    session: Session,
    *,
    business_id: uuid.UUID,
    campaign_id: uuid.UUID,
    stage: StageName,
    run_id: uuid.UUID,
) -> PipelineRun | None:
    """Create a pipeline_run row. Returns None if:
      - idempotency: (business, campaign, stage, run) already ran, OR
      - the referenced business or campaign no longer exists (stale job
        from a wiped DB — the FK insert would blow up otherwise and
        poison the worker).
    """
    if session.get(Business, business_id) is None:
        log.info("stage.skip.business_missing", business_id=str(business_id), stage=stage.value)
        return None
    if session.get(Campaign, campaign_id) is None:
        log.info("stage.skip.campaign_missing", campaign_id=str(campaign_id), stage=stage.value)
        return None
    existing = session.execute(
        select(PipelineRun).where(
            PipelineRun.business_id == business_id,
            PipelineRun.campaign_id == campaign_id,
            PipelineRun.stage == stage,
            PipelineRun.run_id == run_id,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return None
    row = PipelineRun(
        business_id=business_id,
        campaign_id=campaign_id,
        stage=stage,
        run_id=run_id,
        status="running",
    )
    session.add(row)
    session.flush()
    return row


def _finish_stage(session: Session, run_row: PipelineRun, *, error: str | None = None) -> None:
    run_row.finished_at = datetime.now(UTC)
    run_row.status = "failed" if error else "done"
    run_row.error = error
    session.add(run_row)
    session.flush()


# --- Resolve ------------------------------------------------------------


def resolve_business(session: Session, *, source_record_id: uuid.UUID) -> uuid.UUID:
    """Create or match a business from a source_record. Keyed by normalized name + city."""
    rec = session.get(SourceRecord, source_record_id)
    if rec is None:
        raise ValueError(f"SourceRecord {source_record_id} not found")
    if rec.business_id is not None:
        return rec.business_id

    name = str(rec.raw.get("name", "")).strip()
    city = str(rec.raw.get("city") or "").strip() or None
    normalized = _normalize_name(name)

    # Pick the oldest matching business. The dedupe key `(normalized_name,
    # city)` is not strict enough to guarantee uniqueness — ~48% of OSM
    # records have no city, so historic imports can leave several rows
    # with the same `(name, NULL)` tuple. If we crashed on multiple
    # matches the whole ingest job would roll back; instead pick a
    # deterministic winner (oldest) so new SourceRecords consistently
    # attach to the same existing Business and all its evidence/score
    # history stays coherent.
    stmt = (
        select(Business)
        .where(Business.normalized_name == normalized)
        .order_by(Business.created_at.asc())
        .limit(1)
    )
    if city:
        stmt = stmt.where(Business.city == city)
    biz = session.execute(stmt).scalar_one_or_none()

    if biz is None:
        biz = Business(
            name=name,
            normalized_name=normalized,
            website=rec.raw.get("website") or None,
            phone=rec.raw.get("phone") or None,
            email=rec.raw.get("email") or None,
            address=rec.raw.get("address") or None,
            city=city,
            region=rec.raw.get("region") or None,
            country=rec.raw.get("country") or None,
            category=rec.raw.get("category") or None,
            latitude=_as_decimal(rec.raw.get("latitude")),
            longitude=_as_decimal(rec.raw.get("longitude")),
            employee_count_est=_as_int(rec.raw.get("employee_count_est")),
        )
        session.add(biz)
        session.flush()

    rec.business_id = biz.id
    session.add(rec)
    session.flush()
    return biz.id


def _normalize_name(name: str) -> str:
    return " ".join(name.lower().strip().split())


def _as_decimal(v: object) -> Decimal | None:
    if v is None:
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def _as_int(v: object) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(float(v))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


# --- Detect -------------------------------------------------------------


async def detect_stage(
    session: Session,
    *,
    business_id: uuid.UUID,
    campaign_id: uuid.UUID,
    run_id: uuid.UUID,
) -> int:
    row = _begin_stage(
        session,
        business_id=business_id,
        campaign_id=campaign_id,
        stage=StageName.DETECT,
        run_id=run_id,
    )
    if row is None:
        return 0

    try:
        biz = session.get(Business, business_id)
        if biz is None:
            _finish_stage(session, row, error="business not found")
            return 0

        # Attach any cached SourceRecord payloads so offline detectors can read
        # Places place_ids, OSM tags, etc. without a network call.
        from leadbeast.db.models import SourceRecord  # local to avoid cycle

        src_rows = session.execute(
            select(SourceRecord).where(SourceRecord.business_id == business_id)
        ).scalars().all()
        source_records = [
            {
                "source_key": sr.source_key,
                "external_id": sr.external_id,
                "raw": sr.raw or {},
            }
            for sr in src_rows
        ]

        business_blob = {
            "name": biz.name,
            "website": biz.website,
            "phone": biz.phone,
            "email": biz.email,
            "address": biz.address,
            "city": biz.city,
            "region": biz.region,
            "country": biz.country,
            "category": biz.category,
            "source_records": source_records,
        }

        # One short AI prompt per business covers every AI-inferable
        # signal at once (backlinks, branding, AEO, GEO, FB/IG activity).
        # Each AI-backed detector reads its own slot instead of making
        # its own LLM call — 6× fewer requests + stays under Groq's rate
        # limit. Cache attached to the shared business_blob dict.
        from leadbeast.detectors._ai_audit import audit_business

        try:
            business_blob["_ai_audit"] = await audit_business(business_blob)
        except Exception as exc:  # noqa: BLE001
            log.warning("ai_audit.outer_error", error=str(exc))
            business_blob["_ai_audit"] = {}
        written = 0
        for DetectorCls in ALL_DETECTORS:
            det = DetectorCls()
            try:
                results = await det.run(business=business_blob)
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "detector.run_failed",
                    detector=DetectorCls.__name__,
                    business_id=str(business_id),
                    error=str(exc),
                )
                continue
            for r in results:
                # DB constraint `ck_ai_extracted_requires_span` rejects
                # rows with ai_extracted=True but ai_span=NULL. If a
                # detector forgot to attach the AI span (common bug —
                # social_presence did this and poisoned the entire batch),
                # downgrade ai_extracted to False rather than crash the
                # whole detect stage on this business.
                ai_extracted = bool(r.ai_extracted) and bool(r.ai_span)
                ev = EvidenceEvent(
                    business_id=business_id,
                    signal=r.signal,
                    state=r.state,
                    value=r.value,
                    source_key=det.key if hasattr(det, "key") else "detector",
                    detector_version=r.detector_version,
                    confidence=r.confidence,
                    ai_extracted=ai_extracted,
                    ai_span=r.ai_span if ai_extracted else None,
                    observed_at=datetime.now(UTC),
                )
                session.add(ev)
                written += 1
        session.flush()
        _finish_stage(session, row)
        return written
    except Exception as exc:  # pragma: no cover
        _finish_stage(session, row, error=str(exc))
        raise


# --- Score --------------------------------------------------------------


def score_business(
    session: Session,
    *,
    business_id: uuid.UUID,
    campaign_id: uuid.UUID,
    run_id: uuid.UUID,
) -> ScoreSnapshot | None:
    row = _begin_stage(
        session,
        business_id=business_id,
        campaign_id=campaign_id,
        stage=StageName.SCORE,
        run_id=run_id,
    )
    if row is None:
        return None

    try:
        events = session.execute(
            select(EvidenceEvent).where(EvidenceEvent.business_id == business_id)
        ).scalars().all()
        resolved = fold(list(events))
        campaign = session.get(Campaign, campaign_id)
        pack_weights: dict[str, object] = {}
        pack_version = "default/0.1.0"
        if campaign is not None and campaign.pack is not None:
            pack_weights = dict(campaign.pack.weights or {})
            pack_version = f"{campaign.pack.key}/{campaign.pack.id}"

        result = score_fn(resolved, pack_version=pack_version, pack_weights=pack_weights)
        snap = ScoreSnapshot(
            business_id=business_id,
            campaign_id=campaign_id,
            score=result.score,
            lead_class=result.lead_class,
            confidence=result.confidence,
            sub_scores=result.sub_scores,  # type: ignore[arg-type]
            reasons=result.reasons,  # type: ignore[arg-type]
            pack_version=pack_version,
            evidence_hash=result.evidence_hash,
        )
        session.add(snap)
        session.flush()

        # Auto-queue into the Dialer: every scored business with a phone
        # becomes callable without an explicit "Call Class A/B" click.
        # Guarded by a dedupe check so re-scoring doesn't add duplicates
        # and already-completed CallTasks stay out of the way.
        biz = session.get(Business, business_id)
        if biz is not None and biz.phone:
            existing = session.execute(
                select(CallTask.id).where(CallTask.business_id == business_id)
            ).scalar_one_or_none()
            if existing is None:
                session.add(
                    CallTask(
                        business_id=business_id,
                        priority=int(result.score),
                        status=CallTaskStatus.QUEUED,
                    )
                )
                session.flush()

        _finish_stage(session, row)
        return snap
    except Exception as exc:  # pragma: no cover
        _finish_stage(session, row, error=str(exc))
        raise


# --- Draft --------------------------------------------------------------


async def draft_stage(
    session: Session,
    *,
    business_id: uuid.UUID,
    campaign_id: uuid.UUID,
    run_id: uuid.UUID,
) -> Draft | None:
    row = _begin_stage(
        session,
        business_id=business_id,
        campaign_id=campaign_id,
        stage=StageName.DRAFT,
        run_id=run_id,
    )
    if row is None:
        return None

    try:
        biz = session.get(Business, business_id)
        campaign = session.get(Campaign, campaign_id)
        if biz is None or campaign is None:
            _finish_stage(session, row, error="business or campaign missing")
            return None

        latest_snap = session.execute(
            select(ScoreSnapshot)
            .where(
                ScoreSnapshot.business_id == business_id,
                ScoreSnapshot.campaign_id == campaign_id,
            )
            .order_by(ScoreSnapshot.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        # Same Groq↔Gemini round-robin as the audit stage so one 429
        # doesn't produce a visible "[Draft auto-fallback]" banner. If
        # the registered primary errors (typical: Groq 429), we retry
        # against Gemini with the same prompt before giving up.
        from leadbeast.adapters.model.gemini import GeminiModel
        from leadbeast.config import get_settings

        providers: list[ModelClient] = []
        try:
            providers.append(registry.get(ModelClient))
        except LookupError:
            pass
        if get_settings().gemini_api_key:
            providers.append(GeminiModel())

        offer = campaign.pack.offer_summary if campaign.pack else "a 1-page visibility diagnostic"
        system = (
            "You write short, specific cold-outreach openers for local businesses. "
            "No fluff, 2-3 sentences, one clear ask. Never fabricate claims."
        )
        prompt = (
            f"Business: {biz.name}\n"
            f"City: {biz.city or 'unknown'}\n"
            f"Offer: {offer}\n"
            "Write an opener that references one specific visibility gap and asks for 10 minutes."
        )
        body = ""
        last_err: str | None = None
        for p in providers:
            try:
                body = await p.generate(system=system, prompt=prompt, max_tokens=512)
                if body and body.strip():
                    if p is not providers[0]:
                        log.info(
                            "draft.fallback_hit",
                            provider=getattr(p, "key", type(p).__name__),
                            business_id=str(business_id),
                        )
                    break
            except Exception as model_exc:  # noqa: BLE001
                last_err = f"{type(model_exc).__name__}: {model_exc}"
                continue
        if not body or not body.strip():
            # Both providers failed. Record an operator-visible placeholder
            # so they can edit rather than staring at an empty draft.
            body = (
                f"[Draft provider fallback — all models failed: {last_err or 'empty response'}]\n\n"
                f"Hi {biz.name}, quick note about {offer}. "
                "Want me to send you a 10-minute summary of what I found?"
            )
        if not body.strip():
            body = f"Hi — quick note from {offer}. Interested in a 10-minute chat?"

        subject = f"A quick visibility note for {biz.name}"
        # Upsert against the (business, campaign, channel) unique constraint so
        # re-running the pipeline refreshes the draft instead of 500-ing.
        existing = session.execute(
            select(Draft).where(
                Draft.business_id == business_id,
                Draft.campaign_id == campaign_id,
                Draft.channel == "email",
            )
        ).scalar_one_or_none()
        if existing is not None:
            # Only refresh if still editable (PENDING/EDITED) — don't clobber a
            # SENT draft.
            if existing.status in (DraftStatus.PENDING, DraftStatus.EDITED):
                existing.subject = subject
                existing.body = body
                existing.score_snapshot_id = latest_snap.id if latest_snap else None
                session.add(existing)
                session.flush()
                _finish_stage(session, row)
                return existing
            _finish_stage(session, row, error=f"draft already {existing.status.value}")
            return None
        draft = Draft(
            business_id=business_id,
            campaign_id=campaign_id,
            channel="email",
            subject=subject,
            body=body,
            status=DraftStatus.PENDING,
            score_snapshot_id=latest_snap.id if latest_snap else None,
        )
        session.add(draft)
        session.flush()
        _finish_stage(session, row)
        return draft
    except Exception as exc:  # pragma: no cover
        _finish_stage(session, row, error=str(exc))
        raise


# --- Approve ------------------------------------------------------------


def approve_draft(
    session: Session,
    *,
    draft_id: uuid.UUID,
    approver_id: uuid.UUID | None,
    edited_body: str | None = None,
) -> Draft:
    draft = session.get(Draft, draft_id)
    if draft is None:
        raise ValueError(f"Draft {draft_id} not found")
    if draft.status not in (DraftStatus.PENDING, DraftStatus.EDITED):
        raise ValueError(f"Draft {draft_id} is {draft.status.value}, cannot approve")

    biz = session.get(Business, draft.business_id)
    if biz is None:
        raise ValueError("Business missing")

    latest_snap = session.execute(
        select(ScoreSnapshot)
        .where(ScoreSnapshot.business_id == draft.business_id)
        .order_by(ScoreSnapshot.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if latest_snap is None:
        raise ValueError("No score snapshot — cannot run policy check")

    events = session.execute(
        select(EvidenceEvent).where(EvidenceEvent.business_id == draft.business_id)
    ).scalars().all()
    resolved = fold(list(events))

    from leadbeast.scoring import ScoreResult
    sr = ScoreResult(
        score=latest_snap.score,
        lead_class=latest_snap.lead_class,
        confidence=latest_snap.confidence,
        sub_scores=latest_snap.sub_scores,  # type: ignore[arg-type]
        reasons=latest_snap.reasons,  # type: ignore[arg-type]
        evidence_hash=latest_snap.evidence_hash,
    )

    result = policy_check(
        score=sr,
        resolved=resolved,
        channel=draft.channel,
        profile=PolicyProfile(),
        signal_precisions={},
        has_email=bool(biz.email),
        has_phone=bool(biz.phone),
    )
    if not result.allowed:
        raise ValueError(f"Policy blocked approval: {'; '.join(result.reasons)}")

    if edited_body is not None:
        draft.body = edited_body
        draft.status = DraftStatus.EDITED
    draft.status = DraftStatus.APPROVED
    draft.approved_by = approver_id
    draft.approved_at = datetime.now(UTC)
    session.add(draft)
    session.flush()
    return draft


# --- Send ---------------------------------------------------------------


async def send_draft(session: Session, *, draft_id: uuid.UUID) -> Draft:
    draft = session.get(Draft, draft_id)
    if draft is None:
        raise ValueError(f"Draft {draft_id} not found")
    if draft.status != DraftStatus.APPROVED:
        raise ValueError(f"Draft {draft_id} not approved")

    biz = session.get(Business, draft.business_id)
    if biz is None or not biz.email:
        raise ValueError("Business missing or has no email")

    channel = registry.get(ChannelAdapter)
    result = await channel.send(
        to=biz.email,
        subject=draft.subject,
        body=draft.body,
        correlation_id=str(draft.id),
    )
    if not result.ok:
        draft.status = DraftStatus.FAILED
        session.add(draft)
        session.flush()
        raise RuntimeError(f"Send failed: {result.error}")

    draft.status = DraftStatus.SENT
    draft.sent_at = datetime.now(UTC)
    session.add(draft)
    session.flush()
    return draft
