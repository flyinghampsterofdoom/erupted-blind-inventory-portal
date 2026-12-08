
"""Emergency Stock operational coverage: observed sales, explicit estimates and stock triage."""
from datetime import timedelta
from fractions import Fraction
from .contracts import EvidenceState
from .evidence_rules import BUSINESS_ZONE

WINDOWS = (14, 28, 42, 56)
ALGORITHM_VERSION = 'emergency-operational-2'


def number(value):
    return float(value) if value is not None else None


def carrying_scope(attributes, location, observation, listing, *, as_of, max_age, history=(), attributes_verified_at=None):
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


def sales_rate(row, configuration, *, as_of):
    """Average known completed calendar-day sales; inventory reconstruction is not a prerequisite."""
    cutoff = as_of.astimezone(BUSINESS_ZONE).date()
    parameters, _, _, _ = configuration.resolve(row.category_id)
    lookback = parameters.model.windows.lookback_days
    start = cutoff - timedelta(days=lookback)
    if row.eligible_from is not None:
        start = max(start, row.eligible_from)
    expected = max(0, (cutoff-start).days)
    observed = [d for d in row.history if start <= d.day < cutoff
                and d.sales.state == EvidenceState.KNOWN and d.sales.value >= 0
                and (d.sales.observed_at is None or d.sales.observed_at <= as_of)]
    units = sum((Fraction(d.sales.value) for d in observed), Fraction())
    count = len(observed)
    full = count == expected and count == lookback and expected > 0
    basis = dict(method='calendar_sales' if full else 'limited_sales' if count else 'stock_only',
                 label=str(count)+'-day sales' if count else 'Stock only',
                 confidence='observed' if full else 'limited' if count else 'unavailable',
                 sample_days=count, window_days=lookback, expected_days=expected,
                 observed_units=number(units), missing_days=expected-count, peer_store_ids=[])
    return (units/count if count else None), basis


def operational_rate(row, configuration, *, as_of, observed=None, peers=()):
    rate, basis = observed if observed is not None else sales_rate(row, configuration, as_of=as_of)
    if rate is not None:  # Recorded zero sales remain zero; unknown days never become zeros.
        return rate, basis
    _, coverage, _, _ = configuration.resolve(row.category_id)
    coverage = row.product_coverage.coverage if row.product_coverage else coverage
    if row.manual is not None:
        if row.manual.par_units > 0:
            return Fraction(row.manual.par_units)/(coverage.reorder_weeks*7), dict(basis,
                method='manual_par', label='PAR-based estimate', confidence='estimated',
                policy_units=row.manual.par_units, policy_days=number(coverage.reorder_weeks*7))
        if row.manual.level_units > 0:
            return Fraction(row.manual.level_units)/(coverage.target_weeks*7), dict(basis,
                method='manual_level', label='LEVEL-based estimate', confidence='estimated',
                policy_units=row.manual.level_units, policy_days=number(coverage.target_weeks*7))
    # Same variation, confirmed carrying stores, observed positive rates only.
    # Estimates are never recursively used as the basis for another estimate.
    eligible = sorted(((rate, sid) for sid, rate in peers if rate is not None and rate > 0), key=lambda p:(p[0],p[1]))
    if eligible:
        rates = [r for r, _ in eligible]
        mid = len(rates)//2
        median = rates[mid] if len(rates)%2 else (rates[mid-1]+rates[mid])/2
        return median, dict(basis, method='peer_stores', label='Other-store estimate',
                            confidence='estimated', peer_store_ids=sorted(sid for _,sid in eligible))
    return None, basis


