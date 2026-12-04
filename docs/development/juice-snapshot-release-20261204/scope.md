# Juice Head snapshot release qualification

Production web was observed read-only at 7ef0c8cd0fa17094194b22110596a4da2fb61a95 on December 4 2026, with source digest 31642fea24f40208e70bcbf56d3af20b47ce5d36effefe97ae86a2e3c3812a8d and schema 20261120_0058. It matches this candidate's parent. No intervening web changes require integration.

Cron separately serves f929c22d6ac5d56a33523dbf565cc84c0695f1c7 under its existing Sunday schedule. Its unique commit accepts Explorer0058 on the earlier scheduling lineage. The candidate preserves actual 0058 compatibility and additionally accepts the new protection schema. No production service, environment, schedule, inventory, catalog or financial state was changed.

The only focused release correction adds INSERT UPDATE DELETE and TRUNCATE guards for COST JUICE_HEAD_SNAPSHOT:V2 in the existing PurchasingOwnerDecision table. Only the scoped accounting writer may update it. Approved opening identity, original Big COGS and quantities cannot change, remaining quantity cannot grow or become negative, and removing protection is refused once approval exists. No new table, allocation engine or historical reconciliation workflow was added.

The release artifact requires migration 20261204_0059 and a compatible cron rollout before migration. Candidate web and cron code can start on 0058; snapshot writes remain blocked until protection is installed. Preserve service commands, environment references and the observed schedule. Owner deployment and activation approval, expanded exact-commit CI, release build, recovery evidence and owner-verified production data remain release gates. Current evidence is retained outside the source commit to keep candidate identity immutable.
