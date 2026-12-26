"""Schedule FA (Table A2 & Table A3) builder, portal CSV exporter, and ITR-2/ITR-3 JSON patcher."""

import csv
import datetime
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .models import (
    BrokerAccount,
    DividendEvent,
    Form67Row,
    RealizedGain,
    ScheduleFARowA2,
    ScheduleFARowA3,
    ScheduleFSIRow,
    ScheduleTRRow,
    StatementBundle,
    TaxSummary,
)
from .parsers.utils import clean_csv_text, lookup_entity_metadata
from .tax_engine import fy_bounds
from .ttbr import HistoricalPriceResolver, TTBRResolver


TABLE_A2_CSV_HEADERS = [
    "Country/Region name",
    "Country Name and Code",
    "Name of Financial Institution",
    "Address of Financial Institution",
    "ZIP Code",
    "Account Number",
    "Status",
    "Account Opening Date",
    "Peak Balance during the Period",
    "Closing Balance",
    "Nature of Amount",
    "Gross Amount Paid/Credited",
]

TABLE_A3_CSV_HEADERS = [
    "Country/Region name",
    "Country Name and Code",
    "Name of entity",
    "Address of entity",
    "ZIP Code",
    "Nature of entity",
    "Date of acquiring the interest",
    "Initial value of the investment",
    "Peak value of investment during the Period",
    "Closing balance",
    "Total gross amount paid/credited with respect to the holding during the period",
    "Total gross proceeds from sale or redemption of investment during the period",
]


SCHEDULE_FSI_CSV_HEADERS = [
    "Country/Region name",
    "Country Code",
    "Taxpayer Identification Number",
    "Head of Income",
    "Income from outside India (INR)",
    "Tax paid outside India (INR)",
    "Tax payable on such income under normal provisions in India (INR)",
    "Tax relief available in India (INR)",
    "Relevant article of DTAA",
    "Section",
]

SCHEDULE_TR_CSV_HEADERS = [
    "Country/Region name",
    "Country Code",
    "Taxpayer Identification Number",
    "Total tax paid outside India (INR)",
    "Total tax relief available (INR)",
    "Relief claimed under Section",
    "Relief under Section 90/90A (INR)",
    "Relief under Section 91 (INR)",
    "Tax refunded/claimed outside India (Y/N)",
]

FORM_67_CSV_HEADERS = [
    "Country/Region name",
    "Country Code",
    "Nature of Income",
    "DTAA Article",
    "Foreign Income (INR)",
    "Foreign Tax Paid (INR)",
    "Indian Tax Attributable (INR)",
    "Effective Indian Tax Rate (%)",
    "Foreign Tax Rate (%)",
    "FTC Claimed (INR)",
    "Relief Section",
    "Note",
]


def _is_future_unvested_holding(company_name: str, eval_end: str) -> Optional[str]:
    """Return vesting date string if holding description indicates unvested future promo shares."""
    m = re.search(r"vesting:\s*(\d{4}-\d{2}-\d{2})", company_name or "", flags=re.IGNORECASE)
    if m and m.group(1) > eval_end:
        return m.group(1)
    return None


def _reconstruct_lots_for_cy(
    bundle: StatementBundle,
    cy_start: str,
    cy_end: str,
    skip_account_keys: Optional[set] = None,
    exclude_unvested: bool = False,
    eval_end: Optional[str] = None,
) -> Tuple[List[dict], List[str]]:
    """Reconstruct lot histories (acq_date, exit_date, splits, daily qty schedule, dividends, sales)."""
    warnings: List[str] = []
    skip_keys = skip_account_keys or set()
    cutoff_date = eval_end or cy_end
    acq_types = {"BUY", "VEST", "ESPP_PURCHASE", "DRIP", "TRANSFER_IN"}
    trades_sorted = sorted(
        bundle.trades,
        key=lambda t: (
            t.date,
            0 if t.trade_type in acq_types else (1 if t.trade_type == "SPLIT" else 2),
            t.ticker,
        ),
    )

    all_lots: List[dict] = []
    queues: Dict[Tuple[str, str, str], List[dict]] = {}

    def _add_lot(lot_dict: dict) -> None:
        all_lots.append(lot_dict)
        k = (lot_dict["broker"], lot_dict["account_id"], lot_dict["ticker"])
        queues.setdefault(k, []).append(lot_dict)

    # First seed dated HoldingSnapshots (e.g. Morgan Stanley Share Holdings from prior years)
    trade_acq_dates_by_key: Dict[Tuple[str, str, str], set] = {}
    for tr in trades_sorted:
        if tr.trade_type in acq_types and tr.date <= cy_end and not tr.lot_id.startswith("MS_LONG_"):
            trade_acq_dates_by_key.setdefault((tr.broker, tr.account_id, tr.ticker), set()).add(tr.date)

    for h in bundle.holdings:
        if (h.broker, h.account_id) in skip_keys or h.quantity <= 0:
            continue
        vest_future = _is_future_unvested_holding(h.company_name, cutoff_date)
        if vest_future:
            if exclude_unvested:
                warnings.append(
                    f"Excluded unvested holding {h.quantity:.4f} {h.ticker} ({h.broker} {h.account_id}, vesting {vest_future}) from Schedule FA."
                )
                continue
            warnings.append(
                f"Included promotional/unvested holding {h.quantity:.4f} {h.ticker} ({h.broker} {h.account_id}, vesting {vest_future}); "
                "pass --exclude-unvested to omit from Schedule FA Table A3."
            )
        if not h.acquisition_date:
            continue
        key = (h.broker, h.account_id, h.ticker)
        if h.acquisition_date in trade_acq_dates_by_key.get(key, set()):
            continue
        if h.acquisition_date > cy_end:
            continue
        unit_c = h.cost_price if h.cost_price > 0 else (h.cost_basis / h.quantity if h.quantity > 0 else h.close_price)
        _add_lot(
            {
                "broker": h.broker,
                "account_id": h.account_id,
                "ticker": h.ticker,
                "company_name": h.company_name,
                "isin": h.isin,
                "currency": h.currency,
                "acq_date": h.acquisition_date,
                "qty_initial": h.quantity,
                "qty_rem": h.quantity,
                "unit_cost_fx": unit_c,
                "close_price_hint": h.close_price,
                "lot_id": h.lot_id,
                "is_end_snapshot": h.is_end_snapshot,
                "splits": [],  # list of (split_date, ratio)
                "sales": [],  # list of (sell_date, qty_sold_post_split_basis, proceeds_fx)
                "dividends_fx": 0.0,
                "dividends_inr": 0.0,
            }
        )

    # Replay trades, splits, and sells chronologically
    for tr in trades_sorted:
        if (tr.broker, tr.account_id) in skip_keys or tr.date > cy_end:
            continue
        key = (tr.broker, tr.account_id, tr.ticker)
        q = queues.setdefault(key, [])

        if tr.trade_type in acq_types:
            unit_c = tr.price_per_unit if tr.price_per_unit > 0 else (
                tr.gross_amount / tr.quantity if tr.quantity > 0 else 0.0
            )
            _add_lot(
                {
                    "broker": tr.broker,
                    "account_id": tr.account_id,
                    "ticker": tr.ticker,
                    "company_name": tr.company_name,
                    "isin": tr.isin,
                    "currency": tr.currency,
                    "acq_date": tr.date,
                    "qty_initial": tr.quantity,
                    "qty_rem": tr.quantity,
                    "unit_cost_fx": unit_c,
                    "lot_id": tr.lot_id,
                    "is_end_snapshot": False,
                    "stc_rem": tr.stc_hint,
                    "splits": [],
                    "sales": [],
                    "dividends_fx": 0.0,
                    "dividends_inr": 0.0,
                }
            )
            q.sort(key=lambda x: x["acq_date"])
            continue

        if tr.trade_type == "SPLIT":
            ratio = tr.split_ratio if tr.split_ratio > 0 else 1.0
            if ratio != 1.0:
                for lot in q:
                    if lot["qty_rem"] > 1e-9 and lot["acq_date"] <= tr.date:
                        lot["qty_rem"] *= ratio
                        lot["unit_cost_fx"] /= ratio
                        lot["splits"].append((tr.date, ratio))
            continue

        if tr.trade_type not in ("SELL", "SELL_TO_COVER"):
            continue

        needed = tr.quantity
        sell_price = tr.price_per_unit if tr.price_per_unit > 0 else (
            tr.gross_amount / tr.quantity if tr.quantity > 0 else 0.0
        )

        order: List[int] = []
        if tr.lot_id:
            for idx, lot in enumerate(q):
                if lot["qty_rem"] > 1e-9 and lot.get("lot_id") == tr.lot_id:
                    order.append(idx)

        if not tr.require_exact_lot:
            for idx, lot in enumerate(q):
                if idx in order or lot["qty_rem"] <= 1e-9 or lot["acq_date"] > tr.date:
                    continue
                if tr.preferred_acq_date and lot["acq_date"] != tr.preferred_acq_date:
                    continue
                if lot.get("is_end_snapshot"):
                    continue
                order.append(idx)

        use_stc_hints = bool(
            tr.preferred_acq_date
            and abs(sum(q[i].get("stc_rem", 0.0) for i in order) - needed) <= 1e-4
        )
        for idx in order:
            if needed <= 1e-9:
                break
            lot = q[idx]
            cap = lot.get("stc_rem", 0.0) if use_stc_hints else lot["qty_rem"]
            take = min(needed, lot["qty_rem"], cap)
            if take <= 1e-9:
                continue
            lot["qty_rem"] -= take
            if use_stc_hints:
                lot["stc_rem"] = max(0.0, lot.get("stc_rem", 0.0) - take)
            needed -= take
            lot["sales"].append((tr.date, take, take * sell_price))

        if needed > 1e-5 and cy_start <= tr.date <= cy_end:
            if not tr.require_exact_lot:
                warnings.append(
                    f"Schedule FA CY {cy_start[:4]}: SELL of {needed:.4f} {tr.ticker} on {tr.date} has no prior acquisition lot; "
                    "using sell date as fallback acquisition date."
                )
            _add_lot(
                {
                    "broker": tr.broker,
                    "account_id": tr.account_id,
                    "ticker": tr.ticker,
                    "company_name": tr.company_name,
                    "isin": tr.isin,
                    "currency": tr.currency,
                    "acq_date": tr.date,
                    "qty_initial": needed,
                    "qty_rem": 0.0,
                    "unit_cost_fx": 0.0 if tr.require_exact_lot else sell_price,
                    "lot_id": tr.lot_id,
                    "is_end_snapshot": False,
                    "splits": [],
                    "sales": [(tr.date, needed, needed * sell_price)],
                    "dividends_fx": 0.0,
                    "dividends_inr": 0.0,
                }
            )

    # Undated HoldingSnapshots (e.g. IBKR Open Positions with grant/opening shares not in Trades)
    for h in bundle.holdings:
        if (h.broker, h.account_id) in skip_keys or h.quantity <= 0 or h.acquisition_date:
            continue
        vest_future = _is_future_unvested_holding(h.company_name, cutoff_date)
        if vest_future:
            if exclude_unvested:
                continue
            warnings.append(
                f"Included promotional/unvested holding {h.quantity:.4f} {h.ticker} ({h.broker} {h.account_id}, vesting {vest_future}); "
                "pass --exclude-unvested to omit from Schedule FA Table A3."
            )
        key = (h.broker, h.account_id, h.ticker)
        q = queues.get(key, [])
        trade_open = sum(l["qty_rem"] for l in q)
        delta = h.quantity - trade_open
        if delta > 0.001:
            unit_c = h.cost_price if h.cost_price > 0 else (h.cost_basis / h.quantity if h.quantity > 0 else h.close_price)
            _add_lot(
                {
                    "broker": h.broker,
                    "account_id": h.account_id,
                    "ticker": h.ticker,
                    "company_name": h.company_name,
                    "isin": h.isin,
                    "currency": h.currency,
                    "acq_date": cy_start,
                    "qty_initial": delta,
                    "qty_rem": delta,
                    "unit_cost_fx": unit_c,
                    "close_price_hint": h.close_price,
                    "lot_id": h.lot_id,
                    "is_end_snapshot": True,
                    "splits": [],
                    "sales": [],
                    "dividends_fx": 0.0,
                    "dividends_inr": 0.0,
                }
            )

    active_lots: List[dict] = []
    for lot in all_lots:
        qty_at_cy_start = _lot_qty_on_date(lot, (datetime.date.fromisoformat(cy_start) - datetime.timedelta(days=1)).isoformat())
        if lot["acq_date"] < cy_start and qty_at_cy_start <= 1e-9:
            continue
        active_lots.append(lot)

    return active_lots, warnings


