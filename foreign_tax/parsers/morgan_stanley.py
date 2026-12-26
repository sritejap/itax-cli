"""Parser for Morgan Stanley (StockPlan Connect / Shareworks / E*TRADE / Wealth Management) CSV, ZIP, XLSX, and PDF."""

import csv
import io
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from ..models import (
    BrokerAccount,
    DividendEvent,
    HoldingSnapshot,
    StatementBundle,
    TradeEvent,
)
from ..readers.pdf_reader import extract_pdf_text
from ..readers.xlsx_reader import read_xlsx_sheets
from .ibkr import _match_wht_to_dividends
from .utils import (
    BROKER_DEFAULTS,
    clean_csv_text,
    extract_isin_from_description,
    extract_ticker_from_description,
    find_table_header,
    parse_number,
    pick_col,
    resolve_ticker_from_company,
    safe_date,
)


SKIP_SHAREWORKS_FILES = (
    "award summary",
    "future vesting",
    "full vesting schedule",
    "employee id",
    "quote history",
)


def _make_ms_account(account_id: str, variant: str = "MORGAN_STANLEY") -> BrokerAccount:
    key = "ETRADE" if variant == "ETRADE" else "MORGAN_STANLEY"
    d = BROKER_DEFAULTS[key]
    return BrokerAccount(
        broker="MORGAN_STANLEY",
        account_id=account_id or ("ETRADE_ACCOUNT" if variant == "ETRADE" else "MS_STOCKPLAN"),
        institution_name=d["institution_name"],
        institution_address=d["institution_address"],
        institution_zip=d["institution_zip"],
        country_name=d["country_name"],
        country_code=d["country_code"],
        ownership_status="OWNER",
        base_currency="USD",
    )


def _extract_account_id_from_rows(rows: List[List[str]]) -> str:
    for row in rows[:15]:
        joined = " ".join(row)
        m = re.search(r"(?:Account|Employee)\s*(?:Number|No\.?|ID)?\s*[:#-]?\s*([A-Z0-9\-]{4,20})", joined, re.IGNORECASE)
        if m:
            return m.group(1)
    return ""


def _extract_default_ticker_from_rows(rows: List[List[str]]) -> str:
    for row in rows[:12]:
        joined = " ".join(row)
        m = re.search(r"(?:Ticker|Symbol|Company)\s*[:\-]\s*([A-Z]{1,6}(?:\.[A-Z])?)\b", joined)
        if m:
            return m.group(1)
        resolved = resolve_ticker_from_company(joined)
        if resolved:
            return resolved
    return ""


