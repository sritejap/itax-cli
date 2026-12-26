"""Generic normalized CSV parser and auto-detecting dispatcher across all brokers."""

import csv
import io
import tempfile
import zipfile
from pathlib import Path
from typing import List, Optional

from ..models import (
    BrokerAccount,
    DividendEvent,
    HoldingSnapshot,
    StatementBundle,
    TradeEvent,
)
from ..readers.xlsx_reader import read_xlsx_sheets
from .ibkr import parse_ibkr_activity_csv, parse_ibkr_flex_xml
from .indmoney import parse_indmoney_file
from .morgan_stanley import (
    parse_morgan_stanley_bundle,
    parse_morgan_stanley_file,
)
from .utils import BROKER_DEFAULTS, clean_csv_text, parse_number, safe_date


CANONICAL_CSV_HEADERS = [
    "type",
    "date",
    "ticker",
    "quantity",
    "price",
    "gross_amount",
    "fees",
    "withholding_tax",
    "currency",
    "account_id",
    "broker",
    "company_name",
    "isin",
    "lot_id",
    "split_ratio",
    "stc_hint",
    "preferred_acq_date",
    "close_price",
    "as_of_date",
    "opening_date",
    "ownership_status",
    "institution_name",
    "institution_address",
    "institution_zip",
    "description",
]


