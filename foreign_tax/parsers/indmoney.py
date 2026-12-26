"""Parser for INDmoney US Stocks reports (multi-section Excel .xlsx and CSV)."""

import csv
import io
import re
from pathlib import Path
from typing import List, Optional

from ..models import (
    BrokerAccount,
    DividendEvent,
    HoldingSnapshot,
    ScheduleFARowA2,
    ScheduleFARowA3,
    StatementBundle,
    TradeEvent,
)
from ..readers.xlsx_reader import read_xlsx_sheets
from .utils import (
    BROKER_DEFAULTS,
    clean_csv_text,
    extract_ticker_from_description,
    find_table_header,
    lookup_entity_metadata,
    parse_number,
    pick_col,
    resolve_ticker_from_company,
    safe_date,
)


def _make_indmoney_account(
    account_id: str = "",
    inst_name: str = "",
    inst_addr: str = "",
    inst_zip: str = "",
    opening_date: str = "",
    ownership: str = "OWNER",
) -> BrokerAccount:
    d = BROKER_DEFAULTS["INDMONEY"]
    return BrokerAccount(
        broker="INDMONEY",
        account_id=account_id or "INDMONEY_US",
        institution_name=clean_csv_text(inst_name) or d["institution_name"],
        institution_address=clean_csv_text(inst_addr) or d["institution_address"],
        institution_zip=clean_csv_text(inst_zip) or d["institution_zip"],
        country_name=d["country_name"],
        country_code=d["country_code"],
        opening_date=opening_date,
        ownership_status=ownership,
        base_currency="USD",
    )


def _normalize_country_code(code: str) -> str:
    s = (code or "").strip()
    if s.isdigit():
        return str(int(s))  # "002" -> "2"
    return s or "2"


def _normalize_ownership(status: str) -> str:
    low = (status or "").strip().lower()
    if "beneficial" in low:
        return "BENEFICIAL_OWNER"
    if "beneficiar" in low or "benificiar" in low:
        return "BENIFICIARY"
    return "OWNER"


def _extract_indmoney_account_id(rows: List[List[str]]) -> str:
    for row in rows[:12]:
        joined = " ".join(row)
        m = re.search(
            r"(?:Account|Client|DriveWealth|Alpaca)\s*(?:ID|No\.?|Number)?\s*[:#-]?\s*([A-Z0-9\-]{5,24})",
            joined,
            re.IGNORECASE,
        )
        if m:
            return m.group(1)
    return ""


