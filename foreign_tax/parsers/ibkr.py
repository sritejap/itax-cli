"""Parser for Interactive Brokers (IBKR) Activity Statement CSV, Flex XML, Flex CSV, and PDF."""

import csv
import datetime
import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..models import (
    BrokerAccount,
    CashBalancePoint,
    DividendEvent,
    HoldingSnapshot,
    StatementBundle,
    TradeEvent,
)
from .utils import (
    BROKER_DEFAULTS,
    clean_csv_text,
    extract_isin_from_description,
    extract_ticker_from_description,
    parse_number,
    safe_date,
)


def _make_ibkr_account(account_id: str, opening_date: str = "", base_currency: str = "USD") -> BrokerAccount:
    d = BROKER_DEFAULTS["IBKR"]
    return BrokerAccount(
        broker="IBKR",
        account_id=account_id or "IBKR_ACCOUNT",
        institution_name=d["institution_name"],
        institution_address=d["institution_address"],
        institution_zip=d["institution_zip"],
        country_name=d["country_name"],
        country_code=d["country_code"],
        opening_date=opening_date,
        ownership_status="OWNER",
        base_currency=base_currency or "USD",
    )


def _match_wht_to_dividends(
    dividends: List[DividendEvent],
    wht_rows: List[Tuple[str, str, str, float, str]],
    bundle: StatementBundle,
) -> None:
    """Attach (ticker, date, currency, wht_amount_signed_negative_is_deduction, desc) to dividends."""
    # In IBKR Withholding Tax, -6.25 means $6.25 tax withheld; +6.25 means tax refund/reversal.
    for ticker, w_date, curr, raw_amt, desc in wht_rows:
        tax_deducted = -raw_amt  # positive when tax was withheld
        # 1. Exact ticker + date + currency match
        candidates = [
            d for d in dividends
            if d.ticker == ticker and d.date == w_date and d.currency == curr
        ]
        # 2. Same ticker + currency within +/- 7 days
        if not candidates and ticker:
            w_dt = datetime.date.fromisoformat(w_date)
            near = []
            for d in dividends:
                if d.ticker == ticker and d.currency == curr:
                    diff = abs((datetime.date.fromisoformat(d.date) - w_dt).days)
                    if diff <= 7:
                        near.append((diff, d))
            near.sort(key=lambda x: x[0])
            candidates = [x[1] for x in near]

        if candidates:
            # Attribute proportionally if multiple dividend entries on same ticker/date
            total_gross = sum(max(0.0, c.gross_amount) for c in candidates)
            if total_gross > 0 and len(candidates) > 1:
                for c in candidates:
                    share = max(0.0, c.gross_amount) / total_gross
                    c.withholding_tax = round(c.withholding_tax + tax_deducted * share, 6)
            else:
                candidates[0].withholding_tax = round(candidates[0].withholding_tax + tax_deducted, 6)
        else:
            bundle.warnings.append(
                f"IBKR unmatched withholding tax row on {w_date} ({ticker or 'UNKNOWN'} {curr} {raw_amt}): {desc}"
            )

    for d in dividends:
        d.net_amount = round(d.gross_amount - d.withholding_tax, 6)


