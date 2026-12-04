# Juice Head snapshot activation and recovery

No steps in this guide were performed against production. Deployment and activation require separate owner approval.

## Before deployment

Review the simplified implementation and qualification.json. Compare the patch base with the then-current production source and schema. Use the established release process and required checks. Migration 20261204_0059 installs key-specific financial protection in the existing table. Candidate code accepts 0058 during rollout, but snapshot preparation and acceptance require the new guard. The old cron does not accept 0059: deploy a qualified compatible cron artifact under the existing schedule before migration. After approved snapshot state exists, guard removal and downgrade are blocked; recover with a compatible protected candidate.

Keep the current Square catalog write policy intact. Supplier and price edits in Square are performed externally; Erupted verifies supplier identity and maintains its own approved accounting and purchasing costs.

## Owner activation sequence

1. Reconcile and accept the last pre-switch Monday week using existing funding and payment history. Record actual payments accurately, including zero where nothing was paid; acceptance must not manufacture a completed payment.
2. Review outstanding Big-funded Juice Head orders, including historical Streamline-labelled POs financially assigned to Big. Close or resolve incoming Big supply before the boundary. Never add unreceived orders to the opening quantity.
3. Capture company-wide inventory in a quiet, controlled count window. Verify every eligible liquid variation, store coverage, opening quantity and agreed Big COGS. Flex Freeze is excluded. Unknown counts must be resolved.
4. Approve the snapshot in the owner setup page. The approved Big quantity and original cost are immutable.
5. Change the supplier and relevant pricing in Square externally. Complete and approve Streamline V4 purchasing offers. Enter approved Streamline accounting costs and choose the card for new affected POs.
6. Use Verify switch and activate. Erupted checks Square's supplier identity, sets the local Streamline defaults and V4 assignments, and preserves historical Big data.
7. Synchronize Square sales through the intended cutoff. Open Monday payments and inspect the snapshot preview, Big and card quantities, saved Big costs, overflow accounting costs and proposed balances.
8. Accept allocation. Confirm the accepted cutoff and funding-report links. This posts an unpaid Big obligation and a combined card-pool COGS record without recording payment.
9. Record only actual payments using the existing Monday workflow or funding-account workflow. Continue at any interval.
10. At completion, confirm all remaining quantities are zero. Keep settling unpaid accepted reports. Completion does not mark them paid.

## Ordinary exceptions

Returns, source edits, late transactions before an accepted cutoff and discrepancies require manual review. Do not rewrite accepted runs, regenerate their obligations, or assume a credit restores consumed units.

An explicit owner-approved Big COGS correction uses the cost-adjustment action, retaining original cost and accepted-run history. Other financial corrections use existing audited adjustment and payment workflows.

Future Streamline purchasing prices use the normal approved offers. Accounting cost changes must use the existing effective-dated accounting cost authority so each sale uses its applicable cost; neither action changes saved Big COGS.

Submit affected Juice Head card purchases separately from unrelated Streamline products because each PO has one financial treatment. Historical Big-funded receiving discovered after the snapshot is blocked from creating new offsets and requires review.

## Recovery

Before approval, a pending snapshot can be recaptured with the current version. After approval, do not replace its original quantities or cost through catalog edits.

If activation fails, the transaction rolls back local supplier and accounting changes. Correct missing offers, supplier evidence or card configuration and retry the reviewed activation. External Square changes remain external and need their own owner review.

If allocation acceptance loses its acknowledgement, retry the same request identity and preview. The accepted cutoff and existing reports prove whether it committed. A stale or changed preview requires fresh review.

After activation, pause new acceptance if there is a source or accounting discrepancy. Do not deploy the old classifier or delete snapshot configuration as a rollback: those actions could classify affected sales as Streamline consignment or revalue historical Big sales.

After any accepted run, retain its reports, links, snapshot and audits. Correct an actual payment using the existing payment correction workflow; accepted quantities must stay unchanged.