def _parse_rows_table(
    rows: List[List[str]],
    source_name: str,
    bundle: StatementBundle,
    default_account_id: str = "",
    default_ticker: str = "",
    is_etrade: bool = False,
) -> None:
    if not rows:
        return

    acct_id = _extract_account_id_from_rows(rows) or default_account_id or ("ETRADE_ACCOUNT" if is_etrade else "MS_STOCKPLAN")
    fallback_ticker = _extract_default_ticker_from_rows(rows) or default_ticker

    # 1. Check for E*TRADE / MS Gain & Loss table (Date Acquired + Date Sold + Proceeds)
    gl_hdr = find_table_header(
        rows,
        ["Date Acquired", "Date Sold", "Proceeds", "Quantity", "Cost Basis", "Symbol"],
        min_matches=3,
    )
    if gl_hdr:
        h_idx, col_map = gl_hdr
        for row in rows[h_idx + 1:]:
            if not any(row):
                continue
            first = (row[0] or "").strip().lower()
            if first.startswith(("total", "summary", "disclaimer", "notes")):
                continue
            sell_date = safe_date(pick_col(row, col_map, ["Date Sold", "Sale Date", "Sold Date"]))
            buy_date = safe_date(pick_col(row, col_map, ["Date Acquired", "Acquisition Date", "Vest Date", "Purchase Date"]))
            qty = abs(parse_number(pick_col(row, col_map, ["Quantity", "Qty", "Shares", "Shares Sold"])))
            if not sell_date or qty <= 0:
                continue
            sym = (pick_col(row, col_map, ["Symbol", "Ticker"]) or fallback_ticker).upper()
            if not sym:
                sym = extract_ticker_from_description(pick_col(row, col_map, ["Description", "Security", "Plan"]))
            proceeds = abs(parse_number(pick_col(row, col_map, ["Proceeds", "Total Proceeds", "Gross Proceeds", "Net Proceeds"])))
            cost_basis = abs(parse_number(pick_col(row, col_map, ["Adjusted Cost Basis", "Cost Basis", "Ordinary Income Recognized", "Cost"])))
            fees = abs(parse_number(pick_col(row, col_map, ["Commission", "Fees", "Commission and Fees", "Brokerage"])))
            lot_id = f"MSLOT_{sym}_{buy_date or sell_date}_{qty}"
            if buy_date:
                buy_price = round(cost_basis / qty, 6) if qty else 0.0
                bundle.trades.append(
                    TradeEvent(
                        date=buy_date,
                        trade_type="VEST",
                        ticker=sym or "FOREIGN_EQ",
                        company_name=sym or "Morgan Stanley Equity",
                        quantity=qty,
                        price_per_unit=buy_price,
                        gross_amount=cost_basis,
                        currency="USD",
                        broker="MORGAN_STANLEY",
                        account_id=acct_id,
                        lot_id=lot_id,
                        is_rsu_or_espp=True,
                        source_file=source_name,
                    )
                )
            sell_price = round(proceeds / qty, 6) if qty else 0.0
            bundle.trades.append(
                TradeEvent(
                    date=sell_date,
                    trade_type="SELL",
                    ticker=sym or "FOREIGN_EQ",
                    company_name=sym or "Morgan Stanley Equity",
                    quantity=qty,
                    price_per_unit=sell_price,
                    gross_amount=proceeds,
                    fees=fees,
                    currency="USD",
                    broker="MORGAN_STANLEY",
                    account_id=acct_id,
                    lot_id=lot_id,
                    source_file=source_name,
                )
            )
        return

    # 2. Check for Activity / Transaction History (Dividends, WHT, Vests, Sales, DRIP)
    act_hdr = find_table_header(
        rows,
        [
            "Activity Date",
            "Process Date",
            "Payable Date",
            "Transaction Date",
            "Trade Date",
            "Event Date",
            "Execution Date",
            "Date",
            "Activity",
            "Transaction Type",
            "Activity Type",
            "Event Type",
            "Type",
        ],
        min_matches=2,
    )
    if act_hdr:
        h_idx, col_map = act_hdr
        wht_rows: List[Tuple[str, str, str, float, str]] = []
        div_list: List[DividendEvent] = []

        for row in rows[h_idx + 1:]:
            if not any(row):
                continue
            first = (row[0] or "").strip().lower()
            if first.startswith(("total", "ending balance", "disclaimer", "notes")):
                continue

            ev_date = safe_date(
                pick_col(
                    row,
                    col_map,
                    [
                        "Payable Date",
                        "Process Date",
                        "Activity Date",
                        "Execution Date",
                        "Trade Date",
                        "Transaction Date",
                        "Event Date",
                        "Settlement Date",
                        "Date",
                    ],
                )
            )
            act_type = pick_col(
                row,
                col_map,
                ["Activity Type", "Transaction Type", "Activity", "Event Type", "Type", "Action"],
            )
            desc = pick_col(row, col_map, ["Description", "Details", "Plan", "Grant Name", "Security", "Memo"])
            act_low = f"{act_type} {desc}".lower()
            if not ev_date:
                continue

            sym = (
                pick_col(row, col_map, ["Symbol", "Ticker", "Stock Symbol"])
                or extract_ticker_from_description(desc)
                or fallback_ticker
            ).upper()
            curr = (pick_col(row, col_map, ["Currency"]) or "USD").upper()
            qty = parse_number(pick_col(row, col_map, ["Number of Shares", "Shares", "Quantity", "Qty", "Units"]))
            price = parse_number(pick_col(row, col_map, ["Execution Price", "Share Price", "Price", "FMV", "Purchase Price", "Vest Price"]))
            gross_amt = parse_number(pick_col(row, col_map, ["Gross Amount", "Gross Dividend", "Gross Distribution", "Principal Amount"]))
            net_amt = parse_number(pick_col(row, col_map, ["Net Amount", "Amount", "Cash Amount", "Total Amount", "Value", "Net Distribution"]))
            wht_inline = abs(parse_number(pick_col(row, col_map, ["Withholding Tax", "Tax Withheld", "Tax", "Non-Resident Tax", "Backup Withholding"])))
            fees = abs(parse_number(pick_col(row, col_map, ["Fees", "Commission", "Fee", "Brokerage"])))
            isin = extract_isin_from_description(desc)

            if any(k in act_low for k in ("withholding", "non-resident tax", "nra tax", "foreign tax withheld", "dividend tax")):
                w_amt = net_amt if net_amt != 0 else gross_amt
                if w_amt > 0:
                    w_amt = -w_amt
                if w_amt != 0:
                    wht_rows.append((sym, ev_date, curr, w_amt, desc or act_type))
                continue

            if "reinvest" in act_low or "drip" in act_low:
                buy_qty = abs(qty)
                tot_amt = abs(gross_amt or net_amt)
                if buy_qty > 0:
                    unit_p = price if price > 0 else round(tot_amt / buy_qty, 6)
                    bundle.trades.append(
                        TradeEvent(
                            date=ev_date,
                            trade_type="DRIP",
                            ticker=sym or "FOREIGN_EQ",
                            company_name=sym or clean_csv_text(desc),
                            quantity=buy_qty,
                            price_per_unit=unit_p,
                            gross_amount=tot_amt if tot_amt > 0 else round(buy_qty * unit_p, 6),
                            fees=fees,
                            currency=curr,
                            broker="MORGAN_STANLEY",
                            account_id=acct_id,
                            isin=isin,
                            source_file=source_name,
                        )
                    )
                continue

            if any(k in act_low for k in ("dividend", "div equiv", "dividend equivalent", "cash div")):
                g_val = abs(gross_amt) if gross_amt != 0 else (abs(net_amt) + wht_inline)
                if g_val > 0:
                    div_list.append(
                        DividendEvent(
                            date=ev_date,
                            ticker=sym or "FOREIGN_EQ",
                            company_name=sym or clean_csv_text(desc),
                            gross_amount=g_val,
                            withholding_tax=wht_inline,
                            net_amount=max(0.0, g_val - wht_inline),
                            currency=curr,
                            broker="MORGAN_STANLEY",
                            account_id=acct_id,
                            isin=isin,
                            description=desc or act_type,
                            source_file=source_name,
                        )
                    )
                continue

            if any(k in act_low for k in ("sell", "sale", "sold", "sell to cover", "sell-to-cover")):
                s_qty = abs(qty)
                if s_qty > 0:
                    tot = abs(gross_amt or net_amt)
                    unit_p = price if price > 0 else (round(tot / s_qty, 6) if tot else 0.0)
                    bundle.trades.append(
                        TradeEvent(
                            date=ev_date,
                            trade_type="SELL",
                            ticker=sym or "FOREIGN_EQ",
                            company_name=sym or clean_csv_text(desc),
                            quantity=s_qty,
                            price_per_unit=unit_p,
                            gross_amount=tot if tot > 0 else round(s_qty * unit_p, 6),
                            fees=fees,
                            currency=curr,
                            broker="MORGAN_STANLEY",
                            account_id=acct_id,
                            isin=isin,
                            description=desc or act_type,
                            source_file=source_name,
                        )
                    )
                continue

            if any(k in act_low for k in ("vest", "release", "purchase", "espp", "buy", "deposit", "acquired")):
                b_qty = abs(qty)
                if b_qty > 0:
                    tot = abs(gross_amt or net_amt)
                    unit_p = price if price > 0 else (round(tot / b_qty, 6) if tot else 0.0)
                    is_comp = any(k in act_low for k in ("vest", "release", "espp", "rsu"))
                    ttype = "ESPP_PURCHASE" if "espp" in act_low else ("VEST" if is_comp else "BUY")
                    bundle.trades.append(
                        TradeEvent(
                            date=ev_date,
                            trade_type=ttype,
                            ticker=sym or "FOREIGN_EQ",
                            company_name=sym or clean_csv_text(desc),
                            quantity=b_qty,
                            price_per_unit=unit_p,
                            gross_amount=tot if tot > 0 else round(b_qty * unit_p, 6),
                            fees=fees,
                            currency=curr,
                            broker="MORGAN_STANLEY",
                            account_id=acct_id,
                            isin=isin,
                            is_rsu_or_espp=is_comp,
                            description=desc or act_type,
                            source_file=source_name,
                        )
                    )
                continue

        if wht_rows:
            _match_wht_to_dividends(div_list, wht_rows, bundle)
        bundle.dividends.extend(div_list)
        if div_list or bundle.trades:
            return

    # 3. Check for Holdings / Lots / Releases snapshot table
    hold_hdr = find_table_header(
        rows,
        [
            "Vest Date",
            "Acquisition Date",
            "Release Date",
            "Purchase Date",
            "Grant Date",
            "Number of Shares",
            "Shares",
            "Total Shares You Hold",
            "Cost Basis",
            "Cost Basis Per Share",
            "Acquisition Price",
            "Current Price Per Share",
            "Current Price",
            "Market Value",
            "Current Value",
            "Symbol",
            "Plan",
        ],
        min_matches=3,
    )
    if hold_hdr:
        h_idx, col_map = hold_hdr
        for row in rows[h_idx + 1:]:
            if not any(row):
                continue
            first = (row[0] or "").strip().lower()
            if first.startswith(("total", "grand total", "summary", "disclaimer")):
                continue
            qty = abs(parse_number(pick_col(row, col_map, ["Total Shares You Hold", "Available Shares", "Vested Shares", "Number of Shares", "Shares", "Quantity", "Qty"])))
            if qty <= 0:
                continue
            status_val = pick_col(row, col_map, ["Status", "Award Status", "Vesting Status"]).lower()
            if "unvested" in status_val:
                continue
            acq_date = safe_date(
                pick_col(
                    row,
                    col_map,
                    ["Acquisition Date", "Vest Date", "Release Date", "Purchase Date", "Date Acquired", "Grant Date"],
                )
            )
            if not acq_date:
                continue
            sym = (
                pick_col(row, col_map, ["Symbol", "Ticker"])
                or extract_ticker_from_description(pick_col(row, col_map, ["Plan", "Grant Name", "Description", "Security"]))
                or fallback_ticker
                or "FOREIGN_EQ"
            ).upper()
            cost_price = parse_number(pick_col(row, col_map, ["Cost Basis Per Share", "Acquisition Price", "Vest FMV", "Release Price", "Vest Price", "Purchase Price", "Grant Price", "Cost Price"]))
            cost_basis = parse_number(pick_col(row, col_map, ["Total Cost Basis", "Cost Basis", "Acquisition Value"]))
            close_price = parse_number(pick_col(row, col_map, ["Current Price Per Share", "Current Price", "Market Price", "Close Price", "Last Price"]))
            mkt_val = parse_number(pick_col(row, col_map, ["Current Value", "Market Value", "Total Value", "Value"]))
            if cost_basis == 0 and cost_price > 0:
                cost_basis = round(qty * cost_price, 6)
            if cost_price == 0 and cost_basis > 0:
                cost_price = round(cost_basis / qty, 6)
            if cost_basis == 0 and close_price > 0:
                bundle.warnings.append(
                    f"Morgan Stanley holding {sym} ({acq_date}) had $0 cost basis in export; "
                    "verify RSU vest FMV so Schedule FA initial cost & capital gains basis aren't understated."
                )
            bundle.holdings.append(
                HoldingSnapshot(
                    ticker=sym,
                    company_name=sym,
                    quantity=qty,
                    cost_basis=cost_basis,
                    cost_price=cost_price,
                    close_price=close_price,
                    market_value=mkt_val if mkt_val > 0 else round(qty * close_price, 6),
                    currency=(pick_col(row, col_map, ["Currency"]) or "USD").upper(),
                    broker="MORGAN_STANLEY",
                    account_id=acct_id,
                    acquisition_date=acq_date,
                    as_of_date=safe_date(pick_col(row, col_map, ["As Of Date"])) or "",
                    lot_id=pick_col(row, col_map, ["Grant ID", "Grant Number", "Lot ID", "Lot", "Grant Name"]),
                    source_file=source_name,
                    is_end_snapshot=True,
                )
            )