def _lot_qty_on_date(lot: dict, d_str: str) -> float:
    if d_str < lot["acq_date"]:
        return 0.0
    qty = lot["qty_initial"]
    # Apply splits up to d_str and subtract sales (converting post-split sales back if evaluated pre-split)
    cum_ratio = 1.0
    for sp_d, r in sorted(lot.get("splits", [])):
        if sp_d <= d_str:
            qty *= r
            cum_ratio *= r
    total_ratio = 1.0
    for _, r in lot.get("splits", []):
        total_ratio *= r
    # Sales are stored in post-all-splits units if split occurred earlier; adjust if pre-split
    for sd, q_sold, _ in lot["sales"]:
        if sd <= d_str:
            qty -= q_sold * (cum_ratio / total_ratio if total_ratio else 1.0)
    return max(0.0, qty)


def compute_schedule_fa(
    bundle: StatementBundle,
    cy_year: int,
    ttbr_resolver: TTBRResolver,
    price_resolver: HistoricalPriceResolver,
    granularity: str = "lot",
    as_of_date: Optional[str] = None,
    exclude_unvested: bool = False,
) -> Tuple[List[ScheduleFARowA2], List[ScheduleFARowA3], List[str]]:
    """Compute Schedule FA Table A2 & Table A3 rows for calendar year cy_year (Jan 1 - Dec 31)."""
    cy_start = f"{cy_year}-01-01"
    cy_end = f"{cy_year}-12-31"
    eval_end = min(cy_end, as_of_date) if as_of_date else cy_end
    warnings: List[str] = []

    use_precomputed = bool(bundle.precomputed_fa_a3 and bundle.precomputed_fa_year == cy_year)
    skip_acct_keys = set()
    if use_precomputed:
        skip_acct_keys = {(r.broker, r.account_id) for r in bundle.precomputed_fa_a3}

    active_lots, lot_warnings = _reconstruct_lots_for_cy(
        bundle,
        cy_start,
        cy_end,
        skip_account_keys=skip_acct_keys,
        exclude_unvested=exclude_unvested,
        eval_end=eval_end,
    )
    warnings.extend(lot_warnings)

    # Pre-fetch historical price series per ticker for CY
    tickers = sorted({lot["ticker"] for lot in active_lots})
    price_series_by_ticker: Dict[str, Dict[str, Dict[str, float]]] = {}
    for t in tickers:
        series = price_resolver.get_series(t, cy_start, eval_end)
        price_series_by_ticker[t] = series
        if not series:
            warnings.append(
                f"No daily market price series available for {t} in CY {cy_year} (offline or unknown ticker); "
                "Peak/Closing values fall back to statement cost/close/trade prices."
            )

    # Build snapshot close price hints from Holdings
    close_hints: Dict[Tuple[str, str, str], float] = {}
    for h in bundle.holdings:
        if h.close_price > 0:
            close_hints[(h.broker, h.account_id, h.ticker)] = h.close_price

    # Allocate CY dividends across lots open on dividend pay date (skip accounts already covered by precomputed FA)
    cy_divs = [d for d in bundle.dividends if cy_start <= d.date <= cy_end]
    for div in cy_divs:
        if (div.broker, div.account_id) in skip_acct_keys:
            continue
        div_ttbr = ttbr_resolver.get_ttbr(div.currency, div.date, mode="exact_date")
        div_gross_inr = div.gross_amount * div_ttbr.rate
        matching = [
            lot for lot in active_lots
            if lot["broker"] == div.broker
            and lot["account_id"] == div.account_id
            and lot["ticker"] == div.ticker
            and _lot_qty_on_date(lot, div.date) > 1e-9
        ]
        if not matching:
            matching = [
                lot for lot in active_lots
                if lot["broker"] == div.broker
                and lot["ticker"] == div.ticker
                and _lot_qty_on_date(lot, div.date) > 1e-9
            ]
        if matching:
            tot_q = sum(_lot_qty_on_date(l, div.date) for l in matching)
            for l in matching:
                share = _lot_qty_on_date(l, div.date) / tot_q if tot_q > 0 else 0.0
                l["dividends_fx"] += div.gross_amount * share
                l["dividends_inr"] += div_gross_inr * share

    # Helper to get exact-date TTBR cached per (curr, date)
    ttbr_memo: Dict[Tuple[str, str], float] = {}

    def exact_ttbr(curr: str, d_str: str) -> float:
        k = (curr, d_str)
        if k not in ttbr_memo:
            ttbr_memo[k] = ttbr_resolver.get_ttbr(curr, d_str, mode="exact_date").rate
        return ttbr_memo[k]

    def price_on_or_fallback(lot: dict, d_str: str) -> float:
        p_hit = price_resolver.get_price_on_or_before(lot["ticker"], d_str, max_days=14)
        if p_hit:
            return p_hit[1]
        hint = close_hints.get((lot["broker"], lot["account_id"], lot["ticker"]), 0.0)
        if hint > 0:
            return hint
        return lot["unit_cost_fx"]

    # Compute lot-level valuation in INR
    lot_rows: List[Tuple[dict, ScheduleFARowA3]] = []
    # Also accumulate daily account portfolio values for Table A2 Peak & Closing
    acct_daily_equity_inr: Dict[Tuple[str, str], Dict[str, float]] = {}

    for lot in active_lots:
        curr = lot["currency"]
        acq_ttbr = exact_ttbr(curr, lot["acq_date"])
        initial_inr = lot["qty_initial"] * lot["unit_cost_fx"] * acq_ttbr

        # Determine active date range inside CY
        win_start = max(cy_start, lot["acq_date"])
        qty_closing = lot["qty_rem"]
        if qty_closing > 1e-9:
            win_end = eval_end
        else:
            sale_dates = [sd for sd, _, _ in lot["sales"] if cy_start <= sd <= cy_end]
            win_end = max(sale_dates) if sale_dates else win_start

        series = price_series_by_ticker.get(lot["ticker"], {})
        peak_val_inr = 0.0
        peak_date = win_start

        # Candidate dates: daily market series in [win_start, win_end] + boundary/sale dates
        cand_dates = [d for d in series.keys() if win_start <= d <= win_end]
        for extra_d in [win_start, win_end] + [sd for sd, _, _ in lot["sales"] if win_start <= sd <= win_end]:
            if extra_d not in cand_dates:
                cand_dates.append(extra_d)
        cand_dates.sort()

        acct_key = (lot["broker"], lot["account_id"])
        acct_day_map = acct_daily_equity_inr.setdefault(acct_key, {})

        for d_str in cand_dates:
            qty_d = _lot_qty_on_date(lot, d_str)
            if qty_d <= 1e-9:
                continue
            if d_str in series:
                p_high = float(series[d_str].get("high") or series[d_str]["close"])
                p_close = float(series[d_str]["close"])
            else:
                p_close = price_on_or_fallback(lot, d_str)
                p_high = p_close
            rate_d = exact_ttbr(curr, d_str)
            val_peak_d = qty_d * p_high * rate_d
            val_close_d = qty_d * p_close * rate_d
            acct_day_map[d_str] = acct_day_map.get(d_str, 0.0) + val_close_d
            if val_peak_d > peak_val_inr:
                peak_val_inr = val_peak_d
                peak_date = d_str

        # Ensure peak >= initial if acquired inside CY
        if lot["acq_date"] >= cy_start and initial_inr > peak_val_inr:
            peak_val_inr = initial_inr
            peak_date = lot["acq_date"]

        closing_inr = 0.0
        if qty_closing > 1e-9:
            close_p = price_on_or_fallback(lot, eval_end)
            closing_inr = qty_closing * close_p * exact_ttbr(curr, eval_end)
            acct_day_map[eval_end] = acct_day_map.get(eval_end, 0.0) + closing_inr * 0.0  # already counted if eval_end in cand_dates

        proceeds_inr = 0.0
        for sd, _, proc_fx in lot["sales"]:
            if cy_start <= sd <= cy_end:
                proceeds_inr += proc_fx * exact_ttbr(curr, sd)

        # Ensure peak >= closing & gross sale proceeds
        peak_val_inr = max(peak_val_inr, closing_inr, proceeds_inr)

        meta = lookup_entity_metadata(lot["ticker"], lot["company_name"], lot.get("isin", ""))
        row_a3 = ScheduleFARowA3(
            country_name=meta["country"],
            country_code=meta["country_code"],
            entity_name=clean_csv_text(meta["name"]),
            entity_address=clean_csv_text(meta["address"]),
            zip_code=clean_csv_text(meta["zip"]),
            nature_of_entity=meta["nature"],
            acquisition_date=lot["acq_date"],
            initial_value_inr=round(initial_inr, 2),
            peak_value_inr=round(peak_val_inr, 2),
            closing_balance_inr=round(closing_inr, 2),
            gross_amount_credited_inr=round(lot["dividends_inr"], 2),
            gross_proceeds_inr=round(proceeds_inr, 2),
            ticker=lot["ticker"],
            broker=lot["broker"],
            account_id=lot["account_id"],
            quantity_acquired=round(lot["qty_initial"], 6),
            quantity_closing=round(qty_closing, 6),
            peak_date=peak_date,
        )
        lot_rows.append((lot, row_a3))

    # Build Table A3 final output (lot-level or ticker-aggregated)
    rows_a3: List[ScheduleFARowA3] = []
    if granularity == "ticker":
        grouped: Dict[Tuple[str, str, str], List[Tuple[dict, ScheduleFARowA3]]] = {}
        for item in lot_rows:
            r = item[1]
            grouped.setdefault((r.broker, r.account_id, r.ticker), []).append(item)

        for (br, aid, tkr), items in sorted(grouped.items()):
            first_r = items[0][1]
            earliest_acq = min(r.acquisition_date for _, r in items)
            sum_init = sum(r.initial_value_inr for _, r in items)
            sum_close = sum(r.closing_balance_inr for _, r in items)
            sum_div = sum(r.gross_amount_credited_inr for _, r in items)
            sum_proc = sum(r.gross_proceeds_inr for _, r in items)
            sum_q_acq = sum(r.quantity_acquired for _, r in items)
            sum_q_cls = sum(r.quantity_closing for _, r in items)
            # True combined daily peak across all lots of this ticker
            series = price_series_by_ticker.get(tkr, {})
            all_d = sorted(set(series.keys()) | {earliest_acq, eval_end})
            peak_comb = 0.0
            peak_d_comb = earliest_acq
            for d_str in all_d:
                if not (cy_start <= d_str <= eval_end):
                    continue
                tot_q_d = sum(_lot_qty_on_date(l, d_str) for l, _ in items)
                if tot_q_d <= 1e-9:
                    continue
                p_d = float(series[d_str].get("high") or series[d_str]["close"]) if d_str in series else price_on_or_fallback(items[0][0], d_str)
                val_d = tot_q_d * p_d * exact_ttbr(items[0][0]["currency"], d_str)
                if val_d > peak_comb:
                    peak_comb = val_d
                    peak_d_comb = d_str
            peak_comb = max(peak_comb, sum_close, sum((r.peak_value_inr for _, r in items), 0.0) if not series else 0.0)

            rows_a3.append(
                ScheduleFARowA3(
                    country_name=first_r.country_name,
                    country_code=first_r.country_code,
                    entity_name=first_r.entity_name,
                    entity_address=first_r.entity_address,
                    zip_code=first_r.zip_code,
                    nature_of_entity=first_r.nature_of_entity,
                    acquisition_date=earliest_acq,
                    initial_value_inr=round(sum_init, 2),
                    peak_value_inr=round(peak_comb, 2),
                    closing_balance_inr=round(sum_close, 2),
                    gross_amount_credited_inr=round(sum_div, 2),
                    gross_proceeds_inr=round(sum_proc, 2),
                    ticker=tkr,
                    broker=br,
                    account_id=aid,
                    quantity_acquired=round(sum_q_acq, 6),
                    quantity_closing=round(sum_q_cls, 6),
                    peak_date=peak_d_comb,
                )
            )
    else:
        rows_a3 = [r for _, r in lot_rows]

    if use_precomputed:
        rows_a3.extend(bundle.precomputed_fa_a3)
        if all(r.closing_balance_inr == 0 for r in bundle.precomputed_fa_a3):
            warnings.append(
                f"INDmoney Schedule FA sheet (CY {cy_year}) reported Closing Balance = 0 across all {len(bundle.precomputed_fa_a3)} equity lots "
                "(expected if generated before Dec 31); re-download after Dec 31 or verify open positions before portal upload."
            )

    rows_a3.sort(key=lambda r: (r.broker, r.account_id, r.ticker, r.acquisition_date))

    # Build Table A2 (Foreign Custodial Accounts)
    rows_a2: List[ScheduleFARowA2] = []
    pre_a2_by_key = {}
    if use_precomputed:
        for r2 in bundle.precomputed_fa_a2:
            pre_a2_by_key[(r2.broker, r2.account_number)] = r2

    # Deduplicate accounts
    accts_by_key: Dict[Tuple[str, str], BrokerAccount] = {}
    for a in bundle.accounts:
        accts_by_key[(a.broker, a.account_id)] = a

    for (br, aid), acct in sorted(accts_by_key.items()):
        pre_r2 = pre_a2_by_key.get((br, aid))
        # Sum closing equity + cash for account
        eq_closing_inr = sum(
            r.closing_balance_inr for r in rows_a3 if r.broker == br and r.account_id == aid
        )
        cy_cash_pts = [
            c for c in bundle.cash_points
            if c.broker == br and c.account_id == aid and cy_start <= c.date <= cy_end
        ]
        cash_closing_inr = 0.0
        if cy_cash_pts:
            latest_cp = max(cy_cash_pts, key=lambda c: c.date)
            cash_closing_inr = max(0.0, latest_cp.balance) * exact_ttbr(latest_cp.currency, latest_cp.date)

        closing_acct_inr = pre_r2.closing_balance_inr if pre_r2 else round(eq_closing_inr + cash_closing_inr, 2)

        # Peak account balance across daily equity values + cash points
        day_map = acct_daily_equity_inr.get((br, aid), {})
        peak_acct_inr = pre_r2.peak_balance_inr if pre_r2 else closing_acct_inr
        peak_acct_date = eval_end
        if not pre_r2:
            for d_str, val in day_map.items():
                if val > peak_acct_inr:
                    peak_acct_inr = val
                    peak_acct_date = d_str
            for cp in cy_cash_pts:
                cp_inr = max(0.0, cp.balance) * exact_ttbr(cp.currency, cp.date)
                tot_cp = cp_inr if cp.label == "EquitySummaryTotal" else (cp_inr + day_map.get(cp.date, 0.0))
                if tot_cp > peak_acct_inr:
                    peak_acct_inr = tot_cp
                    peak_acct_date = cp.date

        # Credits during CY: Dividends (D) and Sale Proceeds (S)
        acct_div_inr = round(
            sum(d.gross_amount * exact_ttbr(d.currency, d.date) for d in cy_divs if d.broker == br and d.account_id == aid),
            2,
        )
        acct_sale_inr = round(
            sum(r.gross_proceeds_inr for r in rows_a3 if r.broker == br and r.account_id == aid),
            2,
        )
        if pre_r2 and acct_sale_inr == 0:
            # Also count proceeds from CY sales in trades for that account
            acct_sale_inr = round(
                sum(t.gross_amount * exact_ttbr(t.currency, t.date) for t in bundle.trades if t.broker == br and t.account_id == aid and t.trade_type in ("SELL", "SELL_TO_COVER") and cy_start <= t.date <= cy_end),
                2,
            )

        # Account opening date fallback
        acct_acq_dates = [r.acquisition_date for r in rows_a3 if r.broker == br and r.account_id == aid]
        open_date = (pre_r2.opening_date if pre_r2 else "") or acct.opening_date or (min(acct_acq_dates) if acct_acq_dates else cy_start)

        credits: List[Tuple[str, float]] = []
        if acct_div_inr > 0:
            credits.append(("D", acct_div_inr))
        if acct_sale_inr > 0:
            credits.append(("S", acct_sale_inr))
        if not credits:
            if pre_r2 and pre_r2.nature_of_amount != "N" and pre_r2.amount_paid_credited_inr > 0:
                credits.append((pre_r2.nature_of_amount, pre_r2.amount_paid_credited_inr))
            else:
                credits.append(("N", 0.0))

        for nature_code, amt_credited in credits:
            rows_a2.append(
                ScheduleFARowA2(
                    country_name=acct.country_name,
                    country_code=acct.country_code,
                    institution_name=clean_csv_text(acct.institution_name),
                    institution_address=clean_csv_text(acct.institution_address),
                    zip_code=clean_csv_text(acct.institution_zip),
                    account_number=clean_csv_text(acct.account_id),
                    status=acct.ownership_status,
                    opening_date=open_date,
                    peak_balance_inr=round(peak_acct_inr, 2),
                    closing_balance_inr=closing_acct_inr,
                    nature_of_amount=nature_code,
                    amount_paid_credited_inr=amt_credited,
                    broker=br,
                    peak_date=peak_acct_date,
                )
            )

    return rows_a2, rows_a3, warnings


