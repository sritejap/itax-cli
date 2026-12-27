# Indian Tax CLI (`itax`)

Zero-dependency Python CLI for Indian tax calculations and foreign schedules — starting with **Interactive Brokers (IBKR)**, **Morgan Stanley (StockPlan Connect / Shareworks / E*TRADE)**, **INDmoney (US Stocks)**, and any broker via the canonical CSV format.

`itax` currently has **two dedicated modes**:

1. **Mode 1 — `itax advance-tax` (Financial Year: Apr 1 – Mar 31):** Fast advance tax check — Rule 115 SBI TTBR dividends, FIFO capital gains, Form 67 FTC, and Sec 234C quarterly installments.
2. **Mode 2 — `itax itr` (Seamless ITR Upload Package):** Upload-ready **Schedule FA** (CY Jan 1 – Dec 31), **Schedule FSI** (FY, Capital Gains + Other Sources), **Schedule TR** (FY, Section 90 reconciled to FSI), **Form 67 Summary**, pre-flight portal validation, and optional **ITR-2/ITR-3 JSON patching**.

## Quick Usage

### 1. Generate Foreign Schedules (Schedule FA, FSI, TR, Form 67)
```bash
cd itax-cli

./itax itr /path/to/statements \
  --fy 2026-27 --slab 30 --surcharge 15 --tin YOUR_TIN --exclude-sell-to-cover
```

### 2. Compute Advance Tax Owed (FY only)
```bash
./itax advance-tax /path/to/statements \
  --fy 2026-27 --slab 30 --surcharge 15 --advance-paid 30000 --exclude-sell-to-cover
```

### 3. Optional: save your default flags once (`./itax.json`)
See [itax.example.json](itax.example.json) for all personal profile options (gitignored as `./itax.json`). Indian tax-law parameters (slabs, Sec 87A rebate, surcharge brackets, LTCG rate, cess) live separately in [foreign_tax/tax_rules.json](foreign_tax/tax_rules.json).

```bash
./itax init /path/to/statements \
  --fy 2026-27 --slab 30 --surcharge 15 --advance-paid 30000 --tin YOUR_TIN

# Then simply run:
./itax itr
./itax advance-tax
```

### Optional extra flags
- `--cy 2026` — Override Schedule FA calendar year (defaults to start year of `--fy`)
- `--exclude-unvested` — Exclude future-vesting promo shares from Schedule FA
- `--fa-granularity lot|ticker` — Table A3 grouping (default: `lot`)
- `--base-itr ITR2_prefill.json --patch-os` — Patch an official ITR-2/ITR-3 JSON
- `--interest 16841` — Include domestic bank interest in `advance-tax` total (excluded from foreign schedules)
- `--out-dir <dir>` — Custom output directory
- `--offline` — Use cached TTBR & prices only
- `--config <path>` — Use a specific config file instead of `./itax.json`

## Outputs by Mode

### Mode 1 (`advance-tax` -> `--out-dir`)
- `dividends_ttbr.csv` — Every dividend, Rule 115 specified date, actual SBI TTBR date/rate, INR gross & WHT
- `capital_gains.csv` — FIFO lot-by-lot capital gains with buy/sell TTBR rates and STCG/LTCG split
- `advance_tax_summary.json` — Quarter-wise Sec 234C advance tax breakdown and Form 67 FTC summary
- `advance_tax_report.md` — Clean Markdown report

### Mode 2 (`itr` -> `--out-dir`)
- `schedule_fa_table_a2.csv` — Upload directly to **Schedule FA -> Table A2** on `incometax.gov.in`
- `schedule_fa_table_a3.csv` — Upload directly to **Schedule FA -> Table A3** on `incometax.gov.in`
- `schedule_fsi.csv` & `schedule_fsi.md` — Head-wise **Schedule FSI** (Capital Gains + Other Sources, accurate per-head Indian tax)
- `schedule_tr.csv` & `schedule_tr.md` — Country-wise **Schedule TR** (Section 90, reconciled strictly to Schedule FSI)
- `form_67_summary.csv` & `form_67_summary.md` — Ready for filing **Form 67** *before* your ITR
- `dividends_ttbr.csv` & `capital_gains.csv` — Supporting audit tables
- `schedule_fa_payload.json` — Combined structured JSON for `itax patch-itr`
- `<base_itr>_patched.json` — Ready-to-import ITR-2/ITR-3 JSON (when `--base-itr` is passed)
- `itr_upload_checklist.md` — Step-by-step portal upload order + pre-flight validation findings

## Other Commands
- `./itax ttbr --sync` — Sync / query SBI TTBR exchange rates
- `./itax patch-itr ITR2_prefill.json --payload ./itr_output/schedule_fa_payload.json --out ITR2_ready.json --patch-os` — Standalone JSON patcher

## Supported Statement Formats (CSV-First)
- **Canonical `itax` CSV (recommended for any broker or AI-converted PDF):** See [docs/CSV_FORMAT.md](docs/CSV_FORMAT.md) (supports `BUY`, `SELL`, `VEST`, `ESPP_PURCHASE`, `DRIP`, `SELL_TO_COVER`, `TRANSFER_IN`, `SPLIT`, `DIVIDEND`, `HOLDING`, `CASH`).
- **IBKR:** Activity Statement CSV, Flex Query XML
- **Morgan Stanley:** StockPlan Connect / Shareworks (CSV/XLSX/ZIP), E*TRADE (`Gain & Loss`, `Transactions`, `Holdings` CSV/XLSX)
- **INDmoney:** US Stocks Excel (`.xlsx`) Tax Report (`Capital Gains`, `Dividends`, `Holdings`/`Schedule FA`) and CSV exports
- **PDFs:** `itax` intentionally skips PDF scraping — convert PDFs to the canonical CSV using [docs/CSV_FORMAT.md](docs/CSV_FORMAT.md) (or the included `.agents/skills/itax-csv/SKILL.md` skill) so all tax & schedule calculations remain deterministic and auditable.

## Notes on Portal Upload
- **File Form 67 first**, before submitting your ITR, to claim Foreign Tax Credit under Rule 128.
- **CSV Bulk Upload:** Uploading a CSV for Table A2 or Table A3 overwrites existing manual rows in that table.
- **JSON Upload:** Download your pre-filled ITR-2 JSON from `incometax.gov.in`, run `itax itr --base-itr ...` (or `itax patch-itr`), and review every schedule in the ITR Offline Utility before submitting.
- **Always review** placeholder addresses, unvested promo shares (`--exclude-unvested`), and pre-Dec-31 closing balances (re-download statements after Dec 31 for final Schedule FA filing).
