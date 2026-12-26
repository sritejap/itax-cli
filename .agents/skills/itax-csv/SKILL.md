---
name: itax-csv
description: Convert any broker PDF or unsupported export into the canonical itax CSV format so itax can calculate advance tax and ITR schedules deterministically.
---

# Convert Broker Statement to Canonical `itax` CSV

Use this skill when the user provides a PDF statement or an unsupported broker CSV/XLSX and wants to feed it into `itax`.

## Steps
1. Read `docs/CSV_FORMAT.md` in the `itax-cli` repo for the exact canonical column list and allowed `type` values.
2. Extract rows from the statement faithfully without guessing or inventing missing data:
   - Never fabricate missing `Original Acquisition Date` or cost basis; flag them clearly to the user instead.
   - Normalize every date to `YYYY-MM-DD`.
   - Keep `quantity`, `price`, `gross_amount`, `fees`, and `withholding_tax` as positive plain decimals (no `$`, `₹`, or thousands commas).
   - For RSU long-share sales that include original vest date & cost basis, emit matching `VEST` + `SELL` rows sharing a `lot_id` (e.g. `MS_LONG_<ref>`).
   - Match dividend withholding tax rows to their dividend event and store positive `withholding_tax` on the `DIVIDEND` row.
   - Do not include commas inside text fields (`company_name`, `institution_name`, `institution_address`).
3. Write the normalized CSV outside version control (e.g. inside the user's statements folder, never committed to git).
4. Run `itax advance-tax <csv>` or `itax itr <csv> --offline` and verify:
   - Zero unknown-type or invalid-date warnings from `parse_generic_csv`.
   - Row counts and totals (gross dividends, WHT, share quantities, sale proceeds) reconcile exactly against the source statement.