def write_schedule_fa_a2_csv(rows: List[ScheduleFARowA2], path_str: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(TABLE_A2_CSV_HEADERS)
        for r in rows:
            w.writerow([
                clean_csv_text(r.country_name),
                r.country_code,
                clean_csv_text(r.institution_name),
                clean_csv_text(r.institution_address),
                clean_csv_text(r.zip_code),
                clean_csv_text(r.account_number),
                r.status,
                r.opening_date,
                str(int(round(r.peak_balance_inr))),
                str(int(round(r.closing_balance_inr))),
                r.nature_of_amount,
                str(int(round(r.amount_paid_credited_inr))),
            ])
    return path


def write_schedule_fa_a3_csv(rows: List[ScheduleFARowA3], path_str: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(TABLE_A3_CSV_HEADERS)
        for r in rows:
            w.writerow([
                clean_csv_text(r.country_name),
                r.country_code,
                clean_csv_text(r.entity_name),
                clean_csv_text(r.entity_address),
                clean_csv_text(r.zip_code),
                clean_csv_text(r.nature_of_entity),
                r.acquisition_date,
                str(int(round(r.initial_value_inr))),
                str(int(round(r.peak_value_inr))),
                str(int(round(r.closing_balance_inr))),
                str(int(round(r.gross_amount_credited_inr))),
                str(int(round(r.gross_proceeds_inr))),
            ])
    return path


def write_dividends_csv(dividends: List[DividendEvent], path_str: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "Pay Date",
            "Broker",
            "Account ID",
            "Ticker",
            "Company",
            "Currency",
            "Gross (FX)",
            "Withholding Tax (FX)",
            "Net (FX)",
            "Rule 115 Specified Date",
            "SBI TTBR Actual Date",
            "SBI TTBR Rate",
            "TTBR Source",
            "Gross Dividend (INR)",
            "WHT / FTC Eligible (INR)",
            "Net Dividend (INR)",
            "Advance Tax Quarter",
        ])
        for d in dividends:
            w.writerow([
                d.date,
                d.broker,
                d.account_id,
                d.ticker,
                clean_csv_text(d.company_name),
                d.currency,
                f"{d.gross_amount:.4f}",
                f"{d.withholding_tax:.4f}",
                f"{d.net_amount:.4f}",
                d.rule115_date,
                d.ttbr_actual_date,
                f"{d.ttbr_rate:.4f}" if d.ttbr_rate is not None else "",
                d.ttbr_source,
                f"{d.gross_inr:.2f}",
                f"{d.wht_inr:.2f}",
                f"{d.net_inr:.2f}",
                d.quarter_bucket,
            ])
    return path


def write_capital_gains_csv(gains: List[RealizedGain], path_str: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "Broker",
            "Account ID",
            "Ticker",
            "Buy Date",
            "Sell Date",
            "Holding Days",
            "Gain Type",
            "Quantity",
            "Currency",
            "Buy Cost (FX)",
            "Sell Proceeds (FX)",
            "Sell Fees (FX)",
            "Buy TTBR Date",
            "Buy TTBR",
            "Sell TTBR Date",
            "Sell TTBR",
            "Cost Basis (INR)",
            "Proceeds (INR)",
            "Fees (INR)",
            "Capital Gain (INR)",
            "Advance Tax Quarter",
            "Tax Note",
        ])
        for g in gains:
            w.writerow([
                g.broker,
                g.account_id,
                g.ticker,
                g.buy_date,
                g.sell_date,
                str(g.holding_days),
                g.gain_type,
                f"{g.quantity:.6f}",
                g.currency,
                f"{g.buy_cost_fx:.4f}",
                f"{g.sell_proceeds_fx:.4f}",
                f"{g.fees_fx:.4f}",
                g.buy_ttbr_date,
                f"{g.buy_ttbr:.4f}",
                g.sell_ttbr_date,
                f"{g.sell_ttbr:.4f}",
                f"{g.cost_inr:.2f}",
                f"{g.proceeds_inr:.2f}",
                f"{g.fees_inr:.2f}",
                f"{g.gain_inr:.2f}",
                g.quarter_bucket,
                g.tax_rate_note,
            ])
    return path


