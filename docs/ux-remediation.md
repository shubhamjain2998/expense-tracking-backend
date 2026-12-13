# Kosh UX remediation plan

13 December 2026 · [Baseline assessment](ux-assessment.md) · 37 findings

Protect stored history first. A user must be able to undo an action, understand the scope of a change and reconcile every displayed figure with the underlying ledger.

| Priority | Scope and findings | Acceptance gate |
|---|---|---|
| 1 · Recovery | 01–09, 26–29. Separate restoration from merging. Preserve identity, kinds, pending work, rules and related data. Bound destructive operations. | Replaying the same archive does not create extra rows. Repeated purchases survive. Reset scope matches labels. Lost connections do not silently bypass duplicate checks. |
| 2 · Transactions | 11–15, 17–25. Use explicit transaction types, validate splits, preserve edits, distinguish errors and scope batch actions to visible rows. | Gross and personal amounts are searchable, classifications are explicit, partial failures are visible, and corrections persist. |
| 3 · Dashboard | 10–12, 30–32, 37. Put decisions first. Use consistent period boundaries and distinguish unavailable, stale and empty data. | The first view surfaces drivers and review actions. The ledger and summary agree for credits, transfers and outside-plan spending. |
| 4 · Mobile and access | 05, 23, 28, 31, 35–36. Expose recovery, selection and row actions on cards, keep drafts safe, make actions accessible and provide account recovery. | Keyboard and touch users can finish the same core tasks. A user without a password can use a verified recovery route. |
| 5 · Budget and Insights | 10, 16, 32–34, 37. Reconcile year-end advice, allow flexible allocation, distinguish recorded from expected income and make outstanding balances actionable. | One forecast and data cutoff, explicit allocation scope, no invented debt values, dated analysis clearly separated from live figures. |

## Delivery and verification

- Work on local branches from frontend 0c43629 and backend 6f9514f. No push, deployment or production writes. Keep the downloaded archive outside source control.
- Run concurrent implementation tracks for archive and resets, ledger API, ledger UI, imports and settings, dashboard and budget, and mobile/Insights. Coordinate shared contracts before integration.
- Use disposable local databases, synthetic accounts and the existing backup for a restore rehearsal. Run the backend suite, frontend typecheck, build and component suite. Validate migrations locally where available. Keep production credentials and personal records out of fixtures and logs.
- Keep older payloads readable. Flag data missing from older archives instead of guessing account preferences or claiming perfect recovery. Ship migrations with explicit rollback and deployment notes.
- Record verification, residual constraints and remaining work in the delivery notes. Commit independently in each repository for review.