def parse_generic_csv(path_str: str) -> StatementBundle:
    """Parse canonical itax CSV (see docs/CSV_FORMAT.md)."""
    path = Path(path_str)
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    bundle = StatementBundle(source_files=[str(path)])
    seen_accts = {}

    valid_types = {
        "DIVIDEND", "DIV",
        "BUY", "SELL", "VEST", "ESPP_PURCHASE", "DRIP", "SELL_TO_COVER", "TRANSFER_IN", "SPLIT",
        "HOLDING", "POSITION",
        "CASH",
    }

    for row_num, row in enumerate(reader, start=2):
        norm = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        if not any(norm.values()):
            continue
        ev_type = norm.get("type", "").upper()
        if ev_type not in valid_types:
            bundle.warnings.append(f"{path.name} row {row_num}: skipped unknown type '{ev_type}'.")
            continue

        ev_date = safe_date(norm.get("date", ""))
        ticker = norm.get("ticker", "").upper() or "FOREIGN_EQ"
        curr = (norm.get("currency") or "USD").upper()
        broker = (norm.get("broker") or "GENERIC").upper()
        acct_id = norm.get("account_id") or f"{broker}_ACCOUNT"
        comp = clean_csv_text(norm.get("company_name") or ticker)
        isin = norm.get("isin", "").upper()
        lot_id = norm.get("lot_id", "")
        desc = norm.get("description", "")

        if (broker, acct_id) not in seen_accts:
            bmeta = BROKER_DEFAULTS.get(broker, BROKER_DEFAULTS["IBKR"])
            own_raw = (norm.get("ownership_status") or "OWNER").upper()
            own_status = own_raw if own_raw in ("OWNER", "BENEFICIAL_OWNER", "BENIFICIARY") else "OWNER"
            seen_accts[(broker, acct_id)] = BrokerAccount(
                broker=broker,
                account_id=acct_id,
                institution_name=clean_csv_text(norm.get("institution_name") or bmeta["institution_name"]),
                institution_address=clean_csv_text(norm.get("institution_address") or bmeta["institution_address"]),
                institution_zip=clean_csv_text(norm.get("institution_zip") or bmeta["institution_zip"]),
                country_name=bmeta["country_name"],
                country_code=bmeta["country_code"],
                opening_date=safe_date(norm.get("opening_date", "")) or "",
                ownership_status=own_status,
                base_currency=curr,
            )

        if ev_type in ("DIVIDEND", "DIV"):
            if not ev_date:
                bundle.warnings.append(f"{path.name} row {row_num}: skipped {ev_type} with missing/invalid date.")
                continue
            gross = abs(parse_number(norm.get("gross_amount", "0")))
            wht = abs(parse_number(norm.get("withholding_tax", "0")))
            if gross > 0:
                bundle.dividends.append(
                    DividendEvent(
                        date=ev_date,
                        ticker=ticker,
                        company_name=comp,
                        gross_amount=gross,
                        withholding_tax=wht,
                        net_amount=max(0.0, gross - wht),
                        currency=curr,
                        broker=broker,
                        account_id=acct_id,
                        isin=isin,
                        description=desc,
                        source_file=path.name,
                    )
                )
        elif ev_type == "CASH":
            if not ev_date:
                bundle.warnings.append(f"{path.name} row {row_num}: skipped CASH with missing/invalid date.")
                continue
            bal = parse_number(norm.get("gross_amount", "") or norm.get("price", "0"))
            from ..models import CashBalancePoint
            bundle.cash_points.append(
                CashBalancePoint(
                    date=ev_date,
                    balance=bal,
                    currency=curr,
                    broker=broker,
                    account_id=acct_id,
                    label=desc or "Cash",
                )
            )
        elif ev_type == "SPLIT":
            if not ev_date:
                bundle.warnings.append(f"{path.name} row {row_num}: skipped SPLIT with missing/invalid date.")
                continue
            ratio = parse_number(norm.get("split_ratio", "") or norm.get("quantity", "1"), 1.0)
            if ratio > 0 and ratio != 1.0:
                bundle.trades.append(
                    TradeEvent(
                        date=ev_date,
                        trade_type="SPLIT",
                        ticker=ticker,
                        company_name=comp,
                        quantity=abs(parse_number(norm.get("quantity", "0"))),
                        price_per_unit=0.0,
                        gross_amount=0.0,
                        currency=curr,
                        broker=broker,
                        account_id=acct_id,
                        isin=isin,
                        split_ratio=ratio,
                        description=desc,
                        source_file=path.name,
                    )
                )
        elif ev_type in ("BUY", "SELL", "VEST", "ESPP_PURCHASE", "DRIP", "SELL_TO_COVER", "TRANSFER_IN"):
            if not ev_date:
                bundle.warnings.append(f"{path.name} row {row_num}: skipped {ev_type} with missing/invalid date.")
                continue
            qty = abs(parse_number(norm.get("quantity", "0")))
            price = abs(parse_number(norm.get("price", "0")))
            gross = abs(parse_number(norm.get("gross_amount", "0"))) or round(qty * price, 6)
            fees = abs(parse_number(norm.get("fees", "0")))
            stc_hint = abs(parse_number(norm.get("stc_hint", "0")))
            pref_acq = safe_date(norm.get("preferred_acq_date", "")) or ""
            if qty > 0:
                bundle.trades.append(
                    TradeEvent(
                        date=ev_date,
                        trade_type=ev_type,
                        ticker=ticker,
                        company_name=comp,
                        quantity=qty,
                        price_per_unit=price if price else round(gross / qty, 6),
                        gross_amount=gross,
                        fees=fees,
                        currency=curr,
                        broker=broker,
                        account_id=acct_id,
                        lot_id=lot_id,
                        isin=isin,
                        description=desc,
                        is_rsu_or_espp=ev_type in ("VEST", "ESPP_PURCHASE", "SELL_TO_COVER"),
                        preferred_acq_date=pref_acq,
                        stc_hint=stc_hint,
                        source_file=path.name,
                    )
                )
        elif ev_type in ("HOLDING", "POSITION"):
            qty = abs(parse_number(norm.get("quantity", "0")))
            if qty > 0:
                bundle.holdings.append(
                    HoldingSnapshot(
                        ticker=ticker,
                        company_name=comp,
                        quantity=qty,
                        cost_basis=abs(parse_number(norm.get("gross_amount", "0"))),
                        cost_price=abs(parse_number(norm.get("price", "0"))),
                        close_price=abs(parse_number(norm.get("close_price", "0"))),
                        currency=curr,
                        broker=broker,
                        account_id=acct_id,
                        acquisition_date=ev_date or "",
                        as_of_date=safe_date(norm.get("as_of_date", "")) or "",
                        isin=isin,
                        lot_id=lot_id,
                        source_file=path.name,
                        is_end_snapshot=bool(norm.get("as_of_date", "")),
                    )
                )

    bundle.accounts.extend(seen_accts.values())
    return bundle


def _is_shareworks_bundle_names(names: List[str]) -> bool:
    low = " ".join(n.lower() for n in names)
    return any(
        k in low for k in ("rsu releases.csv", "share holdings.csv", "sales - sell-to-cover", "sales - long shares")
    )