def _dtaa_info_for_country(country_code: str, income_head: str) -> Tuple[str, str]:
    """Return (DTAA article label, relief section) for a country code and income head."""
    if country_code == "2":
        if income_head == "OS":
            return "Article 10 (US-India DTAA)", "90"
        return "Article 13 (US-India DTAA)", "90"
    if country_code in ("44", "353", "1", "49", "31", "41", "65"):
        if income_head == "OS":
            return "Article 10 (DTAA Dividends)", "90"
        return "Article 13 (DTAA Capital Gains)", "90"
    return "DTAA / Sec 90-91 Verify", "90"


def compute_fsi_tr_form67(
    dividends: List[DividendEvent],
    gains: List[RealizedGain],
    tax_summary: TaxSummary,
    tin_number: str = "",
) -> Tuple[List[ScheduleFSIRow], List[ScheduleTRRow], List[Form67Row]]:
    """Compute multi-head Schedule FSI, reconciled Schedule TR, and Form 67 summary."""
    tin = (tin_number or "").strip() or "NA"

    # Group dividends by portal country code
    div_by_country: Dict[str, dict] = {}
    for d in dividends:
        meta = lookup_entity_metadata(d.ticker, d.company_name, d.isin)
        cc = meta["country_code"]
        bucket = div_by_country.setdefault(
            cc,
            {
                "country_name": meta["country"],
                "gross_inr": 0.0,
                "wht_inr": 0.0,
            },
        )
        bucket["gross_inr"] += d.gross_inr
        bucket["wht_inr"] += d.wht_inr

    # Group capital gains by portal country code (track STCG and LTCG separately)
    cg_by_country: Dict[str, dict] = {}
    for g in gains:
        meta = lookup_entity_metadata(g.ticker, g.company_name, "")
        cc = meta["country_code"]
        bucket = cg_by_country.setdefault(
            cc,
            {
                "country_name": meta["country"],
                "stcg_inr": 0.0,
                "ltcg_inr": 0.0,
            },
        )
        if g.gain_type == "STCG":
            bucket["stcg_inr"] += g.gain_inr
        else:
            bucket["ltcg_inr"] += g.gain_inr

    fsi_rows: List[ScheduleFSIRow] = []
    form67_rows: List[Form67Row] = []

    tot_div_gross = sum(b["gross_inr"] for b in div_by_country.values())
    tot_div_tax = tax_summary.indian_tax_on_dividends_inr
    tot_cg_tax = tax_summary.indian_tax_on_cg_inr
    eff_taxable_cg_total = tax_summary.taxable_stcg_inr + tax_summary.taxable_ltcg_inr

    # If tax_summary came from a legacy call without indian_tax_on_dividends_inr populated, compute safely
    if tot_div_gross > 0 and tot_div_tax == 0.0 and tax_summary.incremental_foreign_tax_inr > 0:
        if tax_summary.marginal_slab_pct is not None and tax_summary.base_other_income_inr == 0.0:
            s_norm = max(0.0, tax_summary.surcharge_pct) / 100.0
            eff_rate = (tax_summary.marginal_slab_pct / 100.0) * (1.0 + s_norm) * 1.04
            tot_div_tax = round(tot_div_gross * eff_rate, 2)
        else:
            avg_r = (
                tax_summary.gross_total_tax_inr / tax_summary.total_taxable_income_inr
                if tax_summary.total_taxable_income_inr > 0
                else 0.0
            )
            tot_div_tax = round(tot_div_gross * avg_r, 2)
        tot_cg_tax = round(max(0.0, tax_summary.incremental_foreign_tax_inr - tot_div_tax), 2)

    all_countries = sorted(set(div_by_country.keys()) | set(cg_by_country.keys()))
    if not all_countries:
        return [], [], []

    # Pre-compute per-country net taxable CG after intra-year STCL-against-LTCG set-off
    cg_net_by_country: Dict[str, Tuple[float, float]] = {}
    positive_cg_weights: Dict[str, float] = {}
    for cc in all_countries:
        if cc not in cg_by_country:
            continue
        st = cg_by_country[cc]["stcg_inr"]
        lt = cg_by_country[cc]["ltcg_inr"]
        if st < 0 and lt > 0:
            off = min(-st, lt)
            st += off
            lt -= off
        pos_sum = max(0.0, st) + max(0.0, lt)
        cg_net_by_country[cc] = (round(max(0.0, st), 2), round(max(0.0, lt), 2))
        positive_cg_weights[cc] = pos_sum
    sum_pos_cg = sum(positive_cg_weights.values())

    for cc in all_countries:
        # Capital Gains row
        if cc in cg_by_country:
            cname = cg_by_country[cc]["country_name"]
            st_raw = cg_by_country[cc]["stcg_inr"]
            lt_raw = cg_by_country[cc]["ltcg_inr"]
            net_cg = round(st_raw + lt_raw, 2)
            # Use total taxable CG share if positive; show 0 for net loss (report loss separately)
            if len(cg_by_country) == 1:
                report_cg = round(eff_taxable_cg_total, 2)
                cg_tax_inr = round(tot_cg_tax, 2)
            else:
                weight = (positive_cg_weights.get(cc, 0.0) / sum_pos_cg) if sum_pos_cg > 0 else 0.0
                report_cg = round(eff_taxable_cg_total * weight, 2)
                cg_tax_inr = round(tot_cg_tax * weight, 2)

            dtaa_art, rel_sec = _dtaa_info_for_country(cc, "CG")
            note = (
                f"STCG={st_raw:,.2f} LTCG={lt_raw:,.2f} (after intra-year set-off: {report_cg:,.2f}); "
                "US does not tax capital gains of Indian R&OR residents."
            )
            if net_cg < 0:
                note = f"Net capital loss {net_cg:,.2f} INR; eligible for 8-year carry-forward (not taxed)."
            if report_cg > 0 or net_cg != 0:
                fsi_rows.append(
                    ScheduleFSIRow(
                        country_name=clean_csv_text(cname),
                        country_code=cc,
                        tin_number=clean_csv_text(tin),
                        income_head="Capital Gains",
                        head_code="CG",
                        income_inr=report_cg,
                        tax_paid_outside_india_inr=0.0,
                        tax_payable_in_india_inr=cg_tax_inr,
                        tax_relief_available_inr=0.0,
                        dtaa_article=dtaa_art,
                        relief_section=rel_sec,
                        note=clean_csv_text(note),
                    )
                )
                eff_ind_pct = round((cg_tax_inr / report_cg) * 100.0, 2) if report_cg > 0 else 0.0
                form67_rows.append(
                    Form67Row(
                        country_name=clean_csv_text(cname),
                        country_code=cc,
                        nature_of_income="Capital Gains (Foreign Equities)",
                        dtaa_article=dtaa_art,
                        income_inr=report_cg,
                        foreign_tax_paid_inr=0.0,
                        indian_tax_attributable_inr=cg_tax_inr,
                        effective_indian_rate_pct=eff_ind_pct,
                        foreign_tax_rate_pct=0.0,
                        ftc_claimed_inr=0.0,
                        relief_section=rel_sec,
                        note="No FTC required (foreign tax paid = 0); exclude from Form 67.",
                    )
                )

        # Other Sources (Dividends) row
        if cc in div_by_country:
            b = div_by_country[cc]
            gross_d = round(b["gross_inr"], 2)
            wht_d = round(b["wht_inr"], 2)
            if gross_d <= 0 and wht_d <= 0:
                continue
            share = (gross_d / tot_div_gross) if tot_div_gross > 0 else 0.0
            ind_tax_d = round(tot_div_tax * share, 2)
            ftc_d = round(min(wht_d, ind_tax_d), 2)
            dtaa_art, rel_sec = _dtaa_info_for_country(cc, "OS")
            fsi_rows.append(
                ScheduleFSIRow(
                    country_name=clean_csv_text(b["country_name"]),
                    country_code=cc,
                    tin_number=clean_csv_text(tin),
                    income_head="Other Sources",
                    head_code="OS",
                    income_inr=gross_d,
                    tax_paid_outside_india_inr=wht_d,
                    tax_payable_in_india_inr=ind_tax_d,
                    tax_relief_available_inr=ftc_d,
                    dtaa_article=dtaa_art if wht_d > 0 else "",
                    relief_section=rel_sec,
                    note="Foreign equity dividends (Rule 115 SBI TTBR)",
                )
            )
            eff_ind_pct = round((ind_tax_d / gross_d) * 100.0, 2) if gross_d > 0 else 0.0
            for_pct = round((wht_d / gross_d) * 100.0, 2) if gross_d > 0 else 0.0
            form67_rows.append(
                Form67Row(
                    country_name=clean_csv_text(b["country_name"]),
                    country_code=cc,
                    nature_of_income="Dividends (Other Sources)",
                    dtaa_article=dtaa_art if wht_d > 0 else "",
                    income_inr=gross_d,
                    foreign_tax_paid_inr=wht_d,
                    indian_tax_attributable_inr=ind_tax_d,
                    effective_indian_rate_pct=eff_ind_pct,
                    foreign_tax_rate_pct=for_pct,
                    ftc_claimed_inr=ftc_d,
                    relief_section=rel_sec,
                    note="Include in Form 67 before filing ITR to claim FTC." if ftc_d > 0 else "",
                )
            )

    # Reconcile Schedule TR strictly to Schedule FSI by country
    tr_by_country: Dict[str, ScheduleTRRow] = {}
    for row in fsi_rows:
        tr = tr_by_country.get(row.country_code)
        if not tr:
            tr = ScheduleTRRow(
                country_name=row.country_name,
                country_code=row.country_code,
                tin_number=row.tin_number,
                tax_paid_outside_india_inr=0.0,
                tax_relief_available_inr=0.0,
                relief_section=row.relief_section or "90",
                tax_relief_sec90_inr=0.0,
                tax_relief_sec91_inr=0.0,
                is_refunded="N",
            )
            tr_by_country[row.country_code] = tr
        tr.tax_paid_outside_india_inr = round(tr.tax_paid_outside_india_inr + row.tax_paid_outside_india_inr, 2)
        tr.tax_relief_available_inr = round(tr.tax_relief_available_inr + row.tax_relief_available_inr, 2)
        if tr.relief_section == "91":
            tr.tax_relief_sec91_inr = tr.tax_relief_available_inr
        else:
            tr.tax_relief_sec90_inr = tr.tax_relief_available_inr

    tr_rows = [tr_by_country[k] for k in sorted(tr_by_country.keys()) if tr_by_country[k].tax_paid_outside_india_inr > 0 or tr_by_country[k].tax_relief_available_inr > 0]
    return fsi_rows, tr_rows, form67_rows