def _parse_indmoney_us_stocks_stacked(
    rows: List[List[str]],
    source_name: str,
    bundle: StatementBundle,
    acct_id: str,
) -> bool:
    """Parse INDmoney's stacked 'US Stocks' Excel sheet (Short-term CG + Long-term CG + Dividend + Interest)."""
    found_any = False
    mode = ""  # "CG" or "DIV" or ""
    idx_map = {}

    i = 0
    while i < len(rows):
        row = rows[i]
        joined_low = " ".join(c.lower() for c in row if c)

        # Detect stacked CG table 2-row header: ['Name of Stock', 'Sell date', 'Purchase date', 'Qty sold', ...]
        if "name of stock" in joined_low and "sell date" in joined_low and "purchase date" in joined_low:
            mode = "CG"
            sub = rows[i + 1] if i + 1 < len(rows) else []
            # Map column positions cleanly using header + subheader
            idx_map = {
                "name": 0,
                "sell_date": 1,
                "buy_date": 2,
                "qty": 3,
                "unit_sell_usd": 4,
                "unit_buy_usd": 5,
                "tot_sell_usd": 6,
                "tot_buy_usd": 7,
                "exp_sell_usd": 8,
                "exp_buy_usd": 9,
            }
            for c_idx, hdr in enumerate(row):
                hl = hdr.lower().strip()
                if "name of stock" in hl:
                    idx_map["name"] = c_idx
                elif hl == "sell date":
                    idx_map["sell_date"] = c_idx
                elif hl == "purchase date":
                    idx_map["buy_date"] = c_idx
                elif "qty" in hl:
                    idx_map["qty"] = c_idx
                elif "per unit" in hl and c_idx + 1 < len(sub):
                    idx_map["unit_sell_usd"] = c_idx
                    idx_map["unit_buy_usd"] = c_idx + 1
                elif "total" in hl and "us$" in hl and c_idx + 1 < len(sub):
                    idx_map["tot_sell_usd"] = c_idx
                    idx_map["tot_buy_usd"] = c_idx + 1
                elif "expense" in hl and "us$" in hl and c_idx + 1 < len(sub):
                    idx_map["exp_sell_usd"] = c_idx
                    idx_map["exp_buy_usd"] = c_idx + 1
            i += 2
            continue

        # Detect stacked Dividend table 2-row header: ['Name of the company', 'Date Received', ...]
        if "name of the company" in joined_low and "date received" in joined_low:
            mode = "DIV"
            sub = rows[i + 1] if i + 1 < len(rows) else []
            idx_map = {"name": 0, "date": 1, "fx": 2, "gross_usd": 3, "wht_usd": 5}
            for c_idx, hdr in enumerate(row):
                hl = hdr.lower().strip()
                if "name of the company" in hl:
                    idx_map["name"] = c_idx
                elif "date received" in hl:
                    idx_map["date"] = c_idx
                elif hl == "amount":
                    idx_map["gross_usd"] = c_idx
                elif "tax deducted" in hl:
                    idx_map["wht_usd"] = c_idx
            i += 2
            continue

        if "interest (categorised" in joined_low or "disclaimer" in joined_low:
            mode = ""
            i += 1
            continue

        if mode == "CG":
            name_cell = row[idx_map["name"]].strip() if idx_map["name"] < len(row) else ""
            if not name_cell or name_cell.lower() in ("gains", "losses", "total", "-"):
                i += 1
                continue
            sell_d = safe_date(row[idx_map["sell_date"]] if idx_map["sell_date"] < len(row) else "")
            buy_d = safe_date(row[idx_map["buy_date"]] if idx_map["buy_date"] < len(row) else "")
            qty = abs(parse_number(row[idx_map["qty"]] if idx_map["qty"] < len(row) else "0"))
            if not sell_d or qty <= 0:
                i += 1
                continue

            unit_sell = abs(parse_number(row[idx_map["unit_sell_usd"]] if idx_map["unit_sell_usd"] < len(row) else "0"))
            unit_buy = abs(parse_number(row[idx_map["unit_buy_usd"]] if idx_map["unit_buy_usd"] < len(row) else "0"))
            tot_sell = abs(parse_number(row[idx_map["tot_sell_usd"]] if idx_map["tot_sell_usd"] < len(row) else "0"))
            tot_buy = abs(parse_number(row[idx_map["tot_buy_usd"]] if idx_map["tot_buy_usd"] < len(row) else "0"))
            exp_sell = abs(parse_number(row[idx_map["exp_sell_usd"]] if idx_map["exp_sell_usd"] < len(row) else "0"))
            exp_buy = abs(parse_number(row[idx_map["exp_buy_usd"]] if idx_map["exp_buy_usd"] < len(row) else "0"))

            # Prefer qty * per_unit when Total USD rounded small fractional amounts to 0
            exact_buy_usd = round(qty * unit_buy, 8) if unit_buy > 0 else tot_buy
            exact_sell_usd = round(qty * unit_sell, 8) if unit_sell > 0 else tot_sell
            sym = resolve_ticker_from_company(name_cell) or extract_ticker_from_description(name_cell) or clean_csv_text(name_cell).upper()[:12]
            comp = clean_csv_text(name_cell)
            lot_id = f"INDLOT_{sym}_{buy_d or sell_d}_{qty}_{i}"

            if buy_d:
                bundle.trades.append(
                    TradeEvent(
                        date=buy_d,
                        trade_type="BUY",
                        ticker=sym,
                        company_name=comp,
                        quantity=qty,
                        price_per_unit=unit_buy if unit_buy > 0 else (round(exact_buy_usd / qty, 6) if qty else 0.0),
                        gross_amount=exact_buy_usd,
                        fees=exp_buy,
                        currency="USD",
                        broker="INDMONEY",
                        account_id=acct_id,
                        lot_id=lot_id,
                        source_file=source_name,
                    )
                )
            bundle.trades.append(
                TradeEvent(
                    date=sell_d,
                    trade_type="SELL",
                    ticker=sym,
                    company_name=comp,
                    quantity=qty,
                    price_per_unit=unit_sell if unit_sell > 0 else (round(exact_sell_usd / qty, 6) if qty else 0.0),
                    gross_amount=exact_sell_usd,
                    fees=exp_sell,
                    currency="USD",
                    broker="INDMONEY",
                    account_id=acct_id,
                    lot_id=lot_id,
                    source_file=source_name,
                )
            )
            found_any = True

        elif mode == "DIV":
            name_cell = row[idx_map["name"]].strip() if idx_map["name"] < len(row) else ""
            if not name_cell or name_cell.lower() in ("total", "-"):
                i += 1
                continue
            d_date = safe_date(row[idx_map["date"]] if idx_map["date"] < len(row) else "")
            gross_usd = abs(parse_number(row[idx_map["gross_usd"]] if idx_map["gross_usd"] < len(row) else "0"))
            wht_usd = abs(parse_number(row[idx_map["wht_usd"]] if idx_map["wht_usd"] < len(row) else "0"))
            if not d_date or gross_usd <= 0:
                i += 1
                continue
            sym = resolve_ticker_from_company(name_cell) or extract_ticker_from_description(name_cell) or clean_csv_text(name_cell).upper()[:12]
            bundle.dividends.append(
                DividendEvent(
                    date=d_date,
                    ticker=sym,
                    company_name=clean_csv_text(name_cell),
                    gross_amount=gross_usd,
                    withholding_tax=wht_usd,
                    net_amount=round(max(0.0, gross_usd - wht_usd), 6),
                    currency="USD",
                    broker="INDMONEY",
                    account_id=acct_id,
                    source_file=source_name,
                )
            )
            found_any = True

        i += 1

    return found_any