def _parse_zip_file(path: Path, broker_hint: str = "auto") -> StatementBundle:
    with zipfile.ZipFile(path, "r") as zf:
        members = [m for m in zf.namelist() if not m.endswith("/") and not Path(m).name.startswith(".")]
        if _is_shareworks_bundle_names(members):
            csv_items = []
            for m in members:
                if m.lower().endswith(".csv"):
                    txt = zf.read(m).decode("utf-8-sig", errors="replace")
                    csv_items.append((Path(m).name, txt))
            return parse_morgan_stanley_bundle(csv_items, path.name)

        bundles: List[StatementBundle] = []
        with tempfile.TemporaryDirectory() as tmp:
            for m in members:
                if Path(m).suffix.lower() in (".csv", ".xlsx", ".xlsm", ".xml", ".pdf", ".tsv"):
                    out_p = Path(tmp) / Path(m).name
                    out_p.write_bytes(zf.read(m))
                    bundles.append(detect_and_parse(str(out_p), broker_hint=broker_hint))
        return merge_bundles(bundles)


OUTPUT_FILENAMES_TO_SKIP = {
    "schedule_fa_table_a2.csv",
    "schedule_fa_table_a3.csv",
    "dividends_ttbr.csv",
    "capital_gains.csv",
}


def _is_itax_output_dir(dir_path: Path) -> bool:
    return (dir_path / "advance_tax_summary.json").exists() or (dir_path / "schedule_fa_payload.json").exists()


def _parse_directory(dir_path: Path, broker_hint: str = "auto", skip_dirs: Optional[set] = None) -> StatementBundle:
    resolved_dir = dir_path.resolve()
    if skip_dirs and resolved_dir in skip_dirs:
        return StatementBundle()
    if _is_itax_output_dir(dir_path):
        return StatementBundle()

    entries = sorted(p for p in dir_path.iterdir() if not p.name.startswith("."))
    file_names = [p.name for p in entries if p.is_file()]
    if _is_shareworks_bundle_names(file_names):
        csv_items = [
            (p.name, p.read_text(encoding="utf-8-sig", errors="replace"))
            for p in entries
            if p.is_file() and p.suffix.lower() == ".csv"
        ]
        return parse_morgan_stanley_bundle(csv_items, dir_path.name)

    # Deduplicate when a folder + .zip + .pdf share the same base stem (incl. " (1)" browser duplicate suffixes)
    import re
    dir_stems = {p.name for p in entries if p.is_dir()}
    zip_stems = {p.stem for p in entries if p.is_file() and p.suffix.lower() == ".zip"}
    structured_stems = dir_stems | zip_stems

    def _base_stem(stem: str) -> str:
        return re.sub(r"\s*\(\d+\)$", "", stem).strip()

    bundles: List[StatementBundle] = []
    for p in entries:
        if p.is_dir():
            bundles.append(_parse_directory(p, broker_hint=broker_hint, skip_dirs=skip_dirs))
        elif p.is_file():
            ext = p.suffix.lower()
            if p.name.lower() in OUTPUT_FILENAMES_TO_SKIP:
                continue
            if ext == ".zip" and _base_stem(p.stem) in dir_stems:
                continue
            if ext == ".pdf" and _base_stem(p.stem) in structured_stems:
                continue
            if ext in (".csv", ".xlsx", ".xlsm", ".xml", ".zip", ".pdf", ".tsv"):
                bundles.append(detect_and_parse(str(p), broker_hint=broker_hint, skip_dirs=skip_dirs))

    return merge_bundles(bundles)


