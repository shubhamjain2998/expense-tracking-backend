# Kosh · Expense Tracker UX audit

13 December 2026  /  37 findings  /  3 critical · 17 high · 17 medium

**Start with recovery and the numbers.** A user can follow the instructions in Settings and still fail to recover their ledger. A user checking whether to slow spending can get opposing answers across two adjacent pages. Keep the useful parts of the design, especially the plain-language monthly summary, category links and keyboard shortcuts.

## What to change first

1. **Protect the ledger.** Limit the reset actions to their stated scope. Separate exact recovery from bulk import. Require a local restore to match row multiplicity, balances, category kinds and pending status.
2. **Make the same question return the same number.** Share the forecast and transaction-type calculations. Keep transfers outside spending, show refunds separately and reconcile every split.
3. **Make actions trustworthy.** Report partial saves and failed requests, preserve context on undo and stop single-row edits changing future rules without consent.
4. **Shorten daily work.** Lead with actionable information. Keep search and filters above the chart, expose review and recovery on mobile and offer compact Home and Budget views.

## Reconciliation evidence

Home and Budget used the same annual plan. One predicted an overrun and the other showed a cushion. The discrepancy came from omitted spending outside the plan and different handling of a partial month.

### Legacy archive

The local importer omitted three records. Two pairs had identical exported fields, and a third pair contained credits in different categories. The original archive was checked before and after the rehearsal. It remains separate from the source tree. Financial totals, personal paths and the file fingerprint are omitted from this copy.

## How to read the findings

Critical means recovery or deletion can affect records beyond what the user expects. High means a wrong decision, incorrect balance or difficult recovery is plausible. Medium covers workflow, clarity, access and scaling. Live denotes read-only observation. Local denotes an isolated reproduction. Code denotes a traced implementation risk. Design denotes a recommendation informed by the observed layout.

**B** means `backend/app`, **U** means `frontend/src` and **F** means `frontend/src/features`. Line numbers refer to backend `6f9514f` and frontend `0c43629`. The deployed revision was not independently identified.

## Recovery

### 01 · A full restore drops three rows

**Critical** · Local API + export

Importing the 13 December JSON into an empty account returned 2,075 of 2,078 entries and a success response. One missing credit even had a different category from its apparent duplicate. The file remains intact.

**Recommended change** — Give each transaction a stable export ID. Restore every occurrence into a fresh account. For an existing account preview conflicts separately and let the user decide. A repeat restore must add zero new rows.

Source · `B/services/backup.py 299–326, 400` · `F/settings/hooks/useBackupImport.ts 187–231`

### 02 · Five income categories become spending categories

**Critical** · Live + local API

Settings shows 18 spending and five income categories. A clean import recreated all 23 names with zero income flags. The 64 income transactions retain their type, so a correct-looking income total can hide empty income pickers and a broken Expected income table.

**Recommended change** — Export and restore category kind. Ask the user to confirm inferred kinds for older files. Preserve the financial-year preference too. Verify counts by kind before declaring success.

Source · `B/schemas.py 449–515` · `B/services/backup.py 116–166` · `F/budget/lib/budgetMath.ts 90–110`

### 03 · Deleting reviewed history also clears pending work

**Critical** · Local API + code

With one processed and one pending entry, the processed-history reset returned success and removed both. Its confirmation describes reviewed history. A backup would not recover that pending row.

**Recommended change** — Disable this action until its scope matches the wording. Delete only raw records belonging to the selected processed IDs, preserve pending and unrelated trash, and preview counts per state.

Source · `B/routers/admin.py 35–58` · `F/settings/components/DangerZoneSection.tsx 47–58`

### 04 · “Full backup” overstates what is saved

**High** · Live + code

The export covers processed entries, entities, budgets and rules. It omits pending and deleted rows, import history, saved Insights and the account’s year mode. Ignore rules are device-local. The local export omitted three pending test rows. The UI calls this a round trip.

**Recommended change** — Show what is included and excluded beside Download. Offer a recovery archive distinct from a spreadsheet merge. Include an import dry run with added, updated, skipped and conflicting rows. Show a pre-reset backup warning with pending counts.