def _parse_indmoney_schedule_fa_sheet(rows: List[List[str]], bundle: StatementBundle) -> Optional[BrokerAccount]:
    """Extract pre-computed A2/A3 rows and Alpaca/DriveWealth account metadata from INDmoney's Schedule FA sheet."""
    report_year: Optional[int] = None
    for row in rows[:8]:
        joined = " ".join(row)
        m = re.search(r"20\d{2}", joined)
        if "report as on" in joined.lower() and m:
            report_year = int(m.group(0))
            break

    section = ""
    acct_out: Optional[BrokerAccount] = None
    for idx, row in enumerate(rows):
        joined_low = " ".join(c.lower() for c in row if c)
        if "a2." in joined_low and "custodial" in joined_low:
            section = "A2_WAIT"
            continue
        if "a3." in joined_low and "equity" in joined_low:
            section = "A3_WAIT"
            continue
        if "disclaimer" in joined_low:
            section = ""
            continue

        if section == "A2_WAIT":
            if "name of financial institution" in joined_low:
                section = "A2_HDR2"
            continue
        if section == "A2_HDR2":
            section = "A2"
            continue
        if section == "A2":
            if not any(row) or len(row) < 10:
                continue
            country_name = clean_csv_text(row[0]).upper() or "UNITED STATES OF AMERICA"
            country_code = _normalize_country_code(row[1])
            inst_name = clean_csv_text(row[2])
            inst_addr = clean_csv_text(row[3])
            zip_code = clean_csv_text(row[4])
            # Strip repeated institution name prefix & trailing ZIP/USA from address for cleaner portal CSV
            if inst_name and inst_addr.lower().startswith(inst_name.lower()):
                inst_addr = inst_addr[len(inst_name):].strip(" -")
            if zip_code:
                inst_addr = re.sub(rf"\s+{re.escape(zip_code)}(?:\s+(?:USA|United States(?: of America)?))?$", "", inst_addr, flags=re.IGNORECASE).strip()
            acct_num = clean_csv_text(row[5])
            status = _normalize_ownership(row[6])
            open_date = safe_date(row[7]) or "2022-12-31"
            peak_inr = abs(parse_number(row[8]))
            closing_inr = abs(parse_number(row[9]))
            nature_raw = (row[10] if len(row) > 10 else "").strip().upper()
            nature = nature_raw if nature_raw in ("I", "D", "S", "O", "N") else "N"
            amt_credited = abs(parse_number(row[11] if len(row) > 11 else "0"))
            if inst_name and acct_num:
                acct_out = _make_indmoney_account(
                    account_id=acct_num,
                    inst_name=inst_name,
                    inst_addr=inst_addr,
                    inst_zip=zip_code,
                    opening_date=open_date,
                    ownership=status,
                )
                bundle.precomputed_fa_a2.append(
                    ScheduleFARowA2(
                        country_name=country_name,
                        country_code=country_code,
                        institution_name=inst_name,
                        institution_address=inst_addr,
                        zip_code=zip_code,
                        account_number=acct_num,
                        status=status,
                        opening_date=open_date,
                        peak_balance_inr=peak_inr,
                        closing_balance_inr=closing_inr,
                        nature_of_amount=nature,
                        amount_paid_credited_inr=amt_credited,
                        broker="INDMONEY",
                    )
                )
            continue

        if section == "A3_WAIT":
            if "name of the entity" in joined_low or "name of entity" in joined_low:
                section = "A3"
            continue
        if section == "A3":
            if not any(row) or len(row) < 12:
                continue
            entity_name = clean_csv_text(row[2])
            acq_date = safe_date(row[6])
            if not entity_name or not acq_date:
                continue
            tkr = resolve_ticker_from_company(entity_name) or entity_name[:6].upper()
            meta = lookup_entity_metadata(tkr, entity_name)
            norm_name = meta["name"] if meta["address"] != "Foreign Listed Entity Address Verify" else entity_name
            norm_addr = meta["address"] if meta["address"] != "Foreign Listed Entity Address Verify" else clean_csv_text(row[3])
            norm_zip = meta["zip"] if meta["address"] != "Foreign Listed Entity Address Verify" else clean_csv_text(row[4])
            norm_nature = meta["nature"] if meta["address"] != "Foreign Listed Entity Address Verify" else (clean_csv_text(row[5]) or "Listed Company")
            init_val = abs(parse_number(row[7]))
            peak_val = abs(parse_number(row[8]))
            close_val = abs(parse_number(row[9]))
            cred_val = abs(parse_number(row[10]))
            proc_val = abs(parse_number(row[11]))
            min_peak = max(close_val, proc_val)
            if peak_val < min_peak:
                bundle.warnings.append(
                    f"Adjusted INDmoney Schedule FA peak for {tkr} ({acq_date}) from ₹{peak_val:,.0f} to ₹{min_peak:,.0f} "
                    "so peak >= closing balance and gross sale proceeds."
                )
                peak_val = min_peak
            bundle.precomputed_fa_a3.append(
                ScheduleFARowA3(
                    country_name=clean_csv_text(row[0]).upper() or "UNITED STATES OF AMERICA",
                    country_code=_normalize_country_code(row[1]),
                    entity_name=clean_csv_text(norm_name),
                    entity_address=clean_csv_text(norm_addr),
                    zip_code=clean_csv_text(norm_zip),
                    nature_of_entity=norm_nature,
                    acquisition_date=acq_date,
                    initial_value_inr=init_val,
                    peak_value_inr=peak_val,
                    closing_balance_inr=close_val,
                    gross_amount_credited_inr=cred_val,
                    gross_proceeds_inr=proc_val,
                    ticker=tkr,
                    broker="INDMONEY",
                    account_id=acct_out.account_id if acct_out else "INDMONEY_US",
                )
            )

    if report_year:
        bundle.precomputed_fa_year = report_year
    return acct_out