def _csv_rows(text: str) -> List[List[str]]:
    return [[c.strip() for c in r] for r in csv.reader(io.StringIO(text))]


def parse_morgan_stanley_bundle(
    csv_items: List[Tuple[str, str]],
    source_label: str,
    companion_pdfs: Optional[List[Tuple[str, str]]] = None,
) -> StatementBundle:
    """Parse a multi-CSV Morgan Stanley / Shareworks Account Report bundle (zip or directory)."""
    bundle = StatementBundle(source_files=[source_label])
    by_name = {Path(fn).name.lower(): (fn, _csv_rows(txt)) for fn, txt in csv_items}

    # 1. Extract Employee ID & Ticker/Company from metadata files
    account_id = ""
    ticker = ""
    company_name = ""
    quote_price = 0.0
    quote_date = ""

    for low_name, (orig_name, rows) in by_name.items():
        if "employee id" in low_name:
            hdr = find_table_header(rows, ["Employee ID", "Last Name", "First Name"], min_matches=2)
            if hdr and hdr[0] + 1 < len(rows):
                emp_id = pick_col(rows[hdr[0] + 1], hdr[1], ["Employee ID"])
                if emp_id:
                    account_id = f"MS_{emp_id}"
        elif "quote history" in low_name:
            hdr = find_table_header(rows, ["Fund", "Quote Date", "Price"], min_matches=2)
            if hdr:
                for r in rows[hdr[0] + 1:]:
                    if not any(r):
                        continue
                    fund = pick_col(r, hdr[1], ["Fund"])
                    if fund:
                        company_name = clean_csv_text(fund.split(" - ")[0])
                        t_guess = resolve_ticker_from_company(fund)
                        if t_guess:
                            ticker = t_guess
                    q_d = safe_date(pick_col(r, hdr[1], ["Quote Date"]))
                    q_p = abs(parse_number(pick_col(r, hdr[1], ["Price"])))
                    if q_p > 0:
                        quote_price = q_p
                        quote_date = q_d or ""

    if not account_id:
        account_id = "MS_STOCKPLAN"
    if not ticker:
        ticker = "FOREIGN_EQ"
    if not company_name:
        company_name = ticker

    has_stc_sales_file = any(
        "sell-to-cover" in low_name or "sell to cover" in low_name
        for low_name in by_name
    )
    vest_dates_seen: Set[str] = set()

    # 2. RSU Releases.csv
    for low_name, (orig_name, rows) in by_name.items():
        if "rsu releases" in low_name or ("release" in low_name and "sales" not in low_name):
            hdr = find_table_header(
                rows,
                ["Release Date", "Shares Vested", "Fair Market Value Per Share", "Release Reference Number"],
                min_matches=3,
            )
            if not hdr:
                continue
            h_idx, col_map = hdr
            for r in rows[h_idx + 1:]:
                if not any(r):
                    continue
                rel_date = safe_date(pick_col(r, col_map, ["Release Date"]))
                shares_vested = abs(parse_number(pick_col(r, col_map, ["Shares Vested"])))
                if not rel_date or shares_vested <= 0:
                    continue
                fmv = abs(parse_number(pick_col(r, col_map, ["Fair Market Value Per Share", "FMV"])))
                rel_ref = pick_col(r, col_map, ["Release Reference Number"])
                stc_qty = abs(parse_number(pick_col(r, col_map, ["Shares Sold-To-Cover"])))
                vest_dates_seen.add(rel_date)
                bundle.trades.append(
                    TradeEvent(
                        date=rel_date,
                        trade_type="VEST",
                        ticker=ticker,
                        company_name=company_name,
                        quantity=shares_vested,
                        price_per_unit=fmv,
                        gross_amount=round(shares_vested * fmv, 6),
                        currency="USD",
                        broker="MORGAN_STANLEY",
                        account_id=account_id,
                        lot_id=rel_ref or f"MS_VEST_{rel_date}",
                        is_rsu_or_espp=True,
                        stc_hint=stc_qty,
                        description=pick_col(r, col_map, ["Grant Name"]) or "RSU Release",
                        source_file=f"{source_label}:{orig_name}",
                    )
                )
                if not has_stc_sales_file:
                    stc_date = safe_date(pick_col(r, col_map, ["Sale Date (Sell-To-Cover only)", "Sale Date"]))
                    stc_price = abs(parse_number(pick_col(r, col_map, ["Sale Price Per Share"])))
                    stc_proc = abs(parse_number(pick_col(r, col_map, ["Sale Proceeds"])))
                    if stc_qty > 0 and stc_date:
                        bundle.trades.append(
                            TradeEvent(
                                date=stc_date,
                                trade_type="SELL_TO_COVER",
                                ticker=ticker,
                                company_name=company_name,
                                quantity=stc_qty,
                                price_per_unit=stc_price if stc_price else round(stc_proc / stc_qty, 6),
                                gross_amount=stc_proc if stc_proc else round(stc_qty * stc_price, 6),
                                currency="USD",
                                broker="MORGAN_STANLEY",
                                account_id=account_id,
                                preferred_acq_date=rel_date,
                                description="RSU Sell-To-Cover",
                                source_file=f"{source_label}:{orig_name}",
                            )
                        )

    # 3. Sales - Sell-To-Cover from RSU Releases.csv
    for low_name, (orig_name, rows) in by_name.items():
        if "sell-to-cover" in low_name or "sell to cover" in low_name:
            hdr = find_table_header(
                rows,
                ["Sale Date", "Acquisition Date", "Shares Sold", "Sale Proceeds"],
                min_matches=3,
            )
            if not hdr:
                continue
            h_idx, col_map = hdr
            for r in rows[h_idx + 1:]:
                if not any(r):
                    continue
                s_date = safe_date(pick_col(r, col_map, ["Sale Date"]))
                acq_date = safe_date(pick_col(r, col_map, ["Acquisition Date"]))
                qty = abs(parse_number(pick_col(r, col_map, ["Shares Sold"])))
                if not s_date or qty <= 0:
                    continue
                proc = abs(parse_number(pick_col(r, col_map, ["Sale Proceeds"])))
                price = abs(parse_number(pick_col(r, col_map, ["Sale Price Per Share"])))
                fees = (
                    abs(parse_number(pick_col(r, col_map, ["Brokerage Commission"])))
                    + abs(parse_number(pick_col(r, col_map, ["Supplemental Transaction Fee"])))
                    + abs(parse_number(pick_col(r, col_map, ["Payment Fee"])))
                )
                bundle.trades.append(
                    TradeEvent(
                        date=s_date,
                        trade_type="SELL_TO_COVER",
                        ticker=ticker,
                        company_name=company_name,
                        quantity=qty,
                        price_per_unit=price if price else (round(proc / qty, 6) if qty else 0.0),
                        gross_amount=proc if proc else round(qty * price, 6),
                        fees=round(fees, 6),
                        currency="USD",
                        broker="MORGAN_STANLEY",
                        account_id=account_id,
                        preferred_acq_date=acq_date or "",
                        description=f"Sell-To-Cover (acq {acq_date or 'unknown'})",
                        source_file=f"{source_label}:{orig_name}",
                    )
                )

    # 4. Sales - Long Shares.csv
    unmatched_long_sales = []
    for low_name, (orig_name, rows) in by_name.items():
        if "sales - long shares" in low_name or ("long shares" in low_name and "sales" in low_name):
            hdr = find_table_header(
                rows,
                ["Sale Date", "Shares Sold", "Sale Proceeds", "Sale Price Per Share"],
                min_matches=3,
            )
            if not hdr:
                continue
            h_idx, col_map = hdr
            for r in rows[h_idx + 1:]:
                if not any(r):
                    continue
                s_date = safe_date(pick_col(r, col_map, ["Sale Date"]))
                qty = abs(parse_number(pick_col(r, col_map, ["Shares Sold"])))
                if not s_date or qty <= 0:
                    continue
                proc = abs(parse_number(pick_col(r, col_map, ["Sale Proceeds"])))
                price = abs(parse_number(pick_col(r, col_map, ["Sale Price Per Share"])))
                fees = (
                    abs(parse_number(pick_col(r, col_map, ["Brokerage Commission"])))
                    + abs(parse_number(pick_col(r, col_map, ["Supplemental Transaction Fee"])))
                )
                orig_acq = safe_date(pick_col(r, col_map, ["Original Acquisition Date"]))
                orig_cb = abs(parse_number(pick_col(r, col_map, ["Original Cost Basis"])))
                orig_cb_ps = abs(parse_number(pick_col(r, col_map, ["Original Cost Basis Per Share"])))
                if orig_cb_ps == 0 and orig_cb > 0 and qty > 0:
                    orig_cb_ps = round(orig_cb / qty, 6)

                lot_ref = pick_col(r, col_map, ["Withdrawal Reference Number", "Originating Release Reference Number"])
                if orig_acq and orig_cb_ps > 0:
                    lot_id = lot_ref or f"MS_LONG_{orig_acq}_{qty}"
                    bundle.trades.append(
                        TradeEvent(
                            date=orig_acq,
                            trade_type="VEST",
                            ticker=ticker,
                            company_name=company_name,
                            quantity=qty,
                            price_per_unit=orig_cb_ps,
                            gross_amount=orig_cb if orig_cb > 0 else round(qty * orig_cb_ps, 6),
                            currency="USD",
                            broker="MORGAN_STANLEY",
                            account_id=account_id,
                            lot_id=lot_id,
                            is_rsu_or_espp=True,
                            source_file=f"{source_label}:{orig_name}",
                        )
                    )
                    bundle.trades.append(
                        TradeEvent(
                            date=s_date,
                            trade_type="SELL",
                            ticker=ticker,
                            company_name=company_name,
                            quantity=qty,
                            price_per_unit=price if price else round(proc / qty, 6),
                            gross_amount=proc if proc else round(qty * price, 6),
                            fees=round(fees, 6),
                            currency="USD",
                            broker="MORGAN_STANLEY",
                            account_id=account_id,
                            lot_id=lot_id,
                            source_file=f"{source_label}:{orig_name}",
                        )
                    )
                else:
                    unmatched_long_sales.append((s_date, qty, proc))
                    bundle.trades.append(
                        TradeEvent(
                            date=s_date,
                            trade_type="SELL",
                            ticker=ticker,
                            company_name=company_name,
                            quantity=qty,
                            price_per_unit=price if price else round(proc / qty, 6),
                            gross_amount=proc if proc else round(qty * price, 6),
                            fees=round(fees, 6),
                            currency="USD",
                            broker="MORGAN_STANLEY",
                            account_id=account_id,
                            lot_id=f"UNMATCHED_LONG_{lot_ref or s_date}",
                            require_exact_lot=True,
                            description="Long Shares Sale (Original Acquisition Date/Cost Basis blank in MS export)",
                            source_file=f"{source_label}:{orig_name}",
                        )
                    )

    if unmatched_long_sales:
        tot_q = sum(x[1] for x in unmatched_long_sales)
        tot_p = sum(x[2] for x in unmatched_long_sales)
        bundle.warnings.append(
            f"Morgan Stanley `Sales - Long Shares.csv`: {len(unmatched_long_sales)} sale(s) totaling "
            f"{tot_q:g} {ticker} shares (${tot_p:,.2f} proceeds) had blank Original Acquisition Date & Cost Basis. "
            "Excluded from consuming remaining Dec-2026 Share Holdings; provide prior-year Release FMV to compute exact CG."
        )

    # 5. Share Holdings.csv (only keep pre-vest_dates_seen lots so 2026 RSU Releases aren't double-counted!)
    for low_name, (orig_name, rows) in by_name.items():
        if "share holdings" in low_name or low_name == "holdings.csv":
            hdr = find_table_header(
                rows,
                ["As Of Date", "Acquisition Date", "Cost Basis", "Total Shares You Hold", "Current Price Per Share"],
                min_matches=3,
            )
            if not hdr:
                continue
            h_idx, col_map = hdr
            for r in rows[h_idx + 1:]:
                if not any(r):
                    continue
                acq_date = safe_date(pick_col(r, col_map, ["Acquisition Date"]))
                qty = abs(parse_number(pick_col(r, col_map, ["Total Shares You Hold", "Shares"])))
                if not acq_date or qty <= 0:
                    continue
                if acq_date in vest_dates_seen:
                    # Already tracked via RSU Releases - Sell-To-Cover; skip duplicate holding row
                    continue
                cb_ps = abs(parse_number(pick_col(r, col_map, ["Cost Basis Per Share"])))
                cb = abs(parse_number(pick_col(r, col_map, ["Cost Basis"])))
                if cb == 0 and cb_ps > 0:
                    cb = round(qty * cb_ps, 6)
                if cb_ps == 0 and cb > 0:
                    cb_ps = round(cb / qty, 6)
                cp = abs(parse_number(pick_col(r, col_map, ["Current Price Per Share"]))) or quote_price
                mv = abs(parse_number(pick_col(r, col_map, ["Current Value"]))) or round(qty * cp, 6)
                as_of = safe_date(pick_col(r, col_map, ["As Of Date"])) or quote_date
                bundle.holdings.append(
                    HoldingSnapshot(
                        ticker=ticker,
                        company_name=company_name,
                        quantity=qty,
                        cost_basis=cb,
                        cost_price=cb_ps,
                        close_price=cp,
                        market_value=mv,
                        currency="USD",
                        broker="MORGAN_STANLEY",
                        account_id=account_id,
                        acquisition_date=acq_date,
                        as_of_date=as_of,
                        lot_id=pick_col(r, col_map, ["Lot"]),
                        source_file=f"{source_label}:{orig_name}",
                        is_end_snapshot=True,
                    )
                )

    # 6. Any extra unrecognized CSVs (e.g. Dividend History) in the bundle
    handled_keywords = SKIP_SHAREWORKS_FILES + ("rsu releases", "sell-to-cover", "sell to cover", "long shares", "share holdings")
    for low_name, (orig_name, rows) in by_name.items():
        if not any(k in low_name for k in handled_keywords):
            _parse_rows_table(
                rows,
                f"{source_label}:{orig_name}",
                bundle,
                default_account_id=account_id,
                default_ticker=ticker,
            )

    if companion_pdfs:
        _enrich_long_shares_from_pdf_texts(bundle, companion_pdfs)

    bundle.accounts.append(_make_ms_account(account_id, variant="MORGAN_STANLEY"))
    return bundle