Source · `F/settings/components/BackupImportSection.tsx 74–96` · `B/services/backup.py 53–166` · `B/schemas.py 495–515`

### 05 · An empty month can hide the only way to restore

**High** · Local React

Render one deleted row and no live rows. The empty state replaces the footer containing Show deleted. On the mobile card layout, a deleted row in a mixed month is visible but inert and has no Restore action.

**Recommended change** — Put Recently deleted above the empty-state branch, accessible across months. Add Restore on each mobile card, show the retention date and explain which details will return.

Source · `F/transactions/components/TransactionsList.tsx 91–152, 365–406` · `F/transactions/components/TransactionRowMobile.tsx 53–64`

### 06 · Moving a row back to review discards corrections

**High** · Local API + code

A ₹100 October line edited to ₹190 in November with a different description returned to the original month, amount and name on unprocess. Notes, tags, category and splits belong to the discarded record. A processed delete also keeps only the raw line for recovery.

**Recommended change** — Keep the bank original alongside the edited version. Offer “Review my edits” and “Revert to statement” as separate actions. Undo should restore the exact previous record and settlements.

Source · `B/routers/transactions.py 652–715, 902–947` · `F/transactions/components/TxnContextMenu.tsx 81–94`

### 07 · Restoring a merged source can double-count it

**High** · Local API

Merge ₹100 and ₹50 pending rows. The result is ₹150. Restore the ₹50 source as the dialog suggests is possible. The result is ₹150 plus ₹50. The survivor never reverts. Processed sources also lose their own annotations.

**Recommended change** — Save a merge record with original values and provide a single Undo merge operation. If individual restoration stays possible, preview and adjust the surviving amount in the same operation.

Source · `B/routers/transactions.py 781–859` · `F/transactions/components/MergeDialog.tsx 94–97`

### 08 · Removing everyone leaves unexplained net amounts

**High** · Local API

The People reset removed a ₹40 share from a ₹100 bill but left effective spend at ₹60 with zero shares. The ordinary individual delete path blocks linked people. The bulk path allows this inconsistent state.

**Recommended change** — Block bulk removal of linked people or offer a preview of the recalculation. Preserve historical attribution by archiving people. Require every saved bill to reconcile after removal.

Source · `B/routers/admin.py 78–98` · `B/routers/persons.py 45–72`

### 09 · Two reset actions fail when records are linked

**Medium** · Local API

In the local schema with foreign keys enforced, clearing raw rows while a processed transaction pointed at one returned 500. Clearing mappings while a transaction referenced a rule also returned 500. Production was never exercised.

**Recommended change** — Filter raw deletion to eligible states. Detach links to a deleted rule while retaining historical classifications. Show the conflict and count instead of a generic failure.

Source · `B/routers/admin.py 26–70` · `B/models.py 369–374`

## Totals

### 10 · Home and Budget give opposite year-end advice

**High** · Live + code

For the same financial year, Home projects an overrun and Budget projects spending below plan. Budget annualises nine months of planned-category spending, including partial December. Home uses eight completed months and projects the rest of December. Budget also excludes spending outside the plan.

**Recommended change** — Use one shared forecast and one as-of date. Put planned-category spending, unplanned spending and total spending on separate lines. Show the estimate under a single label everywhere. If both models stay, label their assumptions explicitly.

Source · `F/dashboard/lib/yearOutlook.ts 60–112` · `F/budget/hooks/useBudgetData.ts 117–147` · `F/budget/lib/budgetMath.ts 117–123`

### 11 · Transactions counts transfers as expenses

**High** · Local React + export

The ledger totals treated a ₹100 transfer as ₹100 out. Dashboard spending excludes transfers. The backup contains six transfers, including one unsplit transfer. The other five are fully shared, so summing all six would exaggerate the discrepancy.

**Recommended change** — Give transfers a separate subtotal excluded from income, spending and savings. A selected transfer should stay visible without changing spending. Apply the same treatment to the daily chart and footer.

Source · `F/transactions/lib/txnFormat.ts 23–56` · `F/transactions/world/skyline.ts` · `B/routers/dashboard.py 68–75, 126–145`