def _parse_indmoney_sheet(
    sheet_name: str,
    rows: List[List[str]],
    source_name: str,
    bundle: StatementBundle,
) -> None:
    if not rows:
        return
    acct_id = _extract_indmoney_account_id(rows) or "INDMONEY_US"
    sname = sheet_name.lower()

    if "schedule fa" in sname:
        acct = _parse_indmoney_schedule_fa_sheet(rows, bundle)
        if acct:
            # Propagate exact Alpaca/DriveWealth account_id onto earlier parsed INDmoney records
            for d in bundle.dividends:
                if d.broker == "INDMONEY" and d.account_id == "INDMONEY_US":
                    d.account_id = acct.account_id
            for t in bundle.trades:
                if t.broker == "INDMONEY" and t.account_id == "INDMONEY_US":
                    t.account_id = acct.account_id
            bundle.accounts.append(acct)
        return

    if sname in ("schedule fsi", "schedule tr", "form 67"):
        return

    # Handle INDmoney's stacked 'US Stocks' sheet format first
    if _parse_indmoney_us_stocks_stacked(rows, source_name, bundle, acct_id):
        return

    # 1. Generic Capital Gains sheet (must have Sell/Sale Date)
    cg_hdr = find_table_header(
        rows,
        ["Buy Date", "Sell Date", "Sale Date", "Quantity", "Buy Price", "Sell Price", "Ticker", "Stock Name", "Symbol"],
        min_matches=3,
    )
    cg_has_sell_col = bool(
        cg_hdr
        and any(
            k in cg_hdr[1] or any(k in h for h in cg_hdr[1])
            for k in ("sell date", "sale date", "date of sale")
        )
    )
    if cg_hdr and cg_has_sell_col:
        h_idx, col_map = cg_hdr
        for row in rows[h_idx + 1:]:
            if not any(row):
                continue
            first = (row[0] or "").strip().lower()
            if first.startswith(("total", "grand total", "summary", "note")):
                continue
            buy_date = safe_date(pick_col(row, col_map, ["Buy Date", "Purchase Date", "Date of Purchase", "Acquisition Date"]))
            sell_date = safe_date(pick_col(row, col_map, ["Sell Date", "Sale Date", "Date of Sale"]))
            qty = abs(parse_number(pick_col(row, col_map, ["Quantity", "Qty", "Shares", "Units"])))
            if not sell_date or qty <= 0:
                continue
            sym = (
                pick_col(row, col_map, ["Symbol", "Ticker", "Stock Symbol"])
                or resolve_ticker_from_company(pick_col(row, col_map, ["Stock Name", "Company Name", "Security"]))
                or extract_ticker_from_description(pick_col(row, col_map, ["Stock Name", "Company Name", "Security"]))
                or "FOREIGN_EQ"
            ).upper()
            comp = clean_csv_text(pick_col(row, col_map, ["Stock Name", "Company Name", "Security"]) or sym)
            isin = pick_col(row, col_map, ["ISIN", "CUSIP"])
            buy_p_usd = abs(parse_number(pick_col(row, col_map, ["Buy Price (USD)", "Buy Price USD", "Purchase Price (USD)", "Buy Price"])))
            buy_val_usd = abs(parse_number(pick_col(row, col_map, ["Buy Value (USD)", "Buy Value USD", "Cost Basis (USD)", "Purchase Value (USD)", "Buy Value"])))
            sell_p_usd = abs(parse_number(pick_col(row, col_map, ["Sell Price (USD)", "Sell Price USD", "Sale Price (USD)", "Sell Price"])))
            sell_val_usd = abs(parse_number(pick_col(row, col_map, ["Sell Value (USD)", "Sell Value USD", "Sale Proceeds (USD)", "Proceeds (USD)", "Sell Value"])))
            fees_usd = abs(parse_number(pick_col(row, col_map, ["Brokerage (USD)", "Charges (USD)", "Fees (USD)", "Fees", "Charges"])))

            if buy_val_usd == 0 and buy_p_usd > 0:
                buy_val_usd = round(qty * buy_p_usd, 6)
            if buy_p_usd == 0 and buy_val_usd > 0:
                buy_p_usd = round(buy_val_usd / qty, 6)
            if sell_val_usd == 0 and sell_p_usd > 0:
                sell_val_usd = round(qty * sell_p_usd, 6)
            if sell_p_usd == 0 and sell_val_usd > 0:
                sell_p_usd = round(sell_val_usd / qty, 6)

            lot_id = f"INDLOT_{sym}_{buy_date or sell_date}_{qty}"
            if buy_date:
                bundle.trades.append(
                    TradeEvent(
                        date=buy_date,
                        trade_type="BUY",
                        ticker=sym,
                        company_name=comp,
                        quantity=qty,
                        price_per_unit=buy_p_usd,
                        gross_amount=buy_val_usd,
                        currency="USD",
                        broker="INDMONEY",
                        account_id=acct_id,
                        lot_id=lot_id,
                        isin=isin,
                        source_file=source_name,
                    )
                )
            bundle.trades.append(
                TradeEvent(
                    date=sell_date,
                    trade_type="SELL",
                    ticker=sym,
                    company_name=comp,
                    quantity=qty,
                    price_per_unit=sell_p_usd,
                    gross_amount=sell_val_usd,
                    fees=fees_usd,
                    currency="USD",
                    broker="INDMONEY",
                    account_id=acct_id,
                    lot_id=lot_id,
                    isin=isin,
                    source_file=source_name,
                )
            )
        return

    # 2. Dividends sheet
    div_hdr = find_table_header(
        rows,
        ["Gross Dividend", "Dividend", "Tax Withheld", "Withholding Tax", "TDS", "Pay Date", "Payment Date", "Record Date", "Date", "Symbol", "Ticker", "Stock Name"],
        min_matches=3,
    )
    if div_hdr and ("dividend" in sname or any("dividend" in c.lower() for c in rows[div_hdr[0]])):
        h_idx, col_map = div_hdr
        for row in rows[h_idx + 1:]:
            if not any(row):
                continue
            first = (row[0] or "").strip().lower()
            if first.startswith(("total", "grand total", "summary")):
                continue
            d_date = safe_date(
                pick_col(row, col_map, ["Payment Date", "Pay Date", "Dividend Date", "Date", "Record Date", "Ex Date"])
            )
            if not d_date:
                continue
            sym = (
                pick_col(row, col_map, ["Ticker", "Symbol", "Stock Symbol"])
                or resolve_ticker_from_company(pick_col(row, col_map, ["Stock Name", "Company Name", "Security"]))
                or extract_ticker_from_description(pick_col(row, col_map, ["Stock Name", "Company Name", "Security"]))
                or "FOREIGN_EQ"
            ).upper()
            comp = clean_csv_text(pick_col(row, col_map, ["Stock Name", "Company Name", "Security"]) or sym)
            gross = abs(parse_number(pick_col(row, col_map, ["Gross Dividend (USD)", "Gross Dividend USD", "Gross Amount (USD)", "Gross Dividend", "Dividend (USD)", "Dividend Amount", "Dividend"])))
            wht = abs(parse_number(pick_col(row, col_map, ["Tax Withheld (USD)", "Withholding Tax (USD)", "TDS (USD)", "Tax Deducted (USD)", "Tax Withheld", "Withholding Tax", "TDS"])))
            net = abs(parse_number(pick_col(row, col_map, ["Net Dividend (USD)", "Net Dividend USD", "Net Amount (USD)", "Net Dividend"])))
            if gross == 0 and net > 0:
                gross = round(net + wht, 6)
            if net == 0 and gross > 0:
                net = round(max(0.0, gross - wht), 6)
            if gross <= 0:
                continue
            bundle.dividends.append(
                DividendEvent(
                    date=d_date,
                    ticker=sym,
                    company_name=comp,
                    gross_amount=gross,
                    withholding_tax=wht,
                    net_amount=net,
                    currency="USD",
                    broker="INDMONEY",
                    account_id=acct_id,
                    isin=pick_col(row, col_map, ["ISIN", "CUSIP"]),
                    source_file=source_name,
                )
            )
        return

    # 3. Raw Trades / Orders sheet
    tr_hdr = find_table_header(
        rows,
        ["Order Type", "Side", "Type", "Trade Date", "Date", "Ticker", "Symbol", "Quantity", "Price"],
        min_matches=3,
    )
    if tr_hdr and any(k in " ".join(rows[tr_hdr[0]]).lower() for k in ("side", "order type", "transaction type", "buy/sell")):
        h_idx, col_map = tr_hdr
        for row in rows[h_idx + 1:]:
            if not any(row):
                continue
            t_date = safe_date(pick_col(row, col_map, ["Trade Date", "Execution Date", "Order Date", "Date"]))
            side = pick_col(row, col_map, ["Side", "Order Type", "Transaction Type", "Type", "Action"]).upper()
            qty = abs(parse_number(pick_col(row, col_map, ["Quantity", "Qty", "Shares", "Units"])))
            if not t_date or qty <= 0:
                continue
            ttype = "SELL" if "SELL" in side else ("BUY" if "BUY" in side else "")
            if not ttype:
                continue
            sym = (
                pick_col(row, col_map, ["Ticker", "Symbol"])
                or resolve_ticker_from_company(pick_col(row, col_map, ["Stock Name", "Company Name"]))
                or extract_ticker_from_description(pick_col(row, col_map, ["Stock Name", "Company Name"]))
                or "FOREIGN_EQ"
            ).upper()
            price = abs(parse_number(pick_col(row, col_map, ["Price (USD)", "Execution Price", "Price"])))
            amt = abs(parse_number(pick_col(row, col_map, ["Amount (USD)", "Gross Amount", "Total Value", "Value"])))
            fees = abs(parse_number(pick_col(row, col_map, ["Brokerage", "Fees", "Commission"])))
            bundle.trades.append(
                TradeEvent(
                    date=t_date,
                    trade_type=ttype,
                    ticker=sym,
                    company_name=clean_csv_text(pick_col(row, col_map, ["Stock Name", "Company Name"]) or sym),
                    quantity=qty,
                    price_per_unit=price if price else (round(amt / qty, 6) if amt else 0.0),
                    gross_amount=amt if amt else round(qty * price, 6),
                    fees=fees,
                    currency="USD",
                    broker="INDMONEY",
                    account_id=acct_id,
                    source_file=source_name,
                )
            )
        return

    # 4. Holdings / Schedule FA fallback sheet
    hold_hdr = find_table_header(
        rows,
        ["Ticker", "Symbol", "Stock Name", "Quantity", "Shares", "Buy Price", "Average Price", "Current Value", "Closing Balance", "Closing Value", "Initial Value"],
        min_matches=3,
    )
    if hold_hdr:
        h_idx, col_map = hold_hdr
        for row in rows[h_idx + 1:]:
            if not any(row):
                continue
            first = (row[0] or "").strip().lower()
            if first.startswith(("total", "grand total", "summary")):
                continue
            qty = abs(parse_number(pick_col(row, col_map, ["Quantity", "Shares", "Units", "Closing Quantity"])))
            if qty <= 0:
                continue
            sym = (
                pick_col(row, col_map, ["Ticker", "Symbol", "Stock Symbol"])
                or resolve_ticker_from_company(pick_col(row, col_map, ["Stock Name", "Company Name", "Name of Entity"]))
                or extract_ticker_from_description(pick_col(row, col_map, ["Stock Name", "Company Name", "Name of Entity"]))
                or "FOREIGN_EQ"
            ).upper()
            comp = clean_csv_text(pick_col(row, col_map, ["Stock Name", "Company Name", "Name of Entity"]) or sym)
            acq_date = safe_date(pick_col(row, col_map, ["Acquisition Date", "Buy Date", "Date of Acquiring", "Purchase Date"])) or ""
            cost_price = abs(parse_number(pick_col(row, col_map, ["Average Buy Price (USD)", "Buy Price (USD)", "Average Price", "Cost Price"])))
            cost_basis = abs(parse_number(pick_col(row, col_map, ["Invested Value (USD)", "Cost Basis (USD)", "Initial Value (USD)"])))
            close_price = abs(parse_number(pick_col(row, col_map, ["Current Price (USD)", "Closing Price (USD)", "Market Price"])))
            mkt_val = abs(parse_number(pick_col(row, col_map, ["Current Value (USD)", "Closing Value (USD)", "Market Value (USD)", "Closing Balance (USD)"])))
            if cost_basis == 0 and cost_price > 0:
                cost_basis = round(qty * cost_price, 6)
            if close_price == 0 and mkt_val > 0:
                close_price = round(mkt_val / qty, 6)
            bundle.holdings.append(
                HoldingSnapshot(
                    ticker=sym,
                    company_name=comp,
                    quantity=qty,
                    cost_basis=cost_basis,
                    cost_price=cost_price,
                    close_price=close_price,
                    market_value=mkt_val,
                    currency="USD",
                    broker="INDMONEY",
                    account_id=acct_id,
                    acquisition_date=acq_date,
                    isin=pick_col(row, col_map, ["ISIN", "CUSIP"]),
                    source_file=source_name,
                    is_end_snapshot=True,
                )
            )