def _enrich_long_shares_from_pdf_texts(bundle: StatementBundle, pdf_texts: List[Tuple[str, str]]) -> int:
    """Backfill blank Shareworks `Sales - Long Shares.csv` cost basis from companion PDF statement(s)."""
    unmatched_refs = {
        t.lot_id.replace("UNMATCHED_LONG_", "")
        for t in bundle.trades
        if t.lot_id.startswith("UNMATCHED_LONG_WRCE")
    }
    if not unmatched_refs:
        return 0

    enriched_by_ref: Dict[str, List[TradeEvent]] = {}
    for src_name, pdf_txt in pdf_texts:
        _, _, pdf_trades = parse_shareworks_pdf_long_shares(pdf_txt, src_name)
        for pt in pdf_trades:
            if pt.lot_id.startswith("MS_LONG_WRCE"):
                ref = pt.lot_id.replace("MS_LONG_", "")
                enriched_by_ref.setdefault(ref, []).append(pt)

    if not enriched_by_ref:
        return 0

    replaced = 0
    new_trades: List[TradeEvent] = []
    for t in bundle.trades:
        if t.lot_id.startswith("UNMATCHED_LONG_"):
            ref = t.lot_id.replace("UNMATCHED_LONG_", "")
            if ref in enriched_by_ref:
                new_trades.extend(enriched_by_ref.pop(ref))
                replaced += 1
                continue
        new_trades.append(t)

    if replaced > 0:
        bundle.trades = sorted(
            new_trades,
            key=lambda tr: (
                tr.date,
                0 if tr.trade_type in ("BUY", "VEST", "ESPP_PURCHASE", "DRIP", "TRANSFER_IN", "SPLIT") else 1,
                tr.ticker,
            ),
        )
        bundle.warnings = [w for w in bundle.warnings if "Sales - Long Shares.csv" not in w]
    return replaced