def parse_ibkr_activity_csv(path_str: str) -> StatementBundle:
    """Parse standard multi-section IBKR Activity Statement CSV."""
    path = Path(path_str)
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))

    bundle = StatementBundle(source_files=[str(path)])
    section_headers: Dict[str, List[str]] = {}
    account_id = ""
    base_currency = "USD"
    inst_meta: Dict[str, Dict[str, str]] = {}  # symbol -> {description, isin, country}
    wht_rows: List[Tuple[str, str, str, float, str]] = []
    statement_period_end = ""
    pending_cash_points: List[Tuple[str, float, str]] = []
    max_date_seen = ""

    def _track_date(d_str: Optional[str]) -> Optional[str]:
        nonlocal max_date_seen
        if d_str and d_str > max_date_seen:
            max_date_seen = d_str
        return d_str

    for row in reader:
        if len(row) < 3:
            continue
        section = row[0].strip()
        row_type = row[1].strip()

        if row_type == "Header":
            section_headers[section] = [c.strip() for c in row[2:]]
            continue
        if row_type != "Data":
            continue

        hdr = section_headers.get(section, [])
        vals = row[2:]
        record = {hdr[i]: vals[i].strip() for i in range(min(len(hdr), len(vals))) if hdr[i]}

        if section == "Statement":
            field_name = vals[0].strip() if len(vals) >= 1 else ""
            # Rejoin in case period string like "January 1, 2026 - December 31, 2026" was unquoted
            field_val = ", ".join(v.strip() for v in vals[1:] if v.strip())
            if "Period" in field_name and "-" in field_val:
                parts = [p.strip() for p in field_val.split("-")]
                d_end = safe_date(parts[-1])
                if d_end:
                    statement_period_end = d_end

        elif section == "Account Information":
            fn = record.get("Field Name", "")
            fv = record.get("Field Value", "")
            if fn in ("Account", "Account Number", "Account ID"):
                account_id = fv
            elif fn in ("Base Currency",):
                base_currency = fv or "USD"

        elif section == "Financial Instrument Information":
            sym = record.get("Symbol", "").upper()
            if sym:
                isin = record.get("Security ID", "") or record.get("ISIN", "")
                desc = record.get("Description", "") or sym
                inst_meta[sym] = {
                    "description": clean_csv_text(desc),
                    "isin": isin if re.match(r"^[A-Z]{2}[A-Z0-9]{9}\d$", isin) else "",
                    "issuer_country": record.get("Listing Exch", "") or record.get("Country", ""),
                }

        elif section == "Dividends":
            curr = record.get("Currency", "USD").upper()
            if curr in ("TOTAL", "TOTAL IN USD", "TOTAL IN INR", "") or "total" in curr.lower():
                continue
            d_date = _track_date(safe_date(record.get("Date", "")))
            desc = record.get("Description", "")
            amt = parse_number(record.get("Amount", "0"))
            if not d_date or amt == 0:
                continue
            ticker = extract_ticker_from_description(desc)
            isin = extract_isin_from_description(desc) or inst_meta.get(ticker, {}).get("isin", "")
            comp = inst_meta.get(ticker, {}).get("description", "") or ticker or clean_csv_text(desc)
            bundle.dividends.append(
                DividendEvent(
                    date=d_date,
                    ticker=ticker,
                    company_name=comp,
                    gross_amount=amt,
                    currency=curr,
                    broker="IBKR",
                    account_id=account_id,
                    isin=isin,
                    issuer_country=(isin[:2] if len(isin) >= 2 else "US"),
                    description=desc,
                    source_file=path.name,
                )
            )

        elif section == "Withholding Tax":
            curr = record.get("Currency", "USD").upper()
            if curr in ("TOTAL", "") or "total" in curr.lower():
                continue
            w_date = _track_date(safe_date(record.get("Date", "")))
            desc = record.get("Description", "")
            amt = parse_number(record.get("Amount", "0"))
            if not w_date or amt == 0:
                continue
            ticker = extract_ticker_from_description(desc)
            wht_rows.append((ticker, w_date, curr, amt, desc))

        elif section == "Trades":
            disc = record.get("DataDiscriminator", "Order")
            if disc and disc not in ("Order", "Trade"):
                continue
            asset_cat = record.get("Asset Category", "")
            if asset_cat and not any(k in asset_cat.lower() for k in ("stock", "equity", "etf", "fund")):
                continue
            curr = record.get("Currency", "USD").upper()
            sym = record.get("Symbol", "").strip().upper()
            t_date = _track_date(safe_date(record.get("Date/Time", "") or record.get("TradeDate", "")))
            qty_raw = parse_number(record.get("Quantity", "0"))
            price = parse_number(record.get("T. Price", "") or record.get("Price", "0"))
            proceeds = parse_number(record.get("Proceeds", "0"))
            comm = abs(parse_number(record.get("Comm/Fee", "") or record.get("Comm in USD", "0")))
            if not sym or not t_date or qty_raw == 0:
                continue
            trade_type = "BUY" if qty_raw > 0 else "SELL"
            qty = abs(qty_raw)
            gross = abs(proceeds) if proceeds != 0 else round(qty * price, 6)
            if price == 0 and qty > 0:
                price = round(gross / qty, 6)
            meta = inst_meta.get(sym, {})
            isin = meta.get("isin", "")
            bundle.trades.append(
                TradeEvent(
                    date=t_date,
                    trade_type=trade_type,
                    ticker=sym,
                    company_name=meta.get("description", sym),
                    quantity=qty,
                    price_per_unit=price,
                    gross_amount=gross,
                    fees=comm,
                    currency=curr,
                    broker="IBKR",
                    account_id=account_id,
                    isin=isin,
                    issuer_country=(isin[:2] if len(isin) >= 2 else "US"),
                    description=f"IBKR {trade_type} {sym}",
                    source_file=path.name,
                )
            )

        elif section == "Corporate Actions":
            desc = record.get("Description", "")
            ca_date = _track_date(safe_date(record.get("Report Date", "") or record.get("Date/Time", "")))
            qty_delta = parse_number(record.get("Quantity", "0"))
            curr = (record.get("Currency") or "USD").upper()
            if ca_date and desc:
                m_split = re.search(r"Split\s+(\d+(?:\.\d+)?)\s+for\s+(\d+(?:\.\d+)?)", desc, re.IGNORECASE)
                if m_split:
                    num = float(m_split.group(1))
                    den = float(m_split.group(2))
                    ratio = num / den if den > 0 else 1.0
                    sym = extract_ticker_from_description(desc)
                    isin = extract_isin_from_description(desc) or inst_meta.get(sym, {}).get("isin", "")
                    if sym and ratio != 1.0:
                        bundle.trades.append(
                            TradeEvent(
                                date=ca_date,
                                trade_type="SPLIT",
                                ticker=sym,
                                company_name=inst_meta.get(sym, {}).get("description", sym),
                                quantity=abs(qty_delta),
                                price_per_unit=0.0,
                                gross_amount=0.0,
                                currency=curr,
                                broker="IBKR",
                                account_id=account_id,
                                isin=isin,
                                split_ratio=ratio,
                                description=desc,
                                source_file=path.name,
                            )
                        )

        elif section == "Open Positions":
            disc = record.get("DataDiscriminator", "Summary")
            if disc and disc not in ("Summary", ""):
                continue
            asset_cat = record.get("Asset Category", "")
            if asset_cat and not any(k in asset_cat.lower() for k in ("stock", "equity", "etf", "fund")):
                continue
            sym = record.get("Symbol", "").strip().upper()
            qty = parse_number(record.get("Quantity", "0"))
            if not sym or qty == 0:
                continue
            curr = record.get("Currency", "USD").upper()
            cost_price = parse_number(record.get("Cost Price", "0"))
            cost_basis = parse_number(record.get("Cost Basis", "0"))
            close_price = parse_number(record.get("Close Price", "0"))
            val = parse_number(record.get("Value", "0"))
            meta = inst_meta.get(sym, {})
            isin = meta.get("isin", "")
            bundle.holdings.append(
                HoldingSnapshot(
                    ticker=sym,
                    company_name=meta.get("description", sym),
                    quantity=qty,
                    cost_basis=cost_basis,
                    cost_price=cost_price,
                    close_price=close_price,
                    market_value=val,
                    currency=curr,
                    broker="IBKR",
                    account_id=account_id,
                    as_of_date=statement_period_end,
                    isin=isin,
                    issuer_country=(isin[:2] if len(isin) >= 2 else "US"),
                    source_file=path.name,
                    is_end_snapshot=True,
                )
            )

        elif section == "Cash Report":
            summary_label = record.get("Currency Summary", "")
            curr = record.get("Currency", "").upper()
            total_val = parse_number(record.get("Total", "0"))
            if curr and summary_label in ("Ending Cash", "Ending Settled Cash"):
                resolved_curr = base_currency if curr == "BASE CURRENCY SUMMARY" else curr
                pending_cash_points.append((resolved_curr, total_val, summary_label))

    cash_date = statement_period_end or max_date_seen
    if cash_date and pending_cash_points:
        # Prefer specific currency cash rows if present; otherwise use Base Currency Summary
        for resolved_curr, total_val, label in pending_cash_points:
            bundle.cash_points.append(
                CashBalancePoint(
                    date=cash_date,
                    balance=total_val,
                    currency=resolved_curr,
                    broker="IBKR",
                    account_id=account_id,
                    label=label,
                )
            )

    if not account_id:
        account_id = "IBKR_ACCOUNT"
    for d in bundle.dividends:
        if not d.account_id:
            d.account_id = account_id
    for t in bundle.trades:
        if not t.account_id:
            t.account_id = account_id
    for h in bundle.holdings:
        if not h.account_id:
            h.account_id = account_id
    for c in bundle.cash_points:
        if not c.account_id:
            c.account_id = account_id

    _match_wht_to_dividends(bundle.dividends, wht_rows, bundle)
    bundle.accounts.append(_make_ibkr_account(account_id, base_currency=base_currency))
    return bundle