### 12 · Credits change meaning between screens

**High** · Local React + code

A ₹100 refund appears under In in the ledger. The API nets it against expenses. Home’s monthly total discards categories with negative net spend, while category detail selects a single dominant transaction type and can omit refunds. A positive pending amount explicitly marked income also displayed as spending in a local component check.

**Recommended change** — Define gross spend, refunds, net spend, income, transfers and pending separately. Keep the raw type in the unified list. A ₹100 purchase and ₹120 refund must explain the same ₹20 net credit on every screen.

Source · `F/transactions/lib/buildUnified.ts 9–28` · `F/transactions/lib/txnFormat.ts 23–56` · `F/dashboard/hooks/useDashboardData.ts 204–225` · `F/category/page.tsx 91–110`

### 13 · An income rule can file a salary as a refund

**High** · Local API + code

A synthetic salary recorded manually as income created a saved rule. A pasted negative salary with the same name then auto-categorised as refund. Matching carries category, tags and splits but no type. A transfer-like string can change classification again.

**Recommended change** — Store or confirm transaction type in rules. Route conflicting credit and category evidence to review. Show the inferred type, rule and financial effect before accepting ambiguous credits.

Source · `B/routers/transactions.py 94–112, 437–490` · `B/routers/uploads.py 246–292`

### 14 · Splits can exceed the bill

**High** · Local API + code

A ₹100 expense accepted a ₹130 fixed share and returned a ₹30 personal cost. The share and personal amount then total ₹160. Percentage-only validation misses fixed and mixed totals. Sign normalisation hides the negative remainder.

**Recommended change** — Validate the combined rupee amount after rounding for manual entry, edits, rules and imports. Show “₹30 over the bill” next to the input. Recompute on changing the total and validate again on the server.

Source · `F/transactions/components/EditPanel.tsx 151–164` · `U/components/ui/PersonShareBuilder.tsx 60–132` · `B/routers/transactions.py 113–154, 921–952`

### 15 · Editing a split reopens a paid share

**High** · Local API

After settling Alex’s ₹30 portion, adding a second person at ₹20 reset Alex to pending. The update replaces every share. This was a synthetic scenario. No settled shares were present in the backup.

**Recommended change** — Update by person ID. Keep settlement on unchanged amounts. For changed amounts ask whether to reopen the difference, with a preview of the person’s new balance.

Source · `B/routers/transactions.py 623–649, 921–944` · `F/transactions/components/EditPanel.tsx 132–137, 181`

### 16 · People reports an unsupported zero balance

**High** · Code

The monthly ledger returns one signed sum per person. The UI hides nonpositive balances, prints ₹0 for You owe them, and repeats the positive amount as Net. Include settled changes the aggregate while the labels still describe money owed. Settle is disabled.

**Recommended change** — Show only supported outstanding amounts or model both directions. Separate paid history from the current balance. Link each person to their open shares with a settlement action, date and amount.

Source · `F/insights/components/PeopleSection.tsx 39–132` · `F/insights/page.tsx 49–71` · `B/routers/dashboard.py 277–315`

## Ledger

### 17 · A failed load looks like a zero balance

**High** · Local React

Both transaction requests returned 503 locally. The page showed zero transactions, ₹0 in and out, and invited a fresh upload. When only processed rows failed, the pending ₹100 appeared as the entire ledger.

**Recommended change** — Reserve the empty state for confirmed successful responses. Show incomplete totals and Retry for partial failure. Retain the last successful period with a timestamp until refreshed. Apply the same distinction to Budget and Insights.

Source · `F/transactions/page.tsx 197–206` · `F/transactions/components/TransactionsList.tsx 109–125` · `F/budget/hooks/useBudgetData.ts 90–105` · `F/insights/hooks/useInsightsRun.ts`

### 18 · Bulk deletion confirms two, attempts one and claims success on failure

**High** · Local React

Select two entries, search for one, then delete. Confirmation counted both IDs. Execution used just the visible row. Its mocked request failed with 503 and the toast still said “Deleted 1 transaction”.