def detect_and_parse(path_str: str, broker_hint: str = "auto", skip_dirs: Optional[set] = None) -> StatementBundle:
    """Detect broker and file type (file, .zip, or directory), then parse into a StatementBundle."""
    path = Path(path_str)
    if not path.exists():
        raise FileNotFoundError(f"Statement file or directory not found: {path}")

    if path.is_dir():
        return _parse_directory(path, broker_hint=broker_hint, skip_dirs=skip_dirs)

    ext = path.suffix.lower()
    if ext == ".zip":
        return _parse_zip_file(path, broker_hint=broker_hint)
    hint = (broker_hint or "auto").strip().lower()
    fname_low = path.name.lower()

    if hint == "generic":
        return parse_generic_csv(str(path))

    if ext == ".xml":
        return parse_ibkr_flex_xml(str(path))

    if ext == ".pdf":
        return StatementBundle(
            source_files=[str(path)],
            warnings=[
                f"Skipped PDF {path.name}: itax is CSV-first (no PDF scraping). "
                "Export CSV/XLSX from your broker, or convert the PDF to canonical itax CSV (see docs/CSV_FORMAT.md)."
            ],
        )

    if ext in (".xlsx", ".xlsm"):
        if hint == "indmoney" or "indmoney" in fname_low or "drivewealth" in fname_low:
            return parse_indmoney_file(str(path))
        if hint in ("ms", "morgan_stanley", "etrade") or any(
            k in fname_low for k in ("morgan", "stockplan", "shareworks", "etrade", "rsu", "espp")
        ):
            return parse_morgan_stanley_file(str(path))
        # Inspect sheet names & top cells
        sheets = read_xlsx_sheets(str(path))
        probe_text = " ".join(sheets.keys()).lower()
        for rows in sheets.values():
            probe_text += " " + " ".join(" ".join(r) for r in rows[:6]).lower()
        if any(k in probe_text for k in ("indmoney", "drivewealth", "alpaca", "buy value", "sell value")):
            return parse_indmoney_file(str(path))
        if any(k in probe_text for k in ("morgan stanley", "stockplan", "shareworks", "e*trade", "etrade", "vest", "grant", "release")):
            return parse_morgan_stanley_file(str(path))
        return parse_indmoney_file(str(path))

    # CSV / TSV / TXT
    head = path.read_text(encoding="utf-8-sig", errors="replace")[:4000]
    head_low = head.lower()

    if hint == "ibkr":
        return parse_ibkr_activity_csv(str(path))
    if hint in ("ms", "morgan_stanley", "etrade"):
        return parse_morgan_stanley_file(str(path))
    if hint in ("indmoney", "ind"):
        return parse_indmoney_file(str(path))

    # Auto-detect CSV type
    first_lines = [ln.strip() for ln in head.splitlines() if ln.strip()][:8]
    if any(
        ln.startswith(("Statement,Header,", "Statement,Data,", "Account Information,Header,", "Dividends,Header,", "Trades,Header,"))
        for ln in first_lines
    ) or "interactive brokers" in head_low:
        return parse_ibkr_activity_csv(str(path))

    if first_lines:
        cols = [c.strip().lower() for c in first_lines[0].split(",")]
        if {"type", "date", "ticker"}.issubset(set(cols)):
            return parse_generic_csv(str(path))

    if any(k in head_low for k in ("indmoney", "drivewealth", "alpaca", "buy price (usd)", "sell price (usd)", "gross dividend (usd)")) or "indmoney" in fname_low:
        return parse_indmoney_file(str(path))

    if any(k in head_low for k in ("morgan stanley", "stockplan", "shareworks", "e*trade", "etrade", "vest date", "grant name", "sell to cover", "date acquired")) or any(
        k in fname_low for k in ("morgan", "stockplan", "shareworks", "etrade")
    ):
        return parse_morgan_stanley_file(str(path))

    # Default tabular fallback tries MS/generic tabular parser
    bundle = parse_morgan_stanley_file(str(path))
    if not bundle.dividends and not bundle.trades and not bundle.holdings:
        return parse_indmoney_file(str(path))
    return bundle


def merge_bundles(bundles: List[StatementBundle]) -> StatementBundle:
    merged = StatementBundle()
    seen_accts = {}
    for b in bundles:
        for a in b.accounts:
            key = (a.broker, a.account_id)
            if key not in seen_accts:
                seen_accts[key] = a
                merged.accounts.append(a)
        merged.dividends.extend(b.dividends)
        merged.trades.extend(b.trades)
        merged.cash_points.extend(b.cash_points)
        merged.holdings.extend(b.holdings)
        merged.precomputed_fa_a2.extend(b.precomputed_fa_a2)
        merged.precomputed_fa_a3.extend(b.precomputed_fa_a3)
        if b.precomputed_fa_year and not merged.precomputed_fa_year:
            merged.precomputed_fa_year = b.precomputed_fa_year
        merged.warnings.extend(b.warnings)
        merged.source_files.extend(b.source_files)
    # Sort chronologically for deterministic FIFO & reporting
    merged.dividends.sort(key=lambda d: (d.date, d.ticker, d.broker))
    merged.trades.sort(key=lambda t: (t.date, 0 if t.trade_type in ("BUY", "VEST", "ESPP_PURCHASE", "DRIP", "TRANSFER_IN", "SPLIT") else 1, t.ticker))
    merged.cash_points.sort(key=lambda c: c.date)
    return merged
