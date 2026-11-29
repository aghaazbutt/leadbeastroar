"""Offer presets + payback math (Product Rules #1 and #9).

Three preset offers ship by default. The operator can also enter a custom one
in Campaign Studio. Payback range comes from offer.customer_value / offer.fee
and is enforced ≥ 2.0× at the low end before a campaign can go live.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from leadbeast.db.models import Offer


@dataclass(frozen=True)
class PresetOffer:
    key: str
    name: str
    description: str
    monthly_fee_cents: int
    customer_value_low_cents: int
    customer_value_high_cents: int
    trade: str


PRESETS: tuple[PresetOffer, ...] = (
    PresetOffer(
        key="visibility_audit_and_fix",
        name="Visibility audit and fix",
        description="Listing, website and local ranking. Best for busy but invisible businesses.",
        monthly_fee_cents=4900,
        customer_value_low_cents=40000,
        customer_value_high_cents=120000,
        trade="home_services",
    ),
    PresetOffer(
        key="website_rebuild",
        name="Website rebuild",
        description="For businesses with a weak or old site.",
        monthly_fee_cents=29900,
        customer_value_low_cents=80000,
        customer_value_high_cents=250000,
        trade="home_services",
    ),
)


TRADES: tuple[tuple[str, str], ...] = (
    ("home_services", "Home services (starter pack)"),
    ("dental_clinics", "Dental and clinics"),
    ("restaurants_cafes", "Restaurants and cafes"),
    ("custom", "Custom"),
)


def seed_preset_offers(session: Session) -> int:
    """Insert any missing preset offers. Returns count inserted."""
    inserted = 0
    for p in PRESETS:
        exists = session.query(Offer).filter(Offer.preset_key == p.key).first()
        if exists is not None:
            continue
        session.add(
            Offer(
                name=p.name,
                description=p.description,
                monthly_fee_cents=p.monthly_fee_cents,
                customer_value_low_cents=p.customer_value_low_cents,
                customer_value_high_cents=p.customer_value_high_cents,
                trade=p.trade,
                preset_key=p.key,
                service_fit_profile={},
            )
        )
        inserted += 1
    if inserted:
        session.commit()
    return inserted


def payback_range(offer: Offer) -> tuple[float, float]:
    """Return (low_multiple, high_multiple) of monthly_fee covered per new customer."""
    if offer.monthly_fee_cents <= 0:
        return (0.0, 0.0)
    return (
        offer.customer_value_low_cents / offer.monthly_fee_cents,
        offer.customer_value_high_cents / offer.monthly_fee_cents,
    )


def meets_payback_rule(offer: Offer, min_low_multiple: float = 2.0) -> bool:
    """Product Rule #9: one extra customer/month must be worth ≥ 2× the monthly fee."""
    low, _ = payback_range(offer)
    return low >= min_low_multiple
