# Juice Head snapshot implementation review

The revised candidate implements a fixed company-wide Big Wholesale inventory and COGS snapshot inside the existing Monday payment and funding-report workflows. It replaces the earlier dual-vendor runout candidate. Implementation and validation are local; no deployment, activation, Square mutation, purchasing change, or payment change was performed in production.

## Resulting workflow

1. Accept the last pre-switch Monday week using the existing workflow. Snapshot preparation requires that latest accepted batch.
2. Capture each eligible variation's Square ID, SKU, name, company-wide quantity, timestamp, and an independent decimal copy of Big's existing locally maintained COGS. Missing or negative quantities and missing or ambiguous costs block capture. Flex Freeze is excluded. Outstanding orders are never added to the snapshot.
3. The owner verifies the quantities and costs and approves the immutable snapshot.
4. Change the supplier and desired catalog pricing in Square externally. Erupted retains its existing Square catalog write boundary and verifies the resulting Streamline supplier assignment using the read gateway.
5. Activate the approved local supplier switch: current approved Streamline V4 offers, Streamline default mappings and accounting costs, and a selected active credit card for new affected orders. Historical purchase orders and their financial assignments remain unchanged.
6. In Monday payments, preview gross eligible sales from the last accepted UTC cutoff through the selected exclusive cutoff. Any interval is allowed. Preview does not consume quantity or post an obligation.
7. Accept the allocation separately from recording payment. One transaction saves source allocations in existing funding reports and fact links, subtracts Big quantities, and advances the cutoff. The Big report is an unpaid obligation; the combined card report is informational COGS and creates no issuer debt or payment.
8. Record actual payments through the existing payment writer. Big payments can allocate to the accepted snapshot obligations. Corrections reverse and replace actual payment records without repeating quantity consumption.
9. A variation stops allocating to Big at zero. When all quantities reach zero, completion is automatic. Subsequent sales use the ordinary card-pool workflow without further runout acceptance. Unpaid Big obligations remain payable.

## Allocation and cost authority

For every source sale, Big quantity plus card-pool quantity equals the eligible quantity. No affected quantity is allocated to Streamline consignment. Big quantity is capped by the saved remaining balance; receiving, transfers, purchasing and catalog synchronization cannot grow it.

Big COGS is a stored value, not a reference to Square, an offer, or VendorSkuConfig. An explicit owner cost-adjustment action records a reason and approver, retains the original cost, and applies only to future allocations. Accepted report quantities and costs remain unchanged. Cumulative cent allocation preserves quantity times saved cost across multiple source lines.

Card-pool COGS uses Streamline's applicable effective-dated accounting cost. Activation establishes that initial accounting cost independently of purchasing offers. Subsequent accounting-cost periods use the existing effective-dated cost authority; changing an offer alone does not rewrite accounting history.

Existing affected pre-snapshot sales and returns retain their shared accounting projection captured before the supplier change. Finalized reports and payments are never rewritten. Tests verify that an unfinalized historical report preview retains its token after the vendor and local costs change.

## Persistence and code paths

No database table was added. Release qualification adds migration 20261204_0059 solely to protect the reserved existing row against generic updates, deletion and truncation. The prior 161-check record is historical; current release qualification is separate.

| Existing authority | Use |
| --- | --- |
| PurchasingOwnerDecision, reserved COST key JUICE_HEAD_SNAPSHOT:V2 | Versioned snapshot, independent Big cost copies, remaining quantities, last accepted cutoff, accepted run references and explicit cost adjustments |
| AuditLog | Owner approvals, activation, accepted runs and cost corrections |
| FundingReport and FundingReportLine | Accepted Big obligations and combined card-pool COGS, including independent saved costs |
| FundingReportFactLink.allocated_quantity | Source-sale quantity evidence for each accepted allocation |
| FundingPayment and existing allocations | Actual payments and corrections, kept separate from allocation acceptance |
| V4 controls and VendorSkuConfig | Normal supplier assignment and approved purchasing prices |
| VendorVariationCost | Effective-dated Streamline accounting costs |

The implementation is in app/services/juice_head_runout_service.py. prepare, approve and activate handle owner setup; preview and accept handle the contiguous interval; overlay supplies the shared reporting projection. The existing purchasing_payments_service integrates the snapshot with Monday recommendations and actual payment allocations. The existing purchasing_sales_reports_service and historical statement writer prevent a second report from claiming snapshot quantities.

The owner setup page is /management/purchasing/juice-head-transition. The preview, explicit acceptance button and accepted-report links are embedded in /management/purchasing/payments. Existing owner authorization, CSRF checks and runtime configuration capabilities are retained.

## Narrow safeguards

- A shared transaction lock, source row locks, version and preview tokens, request identities and existing Square source identities prevent concurrent or duplicate acceptance.
- Half-open intervals always begin at the last accepted cutoff; later runs cannot overlap or skip a date interval. Durable completed Square synchronization must cover the interval and company locations.
- Late facts before an accepted cutoff and corrections to historical source transactions are flagged for manual review. No historical sales reallocation or automatic reconciliation system was built.
- Returns are disclosed for manual review and do not automatically restore a Big balance or reduce the gross runout basis. Transfers and inventory discrepancies do not change the fixed company-wide snapshot.
- Accepted reports cannot be voided or deleted through generic report actions. Existing audited financial adjustments remain available for manual exceptions.
- New affected purchase orders use Streamline credit-card financing, never Big replenishment offsets. Historical PO financing remains historical. Newly received Big-funded Juice Head units after the snapshot require manual review rather than silently offsetting Big liabilities.
- The existing PO model has one financial treatment. Affected card purchases must be submitted separately from other Streamline products so their existing financing is preserved.
- V4 uses its approved offers normally. Legacy submission also checks the Streamline supplier and approved purchasing price. These checks depend on the permanent supplier switch, never on the remaining snapshot quantity.

## Required acceptance example

Synthetic validation uses opening X 25 at $5, Y 13 at $6, and Z 3 at $4, with sales X 10, Y 5, and Z 4.

| Variation | Sold | Big units | Card units | Big remaining | Big obligation |
| --- | ---: | ---: | ---: | ---: | ---: |
| X | 10 | 10 | 0 | 15 | $50 |
| Y | 5 | 5 | 0 | 8 | $30 |
| Z | 4 | 3 | 1 | 0 | $12 |
| Total | 19 | 18 | 1 | 23 | $92 |

Tests verify no payment is created on acceptance, retries create no second obligation, a second calculation without new sales has zero new units, later sales begin at the previous cutoff, non-weekly intervals work, and completion leaves unpaid obligations open. A separate cost test verifies 10 X at saved Big COGS $5.25 creates $52.50 and leaves 15 X valued at $78.75, independently of mutable Streamline pricing.

## Validation and release review

All 161 selected local checks passed: 31 snapshot and baseline checks, 71 existing Monday and classification checks, 41 existing owner-payment and historical accounting checks, 15 V4 authorization and receiving checks, and 3 DOM checks. See qualification.json for the exact test groups, supervision results and source hashes. The code baseline is 7ef0c8cd0fa17094194b22110596a4da2fb61a95. This is local synthetic qualification, not hosted release qualification or a claim that production still has that revision.

Owner approval of deployment and activation is still required. Production quantities, Streamline offers and accounting costs were not invented or activated. Before release, compare the candidate with the then-current production revision and run the established release checks.
