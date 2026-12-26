# Canonical `ftax` CSV Format

`ftax` is **CSV-first**: it does **not** scrape PDFs directly.
If a broker only gives you a PDF (or has an unsupported export layout), convert it into this single CSV format (manually or with AI), then pass the `.csv` directly to `ftax itr` or `ftax advance-tax`.

Starter sample template: [`docs/templates/ftax_template.csv`](templates/ftax_template.csv) (synthetic example rows covering every event type).

## Columns

### Required (most rows)
| Column | Example | Notes |
|---|---|---|
| `type` | `BUY`, `SELL`, `VEST`, `ESPP_PURCHASE`, `DRIP`, `SELL_TO_COVER`, `TRANSFER_IN`, `SPLIT`, `DIVIDEND`, `HOLDING`, `CASH` | Case-insensitive (`DIV` and `POSITION` also accepted) |
| `date` | `2026-08-31` | Prefer `YYYY-MM-DD` (acquisition date for `HOLDING`) |
| `ticker` | `AAPL` | Stock/ETF symbol |
| `quantity` | `10` | Always positive (`0` for `DIVIDEND` / `CASH`) |
| `price` | `186.30` | Unit price in `currency` (cost per share for `HOLDING`) |
| `gross_amount` | `1863.00` | Total value in `currency` (balance for `CASH`, total cost for `HOLDING`) |
| `fees` | `0.86` | Positive commission/fees in `currency` |
| `withholding_tax` | `12.50` | Positive foreign tax withheld (for `DIVIDEND`) |
| `currency` | `USD` | ISO currency code (`USD`, `EUR`, `GBP`, etc.) |
| `account_id` | `MS_999999` | Broker account identifier (no commas) |
| `broker` | `MORGAN_STANLEY` | `IBKR`, `MORGAN_STANLEY`, `INDMONEY`, or `GENERIC` |

### Optional (for exact Schedule FA / RSU / Split fidelity)
| Column | Notes |
|---|---|
| `company_name` | Entity display name (auto-filled for known tickers) |
| `isin` | e.g. `US0378331005` |
| `lot_id` | Unique lot ID to force exact lot matching (e.g. `MS_LONG_LOT1`) |
| `split_ratio` | Factor for `SPLIT` rows (e.g. `4` for 4-for-1 split) |
| `stc_hint` | Shares sold-to-cover from a specific `VEST` grant |
| `preferred_acq_date` | Restrict a `SELL` / `SELL_TO_COVER` match to lots acquired on `YYYY-MM-DD` |
| `close_price` | Unit market price on `as_of_date` (for `HOLDING`) |
| `as_of_date` | Snapshot date `YYYY-MM-DD` (marks `HOLDING` as end-of-period snapshot) |
| `opening_date` | Account opening date `YYYY-MM-DD` (for Schedule FA Table A2) |
| `ownership_status` | `OWNER`, `BENEFICIAL_OWNER`, or `BENIFICIARY` |
| `institution_name` | Broker legal name (for Table A2) |
| `institution_address` | Broker address without commas (for Table A2) |
| `institution_zip` | Broker ZIP code (for Table A2) |
| `description` | Optional audit note |

## Minimal Example

```csv
type,date,ticker,quantity,price,gross_amount,fees,withholding_tax,currency,account_id,broker,lot_id
VEST,2023-08-18,TEAM,20,186.30,3726.00,0,0,USD,MS_999999,MORGAN_STANLEY,LOT_1
SELL,2026-08-31,TEAM,20,195.11,3902.20,0.86,0,USD,MS_999999,MORGAN_STANLEY,LOT_1
DIVIDEND,2026-09-10,MSFT,0,0,1.60,0,0.40,USD,100000001,INDMONEY,
HOLDING,2023-08-18,TEAM,30,186.30,5589.00,0,0,USD,MS_999999,MORGAN_STANLEY,
CASH,2026-12-31,USD,0,0,250.50,0,0,USD,U0000001,IBKR,
```

## AI Conversion Prompt (Redact Personal Info First)

Before pasting a statement into any cloud AI, redact your name, PAN, and real account number (replace with a placeholder like `ACCT_1`).

> Convert this foreign broker statement into the canonical `ftax` CSV format with header:
> `type,date,ticker,quantity,price,gross_amount,fees,withholding_tax,currency,account_id,broker,lot_id,split_ratio,stc_hint,close_price,as_of_date,description`
>
> Rules:
> - Use ONLY `type` values: `BUY`, `SELL`, `VEST`, `ESPP_PURCHASE`, `DRIP`, `SELL_TO_COVER`, `TRANSFER_IN`, `SPLIT`, `DIVIDEND`, `HOLDING`, `CASH`.
> - Format all dates as `YYYY-MM-DD`.
> - Keep `quantity`, `price`, `gross_amount`, `fees`, and `withholding_tax` positive numbers (no `$` or commas).
> - Never invent missing acquisition dates or cost basis — leave blank and add a note in a separate summary after the CSV.
> - Output raw CSV only inside a single ```csv block.