def enrich_morgan_stanley_from_pdfs(bundle: StatementBundle, pdf_paths: List[Path]) -> int:
    """Extract companion Shareworks PDFs and backfill any missing Long Shares cost basis inside morgan_stanley.py."""
    has_unmatched = any(t.lot_id.startswith("UNMATCHED_LONG_WRCE") for t in bundle.trades)
    if not has_unmatched or not pdf_paths:
        return 0
    pdf_texts: List[Tuple[str, str]] = []
    for pdf_p in sorted(pdf_paths):
        try:
            pdf_texts.append((pdf_p.name, extract_pdf_text(str(pdf_p))))
        except Exception as exc:
            bundle.warnings.append(
                f"Could not read companion Shareworks PDF {pdf_p.name} for cost-basis enrichment: {exc}"
            )
    return _enrich_long_shares_from_pdf_texts(bundle, pdf_texts)


def parse_morgan_stanley_file(path_str: str, pdf_text: Optional[str] = None) -> StatementBundle:
    """Parse Morgan Stanley / StockPlan Connect / Shareworks / E*TRADE CSV, XLSX, or PDF."""
    path = Path(path_str)
    bundle = StatementBundle(source_files=[str(path)])
    ext = path.suffix.lower()
    is_etrade = "etrade" in path.name.lower() or "e*trade" in path.name.lower()

    if ext in (".xlsx", ".xlsm"):
        sheets = read_xlsx_sheets(str(path))
        for sheet_name, rows in sheets.items():
            sheet_etrade = is_etrade or any("etrade" in " ".join(r).lower() for r in rows[:5])
            _parse_rows_table(rows, f"{path.name}:{sheet_name}", bundle, is_etrade=sheet_etrade)
    elif ext in (".csv", ".tsv", ".txt"):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        if "e*trade" in text[:1000].lower() or "etrade" in text[:1000].lower():
            is_etrade = True
        delim = "\t" if ext == ".tsv" else ","
        rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), delimiter=delim)]
        _parse_rows_table(rows, path.name, bundle, is_etrade=is_etrade)
    elif ext == ".pdf" and pdf_text is not None:
        _parse_ms_pdf_text(pdf_text, path.name, bundle)

    acct_ids = sorted(
        {x.account_id for x in bundle.dividends + bundle.trades + bundle.holdings if x.account_id}
    )
    if not acct_ids:
        acct_ids = ["ETRADE_ACCOUNT" if is_etrade else "MS_STOCKPLAN"]
    for aid in acct_ids:
        bundle.accounts.append(_make_ms_account(aid, variant="ETRADE" if is_etrade else "MORGAN_STANLEY"))
    return bundle


