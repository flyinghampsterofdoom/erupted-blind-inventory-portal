# Emergency Stock operational coverage — owner direction, December 8, 2026

This Emergency Stock calculation supersedes V1's negative-QOH hard stop and
confirmed in-stock-history prerequisite. It does not change the global V4
purchasing estimator or approved 126-day profile.

At each confirmed carrying store, effective stock is max(recorded QOH, 0).
Recorded stock remains visible and unchanged, with a negative-stock warning.
Missing physical stock remains unknown and requires a count or verification.

Demand uses known, completed calendar-day sales over the configured lookback,
clipped to a known listing date. Divide recorded units by known sales days,
excluding missing days and future observations. Availability reconstruction is
not required. A short or incomplete sample is explicitly limited evidence.
Recorded zero sales remain zero.

Only when own-store sales are entirely unavailable, use an existing positive
manual PAR divided by the approved reorder horizon in days, then positive LEVEL
divided by the target horizon. Otherwise use the median positive directly observed
rate of the same variation at confirmed carrying peer stores. Mark both methods
as estimates, name peer stores, and never recursively infer from estimates.
No usable rate yields an explicit PAR/LEVEL demand-baseline review. Effective
zero stock is actionable as out of stock even without a demand rate.

Company coverage uses stores with both known effective stock and usable rates.
Partial coverage names its covered/required count and calculation inputs.
Unknown carrying status requires confirmation and does not create an automatic
store emergency. Non-carrying stores remain excluded. Supplier and PO cost
warnings do not invalidate inventory math. Pending POs remain informational.
Thresholds remain strictly less than 7 days and less than 3 days critical.

New results are versioned emergency-operational-2. Previous saved calculations
are stale until the owner runs a new manual check; deployment never evaluates
or publishes automatically. Ignore and No Longer Ordered behavior is unchanged.

Read-only production shadow on December 8: 1,322 products; numeric coverage
increased from 56 to 776, potential emergencies from 144 to 408, and 350 products
required carrying-store confirmation. All 3,189 confirmed carrying-store rates
used recorded sales, without fallback estimates. Saved evaluation and profile
were unchanged. These are shadow results, not published production results.

No schema migration, purchasing setting change, source inventory write, CRON
activation, or production deployment is part of this development change.