def write_schedule_fsi_csv(rows: List[ScheduleFSIRow], path_str: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(SCHEDULE_FSI_CSV_HEADERS)
        for r in rows:
            w.writerow([
                clean_csv_text(r.country_name),
                r.country_code,
                clean_csv_text(r.tin_number),
                r.income_head,
                str(int(round(r.income_inr))),
                str(int(round(r.tax_paid_outside_india_inr))),
                str(int(round(r.tax_payable_in_india_inr))),
                str(int(round(r.tax_relief_available_inr))),
                clean_csv_text(r.dtaa_article),
                r.relief_section,
            ])
    return path


def write_schedule_fsi_md(rows: List[ScheduleFSIRow], path_str: str, fy: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Schedule FSI — Income from Outside India and Tax Relief (FY {fy})",
        "",
        "Portal entry values (rounded to nearest rupee; verify TIN before submitting):",
        "",
    ]
    if rows:
        lines.extend([
            "| Country | Code | TIN | Head | Income (INR) | Tax Paid Outside India | Tax Payable in India | Relief Available | DTAA Article | Sec |",
            "|---|---|---|---|---:|---:|---:|---:|---|---|",
        ])
        for r in rows:
            lines.append(
                f"| {r.country_name} | {r.country_code} | {r.tin_number} | {r.income_head} | "
                f"{int(round(r.income_inr)):,} | {int(round(r.tax_paid_outside_india_inr)):,} | "
                f"{int(round(r.tax_payable_in_india_inr)):,} | {int(round(r.tax_relief_available_inr)):,} | "
                f"{r.dtaa_article} | {r.relief_section} |"
            )
        lines.extend(["", "### Notes"])
        for r in rows:
            if r.note:
                lines.append(f"- **{r.country_name} — {r.income_head}:** {r.note}")
    else:
        lines.append("_No foreign income found for this Financial Year._")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_schedule_tr_csv(rows: List[ScheduleTRRow], path_str: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(SCHEDULE_TR_CSV_HEADERS)
        for r in rows:
            w.writerow([
                clean_csv_text(r.country_name),
                r.country_code,
                clean_csv_text(r.tin_number),
                str(int(round(r.tax_paid_outside_india_inr))),
                str(int(round(r.tax_relief_available_inr))),
                r.relief_section,
                str(int(round(r.tax_relief_sec90_inr))),
                str(int(round(r.tax_relief_sec91_inr))),
                r.is_refunded,
            ])
    return path


def write_schedule_tr_md(rows: List[ScheduleTRRow], path_str: str, fy: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Schedule TR — Summary of Tax Relief Claimed Outside India (FY {fy})",
        "",
    ]
    if rows:
        lines.extend([
            "| Country | Code | TIN | Tax Paid Outside India | Relief Claimed | Sec | Sec 90/90A | Sec 91 | Refunded? |",
            "|---|---|---|---:|---:|---|---:|---:|---|",
        ])
        for r in rows:
            lines.append(
                f"| {r.country_name} | {r.country_code} | {r.tin_number} | "
                f"{int(round(r.tax_paid_outside_india_inr)):,} | {int(round(r.tax_relief_available_inr)):,} | "
                f"{r.relief_section} | {int(round(r.tax_relief_sec90_inr)):,} | {int(round(r.tax_relief_sec91_inr)):,} | "
                f"{r.is_refunded} |"
            )
    else:
        lines.append("_No foreign tax relief claimed (foreign tax paid outside India = 0)._")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_form67_csv(rows: List[Form67Row], path_str: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(FORM_67_CSV_HEADERS)
        for r in rows:
            w.writerow([
                clean_csv_text(r.country_name),
                r.country_code,
                clean_csv_text(r.nature_of_income),
                clean_csv_text(r.dtaa_article),
                f"{r.income_inr:.2f}",
                f"{r.foreign_tax_paid_inr:.2f}",
                f"{r.indian_tax_attributable_inr:.2f}",
                f"{r.effective_indian_rate_pct:.2f}",
                f"{r.foreign_tax_rate_pct:.2f}",
                f"{r.ftc_claimed_inr:.2f}",
                r.relief_section,
                clean_csv_text(r.note),
            ])
    return path


def write_form67_md(rows: List[Form67Row], path_str: str, fy: str) -> Path:
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Form 67 Summary — Foreign Tax Credit Statement (FY {fy})",
        "",
        "File **Form 67** on `incometax.gov.in` (**e-File -> Income Tax Forms -> Form 67**) **before** filing your ITR to claim Foreign Tax Credit under Rule 128.",
        "",
    ]
    claimable = [r for r in rows if r.foreign_tax_paid_inr > 0]
    if claimable:
        lines.extend([
            "| Country | Nature of Income | DTAA Article | Foreign Income (INR) | Foreign Tax Paid (INR) | Indian Tax Attributable (INR) | Eff. Indian Rate | Foreign Rate | FTC Claimed (INR) |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|",
        ])
        for r in claimable:
            lines.append(
                f"| {r.country_name} | {r.nature_of_income} | {r.dtaa_article} | "
                f"{r.income_inr:,.2f} | {r.foreign_tax_paid_inr:,.2f} | {r.indian_tax_attributable_inr:,.2f} | "
                f"{r.effective_indian_rate_pct:.2f}% | {r.foreign_tax_rate_pct:.2f}% | {r.ftc_claimed_inr:,.2f} |"
            )
    else:
        lines.append("_No foreign tax withheld in this Financial Year — Form 67 is not required._")
    non_ftc = [r for r in rows if r.foreign_tax_paid_inr == 0]
    if non_ftc:
        lines.extend(["", "### Foreign Heads With Zero Foreign Tax Paid (Do Not Add to Form 67)"])
        for r in non_ftc:
            lines.append(f"- **{r.country_name} — {r.nature_of_income}:** ₹{r.income_inr:,.2f} ({r.note})")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def validate_itr_bundle(
    rows_a2: List[ScheduleFARowA2],
    rows_a3: List[ScheduleFARowA3],
    fsi_rows: List[ScheduleFSIRow],
    tr_rows: List[ScheduleTRRow],
    tin_number: str = "",
    cy: Optional[int] = None,
    as_of_date: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """Run portal pre-flight validation checks. Returns list of (level, message)."""
    findings: List[Tuple[str, str]] = []
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")

    for i, r in enumerate(rows_a2, 1):
        if not str(r.country_code).isdigit():
            findings.append(("ERROR", f"Table A2 row {i} ({r.account_number}): CountryCode '{r.country_code}' must be numeric portal code (e.g. 2 for USA)."))
        if not date_re.match(r.opening_date or ""):
            findings.append(("ERROR", f"Table A2 row {i} ({r.account_number}): Opening date '{r.opening_date}' must be YYYY-MM-DD."))
        if any("," in str(v) for v in (r.country_name, r.institution_name, r.institution_address, r.zip_code, r.account_number)):
            findings.append(("ERROR", f"Table A2 row {i} ({r.account_number}): Embedded comma found in CSV text field."))
        if r.peak_balance_inr < r.closing_balance_inr:
            findings.append(("WARNING", f"Table A2 row {i} ({r.account_number}): Peak balance ({r.peak_balance_inr:,.0f}) is below closing balance ({r.closing_balance_inr:,.0f})."))
        if r.status not in ("OWNER", "BENEFICIAL_OWNER", "BENIFICIARY"):
            findings.append(("ERROR", f"Table A2 row {i} ({r.account_number}): Invalid status '{r.status}'."))

    unknown_addr_tickers = []
    for i, r in enumerate(rows_a3, 1):
        if not str(r.country_code).isdigit():
            findings.append(("ERROR", f"Table A3 row {i} ({r.ticker}): CountryCode '{r.country_code}' must be numeric portal code."))
        if not date_re.match(r.acquisition_date or ""):
            findings.append(("ERROR", f"Table A3 row {i} ({r.ticker}): Acquisition date '{r.acquisition_date}' must be YYYY-MM-DD."))
        if any("," in str(v) for v in (r.country_name, r.entity_name, r.entity_address, r.zip_code, r.nature_of_entity)):
            findings.append(("ERROR", f"Table A3 row {i} ({r.ticker}): Embedded comma found in CSV text field."))
        if r.peak_value_inr + 1 < r.closing_balance_inr:
            findings.append(("WARNING", f"Table A3 row {i} ({r.ticker}): Peak value ({r.peak_value_inr:,.0f}) is below closing balance ({r.closing_balance_inr:,.0f})."))
        if r.peak_value_inr + 1 < r.gross_proceeds_inr:
            findings.append(("WARNING", f"Table A3 row {i} ({r.ticker}): Peak value ({r.peak_value_inr:,.0f}) is below gross sale proceeds ({r.gross_proceeds_inr:,.0f})."))
        if "Address Verify" in (r.entity_address or ""):
            unknown_addr_tickers.append(r.ticker)

    if unknown_addr_tickers:
        uniq = ", ".join(sorted(set(unknown_addr_tickers)))
        findings.append(("WARNING", f"Table A3 uses placeholder address for ticker(s): {uniq}. Verify entity address/ZIP before portal upload."))

    if (fsi_rows or tr_rows) and not (tin_number or "").strip():
        findings.append(("WARNING", "Missing --tin (US TIN or Indian Passport No.): Schedule FSI/TR JSON currently uses 'NA'. Pass --tin <VALUE> before uploading."))

    # Reconcile Schedule TR against Schedule FSI
    fsi_wht = round(sum(r.tax_paid_outside_india_inr for r in fsi_rows), 2)
    fsi_rel = round(sum(r.tax_relief_available_inr for r in fsi_rows), 2)
    tr_wht = round(sum(r.tax_paid_outside_india_inr for r in tr_rows), 2)
    tr_rel = round(sum(r.tax_relief_available_inr for r in tr_rows), 2)
    if abs(fsi_wht - tr_wht) > 1.0 or abs(fsi_rel - tr_rel) > 1.0:
        findings.append(("ERROR", f"Schedule TR mismatch vs Schedule FSI (FSI WHT={fsi_wht}, TR WHT={tr_wht}; FSI Relief={fsi_rel}, TR Relief={tr_rel})."))

    if cy and as_of_date and as_of_date < f"{cy}-12-31":
        findings.append(("WARNING", f"Schedule FA CY {cy} was generated as of {as_of_date} (before Dec 31, {cy}). Re-download final statements after Dec 31 for official filing."))

    return findings


def build_schedule_fa_json_payload(
    rows_a2: List[ScheduleFARowA2],
    rows_a3: List[ScheduleFARowA3],
    tax_summary: Optional[TaxSummary] = None,
    tin_number: str = "",
    fsi_rows: Optional[List[ScheduleFSIRow]] = None,
    tr_rows: Optional[List[ScheduleTRRow]] = None,
    form67_rows: Optional[List[Form67Row]] = None,
) -> dict:
    """Build CBDT ITR-2/ITR-3 compatible JSON payload for ScheduleFA, ScheduleFSI, ScheduleTR, ScheduleOS, and ScheduleCG summary."""
    a2_list = []
    for r in rows_a2:
        a2_list.append({
            "CountryCode": r.country_code,
            "CountryName": clean_csv_text(r.country_name),
            "NameFinInst": clean_csv_text(r.institution_name),
            "AddOfFinInst": clean_csv_text(r.institution_address),
            "ZipCode": clean_csv_text(r.zip_code),
            "AccNum": clean_csv_text(r.account_number),
            "Status": r.status,
            "AccOpeningDate": r.opening_date,
            "PeakBalanceDuringPeriod": int(round(r.peak_balance_inr)),
            "ClosingBalance": int(round(r.closing_balance_inr)),
            "NatureOfAmount": r.nature_of_amount,
            "GrossAmtPaidCredited": int(round(r.amount_paid_credited_inr)),
        })

    a3_list = []
    for r in rows_a3:
        a3_list.append({
            "CountryCode": r.country_code,
            "CountryName": clean_csv_text(r.country_name),
            "NameOfEntity": clean_csv_text(r.entity_name),
            "AddressOfEntity": clean_csv_text(r.entity_address),
            "ZipCode": clean_csv_text(r.zip_code),
            "NatureOfEntity": clean_csv_text(r.nature_of_entity),
            "DateOfAcq": r.acquisition_date,
            "InitialValue": int(round(r.initial_value_inr)),
            "TotalInvestmentAtCost": int(round(r.initial_value_inr)),
            "PeakValueDuringPeriod": int(round(r.peak_value_inr)),
            "ClosingBalance": int(round(r.closing_balance_inr)),
            "TotGrossAmtPaidCredited": int(round(r.gross_amount_credited_inr)),
            "GrossProceeds": int(round(r.gross_proceeds_inr)),
        })

    payload: dict = {
        "ScheduleFA": {
            "DtlsForeignCustodialAcc": a2_list,
            "DtlsForeignEquityDebtInterest": a3_list,
        }
    }

    if tax_summary is not None:
        div_inc = int(round(tax_summary.dividend_gross_inr))
        wht_inr = int(round(tax_summary.dividend_wht_inr))
        ftc_inr = int(round(tax_summary.ftc_allowed_inr))
        q = tax_summary.dividend_by_quarter
        payload["ScheduleOS_DividendInc"] = {
            "OthSrcNatureDesc": "IFD",
            "OthSrcOthAmount": div_inc,
            "DividendInc": {
                "DateRange": {
                    "Upto15Of6": int(round(q.get("Upto15Jun", 0.0))),
                    "Upto15Of9": int(round(q.get("16JunTo15Sep", 0.0))),
                    "Up16Of9To15Of12": int(round(q.get("16SepTo15Dec", 0.0))),
                    "Up16Of12To15Of3": int(round(q.get("16DecTo15Mar", 0.0))),
                    "Up16Of3To31Of3": int(round(q.get("16MarTo31Mar", 0.0))),
                }
            },
        }
        payload["ScheduleCG_Summary"] = {
            "ShortTermCapGainForeignEq": int(round(tax_summary.taxable_stcg_inr)),
            "LongTermCapGainForeignEq": int(round(tax_summary.taxable_ltcg_inr)),
            "RawSTCG": int(round(tax_summary.stcg_inr)),
            "RawLTCG": int(round(tax_summary.ltcg_inr)),
            "TaxableTotalCG": int(round(tax_summary.taxable_stcg_inr + tax_summary.taxable_ltcg_inr)),
        }

        if fsi_rows is not None:
            fsi_by_country: Dict[str, dict] = {}
            for r in fsi_rows:
                entry = fsi_by_country.setdefault(
                    r.country_code,
                    {
                        "CountryCode": r.country_code,
                        "TaxIdentificationNo": r.tin_number or "NA",
                        "IncFromSal": 0,
                        "IncFromHP": 0,
                        "IncFromCG": 0,
                        "IncFromOS": 0,
                        "TaxPaidOutsideIndia": 0,
                        "TaxPayableInIndia": 0,
                        "TaxReliefAvailable": 0,
                        "RelevantArticleOfDTAA": "",
                    },
                )
                if r.head_code == "CG":
                    entry["IncFromCG"] += int(round(r.income_inr))
                elif r.head_code == "OS":
                    entry["IncFromOS"] += int(round(r.income_inr))
                entry["TaxPaidOutsideIndia"] += int(round(r.tax_paid_outside_india_inr))
                entry["TaxPayableInIndia"] += int(round(r.tax_payable_in_india_inr))
                entry["TaxReliefAvailable"] += int(round(r.tax_relief_available_inr))
                if r.dtaa_article and (r.tax_paid_outside_india_inr > 0 or not entry["RelevantArticleOfDTAA"]):
                    entry["RelevantArticleOfDTAA"] = r.dtaa_article
            payload["ScheduleFSI"] = {"ScheduleFSIDtls": list(fsi_by_country.values())}
            payload["ScheduleFSI_HeadWise"] = [
                {
                    "CountryCode": r.country_code,
                    "CountryName": r.country_name,
                    "TaxIdentificationNo": r.tin_number,
                    "IncomeHead": r.income_head,
                    "HeadCode": r.head_code,
                    "IncomeINR": int(round(r.income_inr)),
                    "TaxPaidOutsideIndia": int(round(r.tax_paid_outside_india_inr)),
                    "TaxPayableInIndia": int(round(r.tax_payable_in_india_inr)),
                    "TaxReliefAvailable": int(round(r.tax_relief_available_inr)),
                    "RelevantArticleOfDTAA": r.dtaa_article,
                    "ReliefSection": r.relief_section,
                }
                for r in fsi_rows
            ]
        else:
            ind_div_tax = int(round(tax_summary.indian_tax_on_dividends_inr or tax_summary.incremental_foreign_tax_inr))
            ind_cg_tax = int(round(tax_summary.indian_tax_on_cg_inr))
            cg_inc = int(round(tax_summary.taxable_stcg_inr + tax_summary.taxable_ltcg_inr))
            payload["ScheduleFSI"] = {
                "ScheduleFSIDtls": [
                    {
                        "CountryCode": "2",
                        "TaxIdentificationNo": tin_number or "NA",
                        "IncFromSal": 0,
                        "IncFromHP": 0,
                        "IncFromCG": cg_inc,
                        "IncFromOS": div_inc,
                        "TaxPaidOutsideIndia": wht_inr,
                        "TaxPayableInIndia": ind_div_tax + ind_cg_tax,
                        "TaxReliefAvailable": ftc_inr,
                        "RelevantArticleOfDTAA": "Article 10 (US-India DTAA)" if wht_inr > 0 else ("Article 13 (US-India DTAA)" if cg_inc > 0 else ""),
                    }
                ]
            }

        if tr_rows is not None:
            tot_paid = sum(int(round(r.tax_paid_outside_india_inr)) for r in tr_rows)
            tot_rel = sum(int(round(r.tax_relief_available_inr)) for r in tr_rows)
            tot_sec90 = sum(int(round(r.tax_relief_sec90_inr)) for r in tr_rows)
            tot_sec91 = sum(int(round(r.tax_relief_sec91_inr)) for r in tr_rows)
            payload["ScheduleTR"] = {
                "ScheduleTRDtls": [
                    {
                        "CountryCode": r.country_code,
                        "TaxIdentificationNo": r.tin_number or "NA",
                        "TaxPaidOutsideIndia": int(round(r.tax_paid_outside_india_inr)),
                        "TaxReliefAvailable": int(round(r.tax_relief_available_inr)),
                        "TaxReliefClaimedSec": r.relief_section,
                        "TaxReliefSec90": int(round(r.tax_relief_sec90_inr)),
                        "TaxReliefSec91": int(round(r.tax_relief_sec91_inr)),
                        "IsRefunded": r.is_refunded,
                    }
                    for r in tr_rows
                ],
                "TotalTaxPaidOutsideIndia": tot_paid,
                "TotalTaxReliefAvailable": tot_rel,
                "TotalTaxReliefAvailableSec90": tot_sec90,
                "TotalTaxReliefAvailableSec91": tot_sec91,
            }
        else:
            payload["ScheduleTR"] = {
                "ScheduleTRDtls": [
                    {
                        "CountryCode": "2",
                        "TaxIdentificationNo": tin_number or "NA",
                        "TaxPaidOutsideIndia": wht_inr,
                        "TaxReliefAvailable": ftc_inr,
                        "TaxReliefClaimedSec": "90",
                        "TaxReliefSec90": ftc_inr,
                        "TaxReliefSec91": 0,
                        "IsRefunded": "N",
                    }
                ],
                "TotalTaxPaidOutsideIndia": wht_inr,
                "TotalTaxReliefAvailable": ftc_inr,
                "TotalTaxReliefAvailableSec90": ftc_inr,
                "TotalTaxReliefAvailableSec91": 0,
            }

        if form67_rows is not None:
            payload["Form67Summary"] = [
                {
                    "CountryCode": r.country_code,
                    "CountryName": r.country_name,
                    "NatureOfIncome": r.nature_of_income,
                    "DTAAArticle": r.dtaa_article,
                    "IncomeINR": round(r.income_inr, 2),
                    "ForeignTaxPaidINR": round(r.foreign_tax_paid_inr, 2),
                    "IndianTaxAttributableINR": round(r.indian_tax_attributable_inr, 2),
                    "EffectiveIndianRatePct": r.effective_indian_rate_pct,
                    "ForeignTaxRatePct": r.foreign_tax_rate_pct,
                    "FTCClaimedINR": round(r.ftc_claimed_inr, 2),
                    "ReliefSection": r.relief_section,
                }
                for r in form67_rows
                if r.foreign_tax_paid_inr > 0
            ]

    return payload


def patch_itr_json(
    base_itr_path: str,
    fa_payload: dict,
    out_path: str,
    include_os_dividends: bool = False,
    include_fsi_tr: bool = True,
) -> Path:
    """Merge generated ScheduleFA (and optionally ScheduleFSI/TR/OS) into an official ITR-2/ITR-3 JSON."""
    src = Path(base_itr_path)
    if not src.exists():
        raise FileNotFoundError(f"Base ITR JSON not found: {src}")

    data = json.loads(src.read_text(encoding="utf-8"))
    itr_root = data.get("ITR", data)
    form_key = None
    for candidate in ("ITR2", "ITR3", "ITR1"):
        if candidate in itr_root and isinstance(itr_root[candidate], dict):
            form_key = candidate
            break
    if not form_key:
        raise ValueError("Could not find ITR2 or ITR3 root object inside base ITR JSON.")

    form = itr_root[form_key]

    # Patch ScheduleFA
    sched_fa = form.setdefault("ScheduleFA", {})
    new_fa = fa_payload.get("ScheduleFA", {})
    if "DtlsForeignCustodialAcc" in new_fa:
        sched_fa["DtlsForeignCustodialAcc"] = new_fa["DtlsForeignCustodialAcc"]
    if "DtlsForeignEquityDebtInterest" in new_fa:
        sched_fa["DtlsForeignEquityDebtInterest"] = new_fa["DtlsForeignEquityDebtInterest"]

    # Patch ScheduleFSI & ScheduleTR if present in payload
    if include_fsi_tr:
        if "ScheduleFSI" in fa_payload:
            form["ScheduleFSI"] = fa_payload["ScheduleFSI"]
        if "ScheduleTR" in fa_payload:
            form["ScheduleTR"] = fa_payload["ScheduleTR"]

    # Patch ScheduleOS dividend breakup if requested, preserving existing schema DateRange keys
    if include_os_dividends and "ScheduleOS_DividendInc" in fa_payload:
        sched_os = form.setdefault("ScheduleOS", {})
        new_div = dict(fa_payload["ScheduleOS_DividendInc"]["DividendInc"])
        existing_dr = (sched_os.get("DividendInc") or {}).get("DateRange") or {}
        if existing_dr and "Up16Of6To15Of9" in existing_dr and "Upto15Of9" in new_div.get("DateRange", {}):
            dr = dict(new_div["DateRange"])
            dr["Up16Of6To15Of9"] = dr.pop("Upto15Of9")
            new_div["DateRange"] = dr
        sched_os["DividendInc"] = new_div

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    # Create safety backup if overwriting source
    if out.resolve() == src.resolve():
        bak = src.with_suffix(".bak.json")
        bak.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    out.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return out
