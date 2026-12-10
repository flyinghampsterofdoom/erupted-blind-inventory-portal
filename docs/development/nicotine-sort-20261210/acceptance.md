# Product and nicotine display ordering

Implemented December 10, 2026 in registered session AVA-ERUPTED-nicotine-sort-20261210.
Feature baseline: b27bfe66ce587a330059da9d0ece7a527f138e2c, read from the current registered vendor-sync source. The installed Erupted launcher initially pins aca373d; this task fast-forwarded its own checkout through the existing local registered source.

Default ordering groups product and flavor, then compares nicotine numerically (0, 3, 6, 12, 25, 35, 50mg, including intermediate decimal strengths). Strengths may appear in the variation or product label. Catalog labels, identity, authorized snapshots and accounting values are unchanged. Labels without an mg strength, including Flex Freeze 50k flavors, stay together under their product and sort by flavor.

Applied to shared product lists, V4 worksheet catalog/default client order, receiving Product sort, management purchasing lists before pagination, draft/issued PO preview/PDF, and newly rendered vendor PDF/XLSX exports. Existing issued original files are not replaced. Explicit worksheet sorting and saved/manual order retain their precedence.

Validation:
- 17 Python tests passed (3 new display/export/SQL tests and 14 worksheet tests).
- After the SQL whitespace adjustment, 10 Python tests passed (the same 3 new tests plus 7 management purchasing controls tests).
- 27 Node client tests passed (2 new ordering tests plus 25 existing model tests), including 10,000 edits, manual order, undo/redo, recovery, costs and quantity behavior.
- Client worksheet and receiving bundles built successfully using installed esbuild. Prior generated bundles were preserved.
- All tests used the installed Erupted test launcher, original shared lock and 1536 MiB aggregate RSS limit; Node retained 512 MiB heap/16 MiB nursery.
- The supplied PO was extracted into a local review input: 126 product lines, 1,085 units. Every line and quantity is retained in the sorted review preview. All eight preview pages were rendered and visually checked.
- Git diff whitespace check passed.

No production deployment or operational data change was performed.
The PDF/JSON/PNG review artifacts beside this note are local evidence, not issued purchasing documents.