def parse_ibkr_flex_xml(path_str: str) -> StatementBundle:
    """Parse IBKR Activity Flex Query XML."""
    path = Path(path_str)
    root = ET.fromstring(path.read_text(encoding="utf-8-sig", errors="replace"))
    bundle = StatementBundle(source_files=[str(path)])

    for stmt in root.iter("FlexStatement"):
        account_id = stmt.attrib.get("accountId", "IBKR_ACCOUNT")
        acct_elem = stmt.find("AccountInformation")
        base_curr = "USD"
        opening_date = ""
        if acct_elem is not None:
            account_id = acct_elem.attrib.get("accountId", account_id)
            base_curr = acct_elem.attrib.get("currency", "USD")
            opening_date = safe_date(acct_elem.attrib.get("dateOpened", "")) or ""

        bundle.accounts.append(_make_ibkr_account(account_id, opening_date=opening_date, base_currency=base_curr))

        wht_rows: List[Tuple[str, str, str, float, str]] = []
        div_list: List[DividendEvent] = []

        for ct in stmt.iter("CashTransaction"):
            ctype = ct.attrib.get("type", "")
            d_date = safe_date(ct.attrib.get("settleDate", "") or ct.attrib.get("dateTime", "") or ct.attrib.get("reportDate", ""))
            if not d_date:
                continue
            curr = (ct.attrib.get("currency") or "USD").upper()
            amt = parse_number(ct.attrib.get("amount", "0"))
            sym = (ct.attrib.get("symbol") or "").strip().upper()
            desc = ct.attrib.get("description", "")
            isin = ct.attrib.get("isin", "")
            if not sym:
                sym = extract_ticker_from_description(desc)
            if ctype in ("Dividends", "Payment In Lieu Of Dividends"):
                div_list.append(
                    DividendEvent(
                        date=d_date,
                        ticker=sym,
                        company_name=clean_csv_text(ct.attrib.get("listingExchange", "") or sym),
                        gross_amount=amt,
                        currency=curr,
                        broker="IBKR",
                        account_id=account_id,
                        isin=isin,
                        issuer_country=(isin[:2] if len(isin) >= 2 else "US"),
                        description=desc,
                        source_file=path.name,
                    )
                )
            elif ctype == "Withholding Tax":
                wht_rows.append((sym, d_date, curr, amt, desc))

        _match_wht_to_dividends(div_list, wht_rows, bundle)
        bundle.dividends.extend(div_list)

        for tr in stmt.iter("Trade"):
            asset_cat = tr.attrib.get("assetCategory", "STK")
            if asset_cat not in ("STK", "ETF", "FUND", "Stocks", ""):
                continue
            sym = (tr.attrib.get("symbol") or "").strip().upper()
            t_date = safe_date(tr.attrib.get("tradeDate", "") or tr.attrib.get("dateTime", ""))
            qty_raw = parse_number(tr.attrib.get("quantity", "0"))
            price = parse_number(tr.attrib.get("tradePrice", "0"))
            proceeds = parse_number(tr.attrib.get("proceeds", "0"))
            comm = abs(parse_number(tr.attrib.get("ibCommission", "0")))
            curr = (tr.attrib.get("currency") or "USD").upper()
            isin = tr.attrib.get("isin", "")
            if not sym or not t_date or qty_raw == 0:
                continue
            ttype = "BUY" if qty_raw > 0 else "SELL"
            qty = abs(qty_raw)
            gross = abs(proceeds) if proceeds != 0 else round(qty * price, 6)
            bundle.trades.append(
                TradeEvent(
                    date=t_date,
                    trade_type=ttype,
                    ticker=sym,
                    company_name=clean_csv_text(tr.attrib.get("description", sym)),
                    quantity=qty,
                    price_per_unit=price if price else round(gross / qty, 6),
                    gross_amount=gross,
                    fees=comm,
                    currency=curr,
                    broker="IBKR",
                    account_id=account_id,
                    isin=isin,
                    issuer_country=(isin[:2] if len(isin) >= 2 else "US"),
                    source_file=path.name,
                )
            )

        for op in stmt.iter("OpenPosition"):
            asset_cat = op.attrib.get("assetCategory", "STK")
            if asset_cat not in ("STK", "ETF", "FUND", "Stocks", ""):
                continue
            sym = (op.attrib.get("symbol") or "").strip().upper()
            qty = parse_number(op.attrib.get("position", "0") or op.attrib.get("quantity", "0"))
            if not sym or qty == 0:
                continue
            bundle.holdings.append(
                HoldingSnapshot(
                    ticker=sym,
                    company_name=clean_csv_text(op.attrib.get("description", sym)),
                    quantity=qty,
                    cost_basis=parse_number(op.attrib.get("costBasisMoney", "0")),
                    cost_price=parse_number(op.attrib.get("costBasisPrice", "0")),
                    close_price=parse_number(op.attrib.get("markPrice", "0")),
                    market_value=parse_number(op.attrib.get("positionValue", "0")),
                    currency=(op.attrib.get("currency") or "USD").upper(),
                    broker="IBKR",
                    account_id=account_id,
                    as_of_date=safe_date(op.attrib.get("reportDate", "")) or "",
                    isin=op.attrib.get("isin", ""),
                    source_file=path.name,
                )
            )

        for eq in stmt.iter("EquitySummaryByReportDateInBase"):
            r_date = safe_date(eq.attrib.get("reportDate", ""))
            total_eq = parse_number(eq.attrib.get("total", "0"))
            cash_val = parse_number(eq.attrib.get("cash", "0"))
            if r_date:
                bundle.cash_points.append(
                    CashBalancePoint(
                        date=r_date,
                        balance=total_eq if total_eq > 0 else cash_val,
                        currency=base_curr,
                        broker="IBKR",
                        account_id=account_id,
                        label="EquitySummaryTotal",
                    )
                )

    return bundle