def evaluate_store(row, configuration, *, as_of, required, name, observed=None, peers=()):
    warnings = []
    cutoff = as_of.astimezone(BUSINESS_ZONE).date()
    reported = Fraction(row.on_hand.value) if row.on_hand.state == EvidenceState.KNOWN else None
    effective = max(reported, Fraction()) if reported is not None else None
    windows = {str(n): movement(row.history, cutoff, n) for n in WINDOWS}
    velocity = days = None
    basis = dict(method='not_carried',label='Not carried',confidence='unavailable',sample_days=0,peer_store_ids=[])
    action = 'No monitoring needed'
    if required is not False:
        if required is None:
            warnings.append('STORE_CARRYING_SCOPE_UNKNOWN')
        if reported is None:
            warnings.append(row.on_hand.reason or 'INVENTORY_UNAVAILABLE')
        elif reported < 0:
            warnings.append('NEGATIVE_QOH')
        if 'UNRESOLVED_CATEGORY_OVERRIDE_SCOPE' in row.policy_issues:
            warnings.append('UNRESOLVED_CATEGORY_OVERRIDE_SCOPE')
        if not row.supply.coherent_with_on_hand:
            warnings.extend(row.supply.coherence_reasons or ('UNRECONCILED_INVENTORY',))
        # No cross-store or policy inference for a store not established as carrying.
        if required is True:
            velocity, basis = operational_rate(row,configuration,as_of=as_of,observed=observed,peers=peers)
        else:
            velocity, basis = observed if observed is not None else sales_rate(row,configuration,as_of=as_of)
        if basis['method']=='limited_sales':
            warnings.append('LIMITED_SALES_HISTORY')
        elif basis['method'] in ('manual_par','manual_level'):
            warnings.append('POLICY_BASED_VELOCITY_ESTIMATE')
        elif basis['method']=='peer_stores':
            warnings.append('PEER_STORE_VELOCITY_ESTIMATE')
        if required is True and effective is not None:
            if effective == 0:
                days = Fraction()
            elif velocity is not None and velocity > 0:
                days = effective/velocity
        if required is None:
            action = 'Confirm whether this store carries the product'
        elif effective is None:
            action = 'Count or verify stock at this store'
        elif effective == 0:
            action = 'Review replenishment: out of stock'
        elif days is not None and days < 7:
            action = 'Review replenishment: less than 7 days'
        elif velocity == 0:
            action = 'Review demand: no sales recorded'
        elif velocity is None:
            warnings.append('DEMAND_BASELINE_NEEDED')
            action = 'Review PAR/LEVEL to establish a demand baseline'
        else:
            action = 'Monitor stock'
    emergency = required is True and days is not None and days < 7
    status = ('Not carried' if required is False else 'Confirm carrying status' if required is None
              else 'Verify stock' if effective is None else 'Out of stock' if effective == 0
              else 'Emergency' if emergency else 'No Observed Sales' if velocity == 0
              else 'Set demand baseline' if velocity is None else 'Adequate')
    inbound = row.supply.incoming
    pending = (sum(lot.quantity.value for lot in inbound)
               if all(lot.quantity.state == EvidenceState.KNOWN and not lot.represented_in_on_hand for lot in inbound) else None)
    return dict(store_id=row.store_id,name=name,required=required,qoh=number(reported),
                effective_qoh=number(effective),movement=windows,daily=number(velocity),days=number(days),
                velocity_basis=basis,action=action,emergency=bool(emergency),critical=days is not None and days<3,
                status=status,issues=sorted(set(warnings)),pending_po=number(pending),
                observed_at=row.on_hand.observed_at.isoformat() if row.on_hand.observed_at else None,
                _velocity=velocity,_hand=effective)


