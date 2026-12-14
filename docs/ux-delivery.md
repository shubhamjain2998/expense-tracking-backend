# Kosh UX changes and local review

14 December 2026 · [Assessment](ux-assessment.md) · [Remediation plan](ux-remediation.md)

Both repositories use the local branch `ux/recovery-and-workflows`. Review the frontend from `0c43629` and the backend from `6f9514f`. The branches live in local clones. The original working trees and the downloaded backup were left untouched. No deployment, remote push or production change was made.

| Repository | Assessment and plan | Account recovery | Workflow changes |
|---|---|---|---|
| Frontend | 50b9126 | 0d8b9f1 | 2579b8a |
| Backend | 18363db | 83cb7be | a53ae38 |

## What to review

Use a disposable local account and database. The numbers refer to the original assessment. Keep a copy of any legacy archive, since older exports omit some information.

| Area | Changes | Try locally |
|---|---|---|
| Recovery and imports · 01–09, 26–29 | Recovery and spreadsheet merge have separate previews. Archives preserve repeated purchases, typed categories, year preference, pending and deleted rows, rules, plans, upload metadata, supported saved analysis and recoverable edits. Reset actions count their scope and block unsafe linked changes. Statement imports recheck duplicates. CSV exports include split detail. | Preview a restore on a fresh account, review the category kinds and year, apply once and preview again. Check zero new transactions. Create one pending and one reviewed row, then clear reviewed history and check that the pending row remains. |
| Transactions · 11–15, 17–25 | Separate income, transfers, refunds and unreviewed entries. Search gross or personal amounts. Preserve corrections and unchanged settlements. Write a new reviewed entry atomically. Updating a rule is explicit. Batch actions report what succeeded. | Split a 100 bill by 40. Find the row by both 100 and 60. Try a split larger than the bill, clear notes, move the bill to review and recover the edits. Filter a multi-selection before deleting. Undo a merge and compare the combined amount. |
| Home · 10–12, 30–32, 37 | Home and Budget use the same annual calculation with planned and unplanned spending. The selected period, last transaction and forecast date are distinct. A category fetches 15 monthly totals and only its selected month of detail. | Record a 100 purchase and a 120 refund in the same category. Check a net credit of 20 on the ledger, Home and category view. Add a transfer. Net spending should stay unchanged. Compare the Home and Budget projections. |
| Mobile and access · 05, 23, 28, 31, 35–36 | Mobile cards offer selection, row actions and restore. Search is above the chart. Dirty forms prompt before dismissal. Keyboard users can choose a category and create entries. Password users can request an emailed link. | At a narrow width, delete the last visible row and reopen Recently deleted. Restore the row. Check Escape inside a category picker, then again in a dirty form. Test one-time recovery with a local mail relay. |
| Budget and Insights · 10, 16, 32–34, 37 | Budget changes can cover one month, the remaining year or every month. Recorded and expected income are separate. Live trends are local. Saved reports show coverage. People lists outstanding and settled shares separately. | Change one month and check the adjacent month stays unchanged. Settle and reopen one share. Compare the signed share and bill date with the ledger, then compare the saved report range with newer activity. |

## Interpretation and limits

- **Restore** rejects conflicting account history. Use a fresh account for recovery. Explicit restore of an older archive requires confirmation of missing category kinds. A transaction marked income does not prove its category is an income category. A missing year preference can be supplied during review. An unqualified API import defaults to merge for older clients.
- **Historical gaps** cannot be reconstructed from an old archive. Original file contents, credentials, device settings and browser-only ignore rules are excluded. Ignore rules now belong to one account on that browser. Previous unscoped rules are ignored. New snapshots support recovery of edits and grouped merge undo until the underlying deleted records expire. Conflicting changes can block undo.
- **Money** uses the personal share for spending and income. Transfers are separate. The forecast averages closed months with entries and tops up an incomplete month to at least that pace. Without a closed month it extrapolates the current month. Plans use period order, starting in April for a financial year. Investment reporting recognizes the category names Investment and Investments, ignoring case.
- **People** shows recorded shares without inferring reciprocal debt. Editing a paid share requires confirmation to reopen the full changed amount. The date displayed belongs to the bill. There is no separate settlement timestamp.
- **Freshness** is based on transaction dates. Backdated or same-day changes can escape the report freshness check. All-dates search fetches the full ledger on demand and initially renders 100 rows. Drafting an external report or explicitly checking coverage can also fetch history.

## Verification completed

| Check | Outcome |
|---|---|
| Frontend | 604 tests across 75 files passed. TypeScript and the Vite production build passed. ESLint reported zero errors and three warnings for the tooltip wrapper and two drag surfaces. Vite reported large chunks and a Tailwind source-map warning. |
| Backend | 221 tests passed. The local Python environment emitted an urllib3 warning about LibreSSL. Password delivery used a simulated SMTP relay. |
| Existing archive | Verified the original file fingerprint. In disposable SQLite accounts with foreign keys enabled, restored 2,078 of 2,078 entries after confirming five income and 18 spending categories and the financial year. Compared occurrences, amounts, dates, descriptions, tags, notes, category, type and share details. No differences. A repeated restore added zero rows. Repeated the check with a version 2 export. |
| Reconciliation | For both restores, fiscal-year personal amounts, signed spending and income agreed across the ledger, monthly trend and year-to-date data. Monthly spend matched summary totals. Each October category detail matched its ledger entries. |
| Migration | Upgraded a local SQLite copy of the prior schema, downgraded and upgraded again. Generated PostgreSQL SQL offline. |

The environment denied binding a loopback port. API checks used FastAPI TestClient and the UI used React Testing Library, jsdom and mocked localhost responses. A live browser-to-API run, physical touch and WebGL, PostgreSQL locking, live email, OAuth and bank-specific PDF samples remain unverified.

## Before deployment

1. Take a database snapshot and retain a separate archive. Test the upgrade on a disposable PostgreSQL copy. From the backend, run `python -m alembic upgrade head`. The new revision is `d4612ab093e7`, following `a1c2e3f4b5d6`. Deploy the matching API before the UI.
2. Set `FRONTEND_ORIGIN` to the frontend origin, serve `/recover` through the SPA and configure `SMTP_HOST`, `SMTP_FROM` and `SMTP_PORT` (implicit TLS, default 465). Set `SMTP_USER` and `SMTP_PASSWORD` if the relay requires login. Without a host or sender, recovery requests return 503. Verify delivery using a test mailbox. The link expires after 15 minutes, works once and revokes prior sessions after reset.
3. For rollback, retain the pre-upgrade snapshot. Reverting the migration drops the new columns and erases schedules, recovery state, rule types and session revocation state. Stop writes and coordinate application, database and session rollback. Never run the downgrade as a trial on a live ledger.

For repeatable local checks, use the repositories’ development instructions with isolated configuration. Run `python -m pytest -q` in the backend, then `npm run typecheck`, `npm test -- --maxWorkers=3`, `npm run lint` and `npm run build` in the frontend.

## Official references

[W3C keyboard interaction for comboboxes](https://www.w3.org/WAI/ARIA/apg/patterns/combobox/) · [W3C target sizing](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html) · [Alembic migration tutorial](https://alembic.sqlalchemy.org/en/latest/tutorial.html) · [Python SMTP client](https://docs.python.org/3/library/smtplib.html) · [OWASP password recovery guidance](https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html)