**Recommended change** — Freeze one explicit selection for count, confirmation and action. Count fulfilled requests only. Retain failed rows with Retry. Show visible and hidden selection counts or clear hidden selections.

Source · `F/transactions/page.tsx 491–502, 727–737` · `F/transactions/hooks/useRawMutations.ts 67–88`

### 19 · One edit changes future categorisation

**High** · Local API + code

Change the category of a mapped row with Save as rule off. The local rule still changed from Food to Travel. Quick edits can also change a rule with no visible toggle.

**Recommended change** — Default to this transaction only. Offer a distinct “Also update future matches” action with a before-and-after rule summary. Invalidate the rule list only when the rule actually changes.

Source · `B/routers/transactions.py 889–907` · `F/transactions/components/EditPanel.tsx 181–187, 345–359`

### 20 · A corrected amount can silently fail to save

**High** · Code

Process submits the original row first. A second date or amount update can fail, be ignored, and still yield “Transaction processed”. Quick add and Copy also create before processing, so retrying an incomplete save can create another row.

**Recommended change** — Accept edits in the same operation. Where multiple requests remain, report what saved and retry only the failed step using the existing row ID.

Source · `F/transactions/components/ProcessPanel.tsx 71–100` · `U/hooks/useQuickAdd.ts 35–67` · `F/transactions/hooks/useCopyTransaction.ts 57–83`

### 21 · Cleared notes come back

**Medium** · Local API + code

The editor sends null for an emptied note. A local patch with null left the original text intact because the API treats null as an omitted field.

**Recommended change** — Distinguish an omitted field from an explicit clear. After refresh the note should remain empty, and editing another field should preserve it.

Source · `F/transactions/components/EditPanel.tsx 182` · `B/routers/transactions.py 908–916`

### 22 · Copy to month rejects credits

**Medium** · Local API + code

The copy action passes the stored negative amount directly to raw creation. A negative income payload returned 422. The same constraint applies to negative refunds and transfers. A future copy is allowed where the editor prohibits future dates.

**Recommended change** — Send the magnitude with an explicit type, preserve pending credit direction and use one consistent future-date rule across add, copy and edit.

Source · `F/transactions/hooks/useCopyTransaction.ts 58–79` · `B/schemas.py 153–168` · `F/transactions/components/CopyToMonthDialog.tsx 166`

### 23 · Search misses the amount on the bank statement

**Medium** · Local React + export

A ₹1,800 bill split equally was found by 900 but disappeared when searching 1800. Search is limited to the selected month. The export has 145 split transactions and 173 shares.

**Recommended change** — Match gross and personal amounts, normalise separators and show which amount matched. Add an All dates option with date, person and amount filters and a link back to the originating month.

Source · `F/transactions/page.tsx 199–230` · `F/transactions/hooks/useTransactionsData.ts 18–37`

### 24 · New income categories can disappear from the picker

**Medium** · Code

The income picker filters to income categories, but inline creation calls createCategory with its spending default. The category can disappear from income options as soon as data refreshes.

**Recommended change** — Pass the selected kind through every creation path. Keep the newly created option selected. Reject incompatible category and transaction types during bulk actions.

Source · `U/lib/api/categories.ts 10–13` · `U/hooks/useQuickAdd.ts 69–72` · `F/transactions/components/ProcessPanel.tsx 66, 132` · `F/transactions/components/EditPanel.tsx 115, 194`

### 25 · A quick category change can leave old charts behind

**Medium** · Code

The quick paths refresh monthly entries and dashboard data. Category detail and Insights use a separate full-history cache with a five-minute freshness window. A moved transaction may still appear under its old category.

**Recommended change** — Update or invalidate processedAll and affected category counts on every quick mutation. Opening a category immediately after a change should agree with the ledger.

Source · `F/transactions/hooks/useProcessedMutations.ts 59–98` · `F/dashboard/hooks/useAllProcessedTransactions.ts 17–29` · `U/lib/queryKeys.ts`

## Imports

### 26 · Duplicate handling fails in opposite directions

**High** · Local React + API

Two identical fresh rows were both excluded by default. When one history lookup failed, preview excluded neither even when the raw lookup found a match. An exact reordered batch returned 409, but adding one new row allowed the overlapping batch through.

