"""Shared helper: queue detect → score → draft for a batch of businesses.

Called from every ingest path (map ingest, CSV, OSM CLI, Places CLI,
future /v1/businesses POST) so new businesses always get auto-scored
without the operator having to remember to click "Run pipeline". The
helper opens its own Procrastinate connection so callers don't need
an active one.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable


async def enqueue_pipeline_for(
    business_ids: Iterable[uuid.UUID | str],
    campaign_id: uuid.UUID | str,
) -> int:
    """Defer detect, score, draft jobs for each business_id. Returns
    the number of businesses queued.

    Safe to call outside an open Procrastinate context — we open one.
    Never raises; failures are logged and the caller gets the success
    count up to the failure point.
    """
    from leadbeast.pipeline.app import app as procrastinate_app
    from leadbeast.pipeline.jobs import job_detect, job_draft, job_score

    cid = str(campaign_id)
    queued = 0
    try:
        async with procrastinate_app.open_async():
            for bid in business_ids:
                run_id = str(uuid.uuid4())
                await job_detect.defer_async(
                    business_id=str(bid), campaign_id=cid, run_id=run_id
                )
                await job_score.defer_async(
                    business_id=str(bid), campaign_id=cid, run_id=run_id
                )
                await job_draft.defer_async(
                    business_id=str(bid), campaign_id=cid, run_id=run_id
                )
                queued += 1
    except Exception:  # noqa: BLE001
        import structlog

        structlog.get_logger("pipeline.enqueue").warning(
            "defer_failed", campaign_id=cid, queued=queued
        )
    return queued
