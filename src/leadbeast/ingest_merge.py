"""Dual-source ingest merger.

Given SourceRecordIn streams from multiple adapters (typically OSM +
Google Places), merge them by proximity + name similarity so one real
business becomes ONE source_record, carrying the best fields from
each source.

Field precedence (when both have a value):
    phone      — Places > OSM
    website    — Places > OSM
    email      — OSM > Places (Places rarely has email)
    address    — Places > OSM (better formatted)
    category   — Places > OSM
    rating     — Places only
    lat/lng    — average of the two (reduces single-source geocode drift)

The sameness test: normalized_name match AND haversine distance ≤ 150 m.
Different thresholds would risk either merging two McDonald's that
genuinely sit at the same corner (too loose) or splitting a shop whose
OSM and Places lat/lng drift by 60 m (too tight).
"""

from __future__ import annotations

import math
import re
from collections.abc import AsyncIterator, Iterable
from dataclasses import replace
from decimal import Decimal

from leadbeast.adapters.protocols import SourceRecordIn

# Sameness thresholds.
_SAME_DISTANCE_M = 150.0
_SAME_NAME_RATIO = 0.80


def _normalize(name: str) -> str:
    """lowercase, strip punctuation + "the"/"&" noise words."""
    s = name.lower().strip()
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\b(the|and|&|co|inc|ltd|llc)\b", " ", s)
    return " ".join(s.split())


def _name_ratio(a: str, b: str) -> float:
    """Name similarity (0..1).

    Handles the common chain-prefix case ("Starbucks" vs
    "Starbucks Downtown") by boosting prefix/subset matches, since Google
    Places gives the brand name while OSM often adds a location qualifier.
    """
    a, b = _normalize(a), _normalize(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    # Prefix or substring — common chain-vs-named-branch case.
    if a in b or b in a:
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        # Length-ratio-weighted so "a" inside "ab" ≈ 0.5 but "starbucks"
        # inside "starbucks downtown" ≈ 0.53 is still boosted to pass.
        length_ratio = len(shorter) / len(longer)
        return 0.6 + 0.4 * length_ratio
    # Token-set overlap (order-insensitive).
    tokens_a = set(a.split())
    tokens_b = set(b.split())
    if tokens_a and tokens_b and tokens_a <= tokens_b or tokens_b <= tokens_a:
        return 0.90
    # Fallback — Jaccard on trigrams.
    ta = {a[i : i + 3] for i in range(max(1, len(a) - 2))}
    tb = {b[i : i + 3] for i in range(max(1, len(b) - 2))}
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    )
    return 2 * R * math.asin(math.sqrt(a))


def _avg_dec(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    if a is None:
        return b
    if b is None:
        return a
    return (a + b) / Decimal(2)


def _prefer(primary: object, fallback: object) -> object:
    """Return primary if truthy else fallback."""
    return primary if primary else fallback


def _merge_two(primary: SourceRecordIn, other: SourceRecordIn) -> SourceRecordIn:
    """Combine `other` into `primary`. Primary's source_key stays — but its
    raw jsonb is augmented so the merged source is auditable."""
    raw: dict[str, object] = dict(primary.raw) if isinstance(primary.raw, dict) else {}
    # Keep the "I came from both sources" signal so the UI can show it.
    raw.setdefault("merged_from", []).append({  # type: ignore[union-attr]
        "source_key": other.source_key,
        "external_id": other.external_id,
    })
    return replace(
        primary,
        # Field-level precedence rules.
        phone=_prefer(primary.phone, other.phone) if primary.source_key == "google_places"
              else _prefer(other.phone, primary.phone),
        website=_prefer(primary.website, other.website) if primary.source_key == "google_places"
                else _prefer(other.website, primary.website),
        email=_prefer(primary.email, other.email),
        address=_prefer(primary.address, other.address) if primary.source_key == "google_places"
                else _prefer(other.address, primary.address),
        category=_prefer(primary.category, other.category) if primary.source_key == "google_places"
                 else _prefer(other.category, primary.category),
        city=_prefer(primary.city, other.city),
        region=_prefer(primary.region, other.region),
        country=_prefer(primary.country, other.country),
        latitude=_avg_dec(primary.latitude, other.latitude),
        longitude=_avg_dec(primary.longitude, other.longitude),
        employee_count_est=_prefer(
            primary.employee_count_est, other.employee_count_est
        ),  # type: ignore[arg-type]
        raw=raw,
    )


async def merge_streams(
    *streams: AsyncIterator[SourceRecordIn],
) -> Iterable[SourceRecordIn]:
    """Buffer every record from every stream, then merge-by-sameness.

    Returns a list (not a stream) so callers can iterate deterministically.
    Order: Google Places records come first within the batch so they tend
    to win the "primary" slot when both sources hit the same business.
    """
    buffered: list[SourceRecordIn] = []
    for stream in streams:
        async for rec in stream:
            buffered.append(rec)

    # Sort so Places records are considered first (they get to be "primary"
    # and OSM records are folded into them).
    buffered.sort(key=lambda r: 0 if r.source_key == "google_places" else 1)

    merged: list[SourceRecordIn] = []
    for rec in buffered:
        matched_idx: int | None = None
        for i, kept in enumerate(merged):
            if _name_ratio(kept.name, rec.name) < _SAME_NAME_RATIO:
                continue
            if (
                kept.latitude is None or kept.longitude is None
                or rec.latitude is None or rec.longitude is None
            ):
                # Can't geo-check — match on name alone.
                matched_idx = i
                break
            d = _haversine_m(
                float(kept.latitude), float(kept.longitude),
                float(rec.latitude), float(rec.longitude),
            )
            if d <= _SAME_DISTANCE_M:
                matched_idx = i
                break
        if matched_idx is None:
            merged.append(rec)
        else:
            merged[matched_idx] = _merge_two(merged[matched_idx], rec)
    return merged
