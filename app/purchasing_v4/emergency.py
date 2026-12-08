"""Emergency Stock V1. Coverage only; never purchasing recommendations."""
from datetime import timedelta
from fractions import Fraction
from .calculation import estimate
from .contracts import EvidenceState
from .evidence_rules import BUSINESS_ZONE

WINDOWS = (14, 28, 42, 56)


def number(value):
    return float(value) if value is not None else None


def carrying_scope(attributes, location, observation, listing, *, as_of, max_age, history=(), attributes_verified_at=None):
    """True/False/None: listed or stocked / proved non-carrying / unknown."""
    if observation.state == EvidenceState.KNOWN and observation.value != 0:
        return True
    if listing and listing.get('complete') and listing.get('freshness_at') is not None:
        if timedelta() <= as_of - listing['freshness_at'] <= max_age:
            return bool(listing['is_location_present'])
    if attributes_verified_at is not None and timedelta() <= as_of - attributes_verified_at <= max_age and any(k in attributes for k in ('present_at_all_locations', 'present_at_location_ids', 'absent_at_location_ids')):
        if location in (attributes.get('absent_at_location_ids') or []):
            return False
        if attributes.get('present_at_all_locations') is True:
            return True
        if 'present_at_location_ids' in attributes:
            return location in (attributes.get('present_at_location_ids') or [])
    if any(d.sales.state == EvidenceState.KNOWN and d.sales.value > 0 for d in history):
        return True
    return None


def movement(history, cutoff, days):
    by_day = {d.day: d.sales for d in history}
    values = [by_day.get(cutoff - timedelta(days=i)) for i in range(1, days + 1)]
    if any(v is None or v.state != EvidenceState.KNOWN or v.value < 0 for v in values):
        return None
    return number(sum(v.value for v in values))


def evaluate_store(row, configuration, *, as_of, required, name):
    issues = []
    cutoff = as_of.astimezone(BUSINESS_ZONE).date()
    hand = row.on_hand.value if row.on_hand.state == EvidenceState.KNOWN else None
    windows = {str(n): movement(row.history, cutoff, n) for n in WINDOWS}
    velocity = days = None
    if required is None:
        issues.append('STORE_CARRYING_SCOPE_UNKNOWN')
    if required is not False:
        if hand is None:
            issues.append(row.on_hand.reason or 'INVENTORY_UNAVAILABLE')
        elif hand < 0:
            issues.append('NEGATIVE_QOH')
        if not row.supply.coherent_with_on_hand:
            issues.extend(row.supply.coherence_reasons or ('UNRECONCILED_INVENTORY',))
        # Manual PAR/LEVEL does not determine whether history can be monitored.
        forecast = estimate(row, configuration.resolve(row.category_id)[0], as_of=as_of)
        if forecast.weekly_units is None:
            issues.extend(forecast.reasons or ('INSUFFICIENT_VELOCITY_DATA',))
        else:
            velocity = forecast.weekly_units / 7
        if 'UNRESOLVED_CATEGORY_OVERRIDE_SCOPE' in row.policy_issues:
            issues.append('UNRESOLVED_CATEGORY_OVERRIDE_SCOPE')
        if required is True and not issues and velocity is not None and velocity > 0:
            days = Fraction(hand) / velocity
    emergency = days is not None and days < 7
    status = ('Not carried' if required is False else 'Inventory Data Issue' if 'NEGATIVE_QOH' in issues
              else 'Insufficient Data' if issues else 'No Observed Sales' if velocity == 0
              else 'Emergency' if emergency else 'Adequate')
    inbound = row.supply.incoming
    pending = (sum(lot.quantity.value for lot in inbound)
               if all(lot.quantity.state == EvidenceState.KNOWN and not lot.represented_in_on_hand for lot in inbound)
               else None)
    return dict(store_id=row.store_id, name=name, required=required, qoh=number(hand),
                movement=windows, daily=number(velocity), days=number(days), emergency=emergency,
                critical=days is not None and days < 3, status=status, issues=sorted(set(issues)),
                pending_po=number(pending), observed_at=row.on_hand.observed_at.isoformat() if row.on_hand.observed_at else None,
                _velocity=velocity, _hand=Fraction(hand) if hand is not None else None)


def evaluate_product(rows, configuration, *, as_of, metadata, required, store_names):
    stores = [evaluate_store(r, configuration, as_of=as_of, required=required.get(r.store_id),
                             name=store_names.get(r.store_id, r.store_id)) for r in rows]
    needed = [s for s in stores if s['required'] is not False]
    identity_issues = sorted({i for r in rows for i in r.identity_issues})
    issues = sorted(set(identity_issues + [i for s in needed for i in s['issues']]))
    if not needed:
        issues.append('NO_REQUIRED_STORES')
    qoh = sum(s['qoh'] for s in needed) if needed and all(s['qoh'] is not None for s in needed) else None
    daily = sum(s['daily'] for s in needed) if needed and all(s['required'] is True and s['daily'] is not None for s in needed) else None
    velocity = sum((s['_velocity'] for s in needed), Fraction()) if not issues else None
    hand = sum((s['_hand'] for s in needed), Fraction()) if not issues else None
    days = hand / velocity if velocity is not None and velocity > 0 else None
    emergency = not identity_issues and (any(s['emergency'] for s in needed) or days is not None and days < 7)
    windows = {str(n): sum(s['movement'][str(n)] for s in needed)
               if needed and all(s['required'] is True and s['movement'][str(n)] is not None for s in needed) else None for n in WINDOWS}
    pending = sum(s['pending_po'] for s in stores) if stores and all(s['pending_po'] is not None for s in stores) else None
    status = ('Emergency' if emergency else 'Inventory Data Issue' if 'NEGATIVE_QOH' in issues
              else 'Insufficient Data' if issues else 'No Observed Sales' if daily == 0 else 'Adequate')
    urgency = min([s['days'] for s in needed if s['days'] is not None] + ([number(days)] if days is not None else []), default=None)
    for s in stores:
        s.pop('_velocity'); s.pop('_hand')
    return dict(metadata, qoh=qoh, movement=windows, daily=daily, days=number(days), pending_po=pending,
                emergency=bool(emergency), critical=any(s['critical'] for s in needed) or days is not None and days < 3,
                status=status, urgency_days=urgency, issues=issues, stores=stores, no_reorder=any(r.no_reorder for r in rows),
                configuration_digest=configuration.content_digest)