def evaluate_product(rows, configuration, *, as_of, metadata, required, store_names):
    if len({r.variation_id for r in rows})>1 or len({r.store_id for r in rows})!=len(rows):
        raise ValueError('One variation and unique stores are required')
    observed = {r.store_id:sales_rate(r,configuration,as_of=as_of) for r in rows}
    stores = []
    for r in rows:
        peers = [(p.store_id,observed[p.store_id][0]) for p in rows
                 if p.store_id!=r.store_id and required.get(p.store_id) is True]
        stores.append(evaluate_store(r,configuration,as_of=as_of,required=required.get(r.store_id),
                      name=store_names.get(r.store_id,r.store_id),observed=observed[r.store_id],peers=peers))
    needed = [s for s in stores if s['required'] is not False]
    confirmed = [s for s in needed if s['required'] is True]
    # Procurement readiness warnings do not invalidate inventory or recorded sales.
    warnings = sorted({i for r in rows for i in r.identity_issues} | {i for s in needed for i in s['issues']})
    usable = [s for s in needed if s['_hand'] is not None and s['_velocity'] is not None]
    quantity_known = [s for s in needed if s['_hand'] is not None]
    rate_stores = [s for s in needed if s['_velocity'] is not None]
    demand = sum((s['_velocity'] for s in rate_stores),Fraction()) if rate_stores else None
    qoh = sum((s['qoh'] for s in quantity_known),0) if quantity_known else None
    effective = sum((s['_hand'] for s in quantity_known),Fraction()) if quantity_known else None
    covered_hand = sum((s['_hand'] for s in usable),Fraction()) if usable else None
    velocity = sum((s['_velocity'] for s in usable),Fraction()) if usable else None
    complete = bool(needed) and len(usable)==len(needed) and all(s['required'] is True for s in needed)
    if not complete and needed:
        warnings.append('PARTIAL_COMPANY_COVERAGE')
    days = covered_hand/velocity if confirmed and velocity is not None and velocity>0 else None
    if confirmed and effective==0 and len(quantity_known)==len(needed):
        days=Fraction();covered_hand=Fraction()
    emergency = any(s['emergency'] for s in confirmed) or days is not None and days<7
    windows = {str(n):sum(s['movement'][str(n)] for s in needed)
               if needed and all(s['required'] is True and s['movement'][str(n)] is not None for s in needed) else None for n in WINDOWS}
    pending = sum(s['pending_po'] for s in stores) if stores and all(s['pending_po'] is not None for s in stores) else None
    status = ('Not carried' if not needed else 'Emergency' if emergency else 'Confirm carrying stores' if not confirmed
              else 'Verify stock' if not quantity_known else 'No Observed Sales' if velocity==0
              else 'Set demand baseline' if velocity is None else 'Estimated coverage' if not complete else 'Adequate')
    action = ('No monitoring needed' if not needed else 'Review replenishment at flagged stores' if emergency else
              'Confirm store listings' if not confirmed else 'Count or verify stock' if not quantity_known else
              'Review PAR/LEVEL to establish demand' if velocity is None else
              'Review demand: no sales recorded' if velocity==0 else 'Monitor stock')
    urgency = min([s['days'] for s in confirmed if s['days'] is not None]+([number(days)] if days is not None else []),default=None)
    methods=sorted({s['velocity_basis']['method'] for s in rate_stores})
    confidence=('estimated' if any(s['velocity_basis']['confidence']=='estimated' for s in rate_stores)
                else 'limited' if len(rate_stores)!=len(needed) or any(s['velocity_basis']['confidence']=='limited' for s in rate_stores) else 'observed')
    for s in stores:
        s.pop('_velocity');s.pop('_hand')
    return dict(metadata,qoh=qoh,effective_qoh=number(effective),qoh_complete=len(quantity_known)==len(needed) and bool(needed),
                coverage_qoh=number(covered_hand),coverage_daily=number(velocity),movement=windows,daily=number(demand),daily_complete=len(rate_stores)==len(needed),days=number(days),
                velocity_basis=dict(methods=methods,confidence=confidence,covered_stores=len(usable),required_stores=len(needed),
                                    scope='complete' if complete else 'partial',confirmed_stores=len(confirmed),rate_stores=len(rate_stores),
                                    label=(next(iter({s['velocity_basis']['label'] for s in rate_stores})) if len({s['velocity_basis']['label'] for s in rate_stores})==1
                                           else 'Estimated demand' if confidence=='estimated' else 'Limited sales history' if confidence=='limited' else 'Calendar sales') if rate_stores else 'Stock only'),
                action=action,pending_po=pending,emergency=bool(emergency),
                critical=any(s['critical'] for s in confirmed) or days is not None and days<3,
                status=status,urgency_days=urgency,issues=sorted(set(warnings)),stores=stores,
                no_reorder=any(r.no_reorder for r in rows),configuration_digest=configuration.content_digest,
                algorithm_version=ALGORITHM_VERSION)