def parse_shareworks_pdf_long_shares(text: str, source_name: str) -> Tuple[str, str, List[TradeEvent]]:
    """Extract enriched Long Shares sales (with Original Acquisition Date & Cost Basis) from a Shareworks PDF."""
    emp_m = re.search(r"Employee ID\s+Last Name\s+First Name\s+(\d{4,12})\b", text)
    acct_id = f"MS_{emp_m.group(1)}" if emp_m else "MS_STOCKPLAN"
    if acct_id == "MS_STOCKPLAN":
        acct_m = re.search(r"Account\s*(?:Number|No\.?|#)?\s*[:\-]?\s*([A-Z0-9\-]{5,20})", text, re.IGNORECASE)
        if acct_m:
            acct_id = acct_m.group(1)

    ticker = resolve_ticker_from_company(text[:4000] + "\n" + text[-2500:]) or "FOREIGN_EQ"
    comp_name = "Atlassian Corporation" if ticker == "TEAM" else ticker

    idx_start = text.find("Sales - Long Shares")
    if idx_start < 0:
        return acct_id, ticker, []
    idx_end = text.find("Share Holdings", idx_start)
    section_text = text[idx_start:idx_end] if idx_end > idx_start else text[idx_start:idx_start + 5000]
    flat = " ".join(section_text.split())

    pattern = re.compile(
        r"(?P<ref>WRCE[A-Z0-9\-]+)\s+"
        r"(?:(?P<rel>RBAD[A-Z0-9\-]+)\s+)?"
        r".*?"
        r"(?P<sale_date>\d{2}-[A-Za-z]{3}-\d{4})\s+"
        r"(?P<acq_date>\d{2}-[A-Za-z]{3}-\d{4})\s+"
        r"(?:YES|NO)\s+"
        r"\$(?P<cb_ps>[\d,]+\.\d+)\s+USD\s+"
        r"\$(?P<cb>[\d,]+\.\d+)\s+USD\s+"
        r"(?P<qty>\d+(?:\.\d+)?)\s+"
        r"\$(?P<proc>[\d,]+\.\d+)\s+USD"
    )
    matches = list(pattern.finditer(flat))
    if not matches:
        return acct_id, ticker, []

    # Extract per-row Brokerage Commission + Supplemental Transaction Fee pairs at bottom of section
    fee_pairs: List[float] = []
    fee_hdr_m = re.search(r"Supplemental Transaction Fee\s+(.*)$", flat)
    if fee_hdr_m:
        fee_nums = re.findall(r"\$([\d,]+\.\d+)\s+USD", fee_hdr_m.group(1))
        # Pairs of (Brokerage Commission, Supplemental Transaction Fee), excluding final Total if odd/extra
        for i in range(0, min(len(matches) * 2, len(fee_nums) - (len(fee_nums) % 2)), 2):
            fee_pairs.append(round(parse_number(fee_nums[i]) + parse_number(fee_nums[i + 1]), 6))

    trades_out: List[TradeEvent] = []
    for idx, m in enumerate(matches):
        ref = m.group("ref")
        rel_ref = m.group("rel") or ""
        s_date = safe_date(m.group("sale_date"))
        a_date = safe_date(m.group("acq_date"))
        cb_ps = abs(parse_number(m.group("cb_ps")))
        cb_tot = abs(parse_number(m.group("cb")))
        qty = abs(parse_number(m.group("qty")))
        proc = abs(parse_number(m.group("proc")))
        fees = fee_pairs[idx] if idx < len(fee_pairs) else 0.0
        if not (s_date and a_date and qty > 0):
            continue
        lot_id = f"MS_LONG_{ref}"
        trades_out.append(
            TradeEvent(
                date=a_date,
                trade_type="VEST",
                ticker=ticker,
                company_name=comp_name,
                quantity=qty,
                price_per_unit=cb_ps if cb_ps > 0 else round(cb_tot / qty, 6),
                gross_amount=cb_tot if cb_tot > 0 else round(qty * cb_ps, 6),
                currency="USD",
                broker="MORGAN_STANLEY",
                account_id=acct_id,
                lot_id=lot_id,
                is_rsu_or_espp=True,
                description=f"RSU Vest {rel_ref or a_date} (from PDF Long Shares)",
                source_file=source_name,
            )
        )
        trades_out.append(
            TradeEvent(
                date=s_date,
                trade_type="SELL",
                ticker=ticker,
                company_name=comp_name,
                quantity=qty,
                price_per_unit=round(proc / qty, 6) if qty else 0.0,
                gross_amount=proc,
                fees=fees,
                currency="USD",
                broker="MORGAN_STANLEY",
                account_id=acct_id,
                lot_id=lot_id,
                require_exact_lot=True,
                description=f"Long Shares Sale {ref} (acq {a_date})",
                source_file=source_name,
            )
        )
    return acct_id, ticker, trades_out