def parse_ibkr_pdf_text(text: str, source_name: str) -> StatementBundle:
    """Best-effort parser for IBKR Activity Statement PDF extracted text."""
    bundle = StatementBundle(source_files=[source_name])
    acct_m = re.search(r"\b([DU]\d{6,10})\b", text)
    account_id = acct_m.group(1) if acct_m else "IBKR_PDF"
    bundle.accounts.append(_make_ibkr_account(account_id))

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    section = ""
    wht_rows: List[Tuple[str, str, str, float, str]] = []

    for ln in lines:
        low = ln.lower()
        if low in ("dividends", "withholding tax", "trades", "open positions"):
            section = low
            continue
        if low.startswith("total"):
            continue
        # Look for date patterns like YYYY-MM-DD
        m_date = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", ln)
        if section == "dividends" and m_date:
            amt_m = re.search(r"(-?\d[\d,]*\.\d{2})\s*$", ln)
            if amt_m:
                amt = parse_number(amt_m.group(1))
                ticker = extract_ticker_from_description(ln)
                bundle.dividends.append(
                    DividendEvent(
                        date=m_date.group(1),
                        ticker=ticker,
                        company_name=ticker or "IBKR Equity",
                        gross_amount=amt,
                        currency="USD",
                        broker="IBKR",
                        account_id=account_id,
                        description=ln,
                        source_file=source_name,
                    )
                )
        elif section == "withholding tax" and m_date:
            amt_m = re.search(r"(-?\d[\d,]*\.\d{2})\s*$", ln)
            if amt_m:
                amt = parse_number(amt_m.group(1))
                ticker = extract_ticker_from_description(ln)
                wht_rows.append((ticker, m_date.group(1), "USD", amt, ln))

    _match_wht_to_dividends(bundle.dividends, wht_rows, bundle)
    if not bundle.dividends and not bundle.trades:
        bundle.warnings.append(
            f"IBKR PDF {source_name}: limited structured data extracted; export Activity Statement CSV for full fidelity."
        )
    return bundle