**Recommended change** — Keep one occurrence by default for a new group. Show counts for new, matched and uncertain rows. A failed check must say “Not checked”. Compare again when saving and permit deliberate repeated charges.

Source · `F/upload/lib/buildPreviewResult.ts 18–74` · `B/routers/uploads.py 246–292`

### 27 · Ignore rules follow the browser across accounts

**Medium** · Code

One local storage key holds every ignore keyword. A second user on a shared device inherits it. A new device lacks it. Matching substrings deselect rows during preview.

**Recommended change** — Scope by account, list the matched keyword beside every exclusion and offer review of all ignored rows. Include rules in the account export or explicitly call them device-only.

Source · `U/lib/ignoreRules.ts 10–45` · `F/upload/lib/buildPreviewResult.ts 15–21`

### 28 · An accidental dismissal loses work

**Medium** · Code

The import dialog owns the file queue and closes on backdrop click or Escape. The transaction panel can disappear on swipe, backdrop or row switch without checking the edit form’s dirty state.

**Recommended change** — Keep drafts in memory across accidental closes. Confirm before dropping edited rows, exclusions or queued files. Return focus to the initiating control.

Source · `F/transactions/components/ImportDialog.tsx 31–66` · `F/transactions/components/TxnSidePanel.tsx 15–28` · `F/transactions/components/TransactionsList.tsx 408–429`

### 29 · CSV cannot reliably reconcile shared bills

**Medium** · Code

The CSV includes the gross amount but omits personal cost, type and settlement. Descriptions and notes are escaped, while categories and tags containing commas can shift columns. The current names did not contain commas.

**Recommended change** — Use a consistent CSV writer. Export gross amount, personal amount, type and split summary. Identify the scope as processed history and add a separate split detail export.

Source · `F/settings/lib/backupExport.ts 13–32`

## Experience

### 30 · Home hides the explanation below the first screen

**Medium** · Live + design

At 2560 × 1156, Where it went started at y=1,339, The year at 2,487 and Trend at 3,674. The section rail helps, but checking the reason for an overrun still requires navigation past a large visual area.

**Recommended change** — Keep the summary sentence. Put the top three drivers, pending count, unplanned amount and a filtered ledger link alongside it. Offer a compact default for repeat visits and retain the visual journey as an option.

Source · `F/dashboard/page.tsx` · `F/dashboard/components/VerdictBlock.tsx` · `F/dashboard/world/HomeWorld.tsx`

### 31 · The daily chart pushes ledger work down the page

**Medium** · Live + design

October had 158 rows. Search started at y=453 and the first checkbox at y=696. The scroll area was 9,006 pixels tall. The chart and category drop targets precede everyday work even when pending spend is zero. Filters change the table while the chart retains the whole month.

**Recommended change** — Move the toolbar above the chart and keep it reachable while scrolling. Collapse the chart and drop area when reviewing finished months. Label the chart scope or let a day filter the rows with one click.

Source · `F/transactions/page.tsx 188–204, 548–669` · `F/transactions/components/DragDropOverlay.tsx`

### 32 · A partial month looks current and complete

**Medium** · Live + code

The export ends 2 December. On 13 December the annual view already described nine months elapsed. Home retains October in the picker while projecting from December. The last import date and the last transaction date are different signals.

**Recommended change** — Display selected month, data through date and forecast date separately. Say “December may be incomplete” and offer a closed-month comparison. Avoid implying that every missing day is zero spend.

Source · `F/dashboard/page.tsx 147–158` · `F/budget/hooks/useBudgetData.ts 90–95` · `U/hooks/usePeriod.ts`

### 33 · The budget is too rigid for one-off costs

**Medium** · Live + code

Editing a monthly allocation changes every month. A one-off purchase appeared far above a flat monthly allocation. Expected income showed dashes for all five sources, with no inline amount editor. Investments also reduce the displayed Saved figure.

**Recommended change** — Support one-off allocations and “from this month” edits. Distinguish cash left after investments from savings including investments. Make income targets editable or label that table Income received.