def parse_indmoney_file(path_str: str, pdf_text: Optional[str] = None) -> StatementBundle:
    """Parse INDmoney US Stocks XLSX, CSV, or PDF export."""
    path = Path(path_str)
    bundle = StatementBundle(source_files=[str(path)])
    ext = path.suffix.lower()

    if ext in (".xlsx", ".xlsm"):
        sheets = read_xlsx_sheets(str(path))
        # Parse Schedule FA first if present so Alpaca account_id propagates cleanly
        ordered_names = sorted(sheets.keys(), key=lambda n: 0 if "schedule fa" in n.lower() else 1)
        for sheet_name in ordered_names:
            _parse_indmoney_sheet(sheet_name, sheets[sheet_name], f"{path.name}:{sheet_name}", bundle)
    elif ext in (".csv", ".tsv", ".txt"):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        delim = "\t" if ext == ".tsv" else ","
        rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), delimiter=delim)]
        _parse_indmoney_sheet(path.stem, rows, path.name, bundle)
    elif ext == ".pdf" and pdf_text is not None:
        lines = [ln.strip() for ln in pdf_text.splitlines() if ln.strip()]
        date_pat = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|\d{1,2}-[A-Za-z]{3}-\d{4})\b")
        for ln in lines:
            low = ln.lower()
            if "dividend" in low:
                m_d = date_pat.search(ln)
                nums = re.findall(r"\$?\d[\d,]*\.\d{2}", ln)
                if m_d and nums:
                    ev_d = safe_date(m_d.group(1))
                    if ev_d:
                        gross = parse_number(nums[0])
                        wht = parse_number(nums[1]) if len(nums) >= 2 else 0.0
                        sym = resolve_ticker_from_company(ln) or extract_ticker_from_description(ln) or "FOREIGN_EQ"
                        bundle.dividends.append(
                            DividendEvent(
                                date=ev_d,
                                ticker=sym,
                                company_name=sym,
                                gross_amount=gross,
                                withholding_tax=wht,
                                net_amount=max(0.0, gross - wht),
                                currency="USD",
                                broker="INDMONEY",
                                account_id="INDMONEY_US",
                                source_file=path.name,
                            )
                        )
        if not bundle.dividends and not bundle.trades and not bundle.holdings:
            bundle.warnings.append(
                f"INDmoney PDF {path.name}: limited structured data extracted; export Excel (.xlsx) from INDmoney Tax Centre for best results."
            )

    if not bundle.accounts:
        acct_ids = sorted(
            {x.account_id for x in bundle.dividends + bundle.trades + bundle.holdings if x.account_id}
        ) or ["INDMONEY_US"]
        for aid in acct_ids:
            bundle.accounts.append(_make_indmoney_account(aid))
    else:
        # Propagate resolved Alpaca/DriveWealth account_id onto records parsed after/before Schedule FA sheet
        real_id = bundle.accounts[0].account_id
        for item in bundle.dividends + bundle.trades + bundle.holdings:
            if item.broker == "INDMONEY" and item.account_id == "INDMONEY_US":
                item.account_id = real_id
    return bundle