def _parse_ms_pdf_text(text: str, source_name: str, bundle: StatementBundle) -> None:
    """Best-effort text line parser for Morgan Stanley / StockPlan PDF statements."""
    acct_id, _, pdf_long_trades = parse_shareworks_pdf_long_shares(text, source_name)
    if pdf_long_trades:
        bundle.trades.extend(pdf_long_trades)

    if acct_id == "MS_STOCKPLAN":
        acct_m = re.search(r"Account\s*(?:Number|No\.?|#)?\s*[:\-]?\s*([A-Z0-9\-]{5,20})", text, re.IGNORECASE)
        if acct_m:
            acct_id = acct_m.group(1)
    is_etrade = "e*trade" in text[:1500].lower() or "etrade" in text[:1500].lower()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    wht_rows: List[Tuple[str, str, str, float, str]] = []

    date_pat = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|\d{1,2}-[A-Za-z]{3}-\d{4})\b")
    for ln in lines:
        low = ln.lower()
        m_d = date_pat.search(ln)
        if not m_d:
            continue
        ev_date = safe_date(m_d.group(1))
        if not ev_date:
            continue
        nums = re.findall(r"\$?\(?-?\d[\d,]*\.\d{2}\)?", ln)
        if not nums:
            continue
        amt = parse_number(nums[-1])
        sym = extract_ticker_from_description(ln) or "FOREIGN_EQ"
        if "withholding" in low or "tax withheld" in low or "non-resident tax" in low:
            wht_rows.append((sym, ev_date, "USD", -abs(amt), ln))
        elif "dividend" in low:
            bundle.dividends.append(
                DividendEvent(
                    date=ev_date,
                    ticker=sym,
                    company_name=sym,
                    gross_amount=abs(amt),
                    currency="USD",
                    broker="MORGAN_STANLEY",
                    account_id=acct_id,
                    description=ln,
                    source_file=source_name,
                )
            )
    if wht_rows:
        _match_wht_to_dividends(bundle.dividends, wht_rows, bundle)
    if not bundle.dividends and not bundle.trades and not bundle.holdings:
        bundle.warnings.append(
            f"Morgan Stanley PDF {source_name}: limited structured rows extracted; CSV/ZIP export from StockPlan Connect is recommended."
        )
    bundle.accounts.append(_make_ms_account(acct_id, variant="ETRADE" if is_etrade else "MORGAN_STANLEY"))