Source · `F/budget/lib/budgetMath.ts 7–20, 70–108` · `F/budget/components/AddBudgetModal.tsx 56` · `F/budget/components/IncomeCategoryRow.tsx`

### 34 · Insights mixes an old narrative with live balances

**Medium** · Live + code

The visible analysis was last generated on 10 October. New transactions extend into December. The saved run is account-wide and People follows the selected month. The timestamp alone does not explain which figures include newer activity.

**Recommended change** — Put the analysis range and “New entries since analysis” above the headline. Label People as live. Keep basic trends available without leaving Kosh to generate and paste an external model response. Retain merchant anonymisation.

Source · `F/insights/page.tsx 45–115` · `F/insights/hooks/useInsightsRun.ts 17–43` · `F/insights/components/InsightsRunView.tsx 139`

### 35 · Small targets and mobile action gaps slow review

**Medium** · Live + code

Desktop table headings measured 10.5px, filters 11.5px and the shortcut hint 18×18px. The mobile cards lack selection and the desktop action menu. A keyboard or touch user should not need hover to obtain the daily breakdown. Small visual boxes alone do not prove a WCAG failure.

**Recommended change** — Raise secondary text size and contrast, preserve padded hit areas and check target spacing. Offer a card action menu, Select mode and an accessible daily list. Keep the existing keyboard shortcuts and text alternatives.

Source · `F/transactions/components/TransactionRowMobile.tsx` · `F/transactions/components/TransactionsList.tsx 129–158` · `F/transactions/transactions.css`

### 36 · Password users lack a recovery path

**Medium** · Code

Login offers sign-in and registration. The API exposes password change while signed in but no forgotten-password flow. A returning password-only user who forgets it cannot reach their history through this interface.

**Recommended change** — Provide a visible account recovery path with clear instructions and a return to the previous page after sign-in.

Source · `U/pages/LoginPage.tsx 112–175` · `B/routers/auth.py`

### 37 · A single category can require years of data

**Medium** · Local API + code

The uncompressed local processed response for 2,075 restored rows was about 952 KB. Home, Insights and category detail use full history. The ledger renders desktop and mobile rows together. This is a scaling risk, not a measured production delay.

**Recommended change** — Load summary data first, query history by category or range on demand, render one row layout at a time and measure time to first usable ledger on an ordinary phone.

Source · `F/dashboard/hooks/useAllProcessedTransactions.ts` · `F/category/page.tsx` · `F/transactions/components/TransactionsList.tsx` · `B/routers/transactions.py 246–290`

## Coverage and limits

Production review covered the signed-in desktop Home, Transactions, Budget, Insights and Settings views. No production import, edit, deletion or action test was performed. The existing download was read locally. No source changes were made in either repository.

The workspace prevented binding a localhost port and starting PostgreSQL. Local checks used FastAPI TestClient with SQLite and foreign keys enabled, plus React Testing Library, jsdom and mocked localhost responses. The frontend build succeeded. All 572 existing frontend checks and 188 backend checks passed. Eight extra frontend scenarios and disposable API accounts were used to inspect behaviour. The passing suites do not rule out the defects above.

Mobile findings cover the rendered card component and responsive source. Physical touch behaviour, a full screen-reader walkthrough, PostgreSQL-specific behaviour, live OAuth and every bank statement format remain unverified. No raw transaction descriptions, account credentials or personal names from the backup are included.

## Official implementation references

- [W3C · Preventing mistakes when changing or deleting stored data](https://www.w3.org/WAI/WCAG22/Understanding/error-prevention-legal-financial-data.html)
- [W3C · Keyboard access](https://www.w3.org/WAI/WCAG22/Understanding/keyboard.html) and [minimum target size and spacing exceptions](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html)
- [FastAPI · Partial updates and omitted fields](https://fastapi.tiangolo.com/tutorial/body-updates/)
- [TanStack Query · Loading, success and error states](https://tanstack.com/query/latest/docs/framework/react/guides/queries)
- [MDN · Reading individual Promise.allSettled outcomes](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Promise/allSettled)
- [RFC Editor · CSV field escaping](https://www.rfc-editor.org/rfc/rfc4180)
