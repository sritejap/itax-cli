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
from ..readers.pdf_reader import extract_pdf_text
from ..readers.xlsx_reader import read_xlsx_sheets
from .ibkr import parse_ibkr_activity_csv, parse_ibkr_flex_xml, parse_ibkr_pdf_text
from .indmoney import parse_indmoney_file
from .morgan_stanley import (
    parse_morgan_stanley_bundle,
    parse_morgan_stanley_file,
    parse_shareworks_pdf_long_shares,
)
from .utils import BROKER_DEFAULTS, clean_csv_text, parse_number, safe_date


def parse_generic_csv(path_str: str) -> StatementBundle:
    """Parse normalized CSV with columns: type,date,ticker,quantity,price,gross_amount,fees,withholding_tax,currency,account_id,broker."""
    path = Path(path_str)
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    bundle = StatementBundle(source_files=[str(path)])
    seen_accts = {}

    for row in reader:
        norm = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        ev_type = norm.get("type", "").upper()
        ev_date = safe_date(norm.get("date", ""))
        ticker = norm.get("ticker", "").upper() or "FOREIGN_EQ"
        curr = (norm.get("currency") or "USD").upper()
        broker = (norm.get("broker") or "GENERIC").upper()
        acct_id = norm.get("account_id") or f"{broker}_ACCOUNT"
        comp = clean_csv_text(norm.get("company_name") or ticker)

        if (broker, acct_id) not in seen_accts:
            bmeta = BROKER_DEFAULTS.get(broker, BROKER_DEFAULTS["IBKR"])
            seen_accts[(broker, acct_id)] = BrokerAccount(
                broker=broker,
                account_id=acct_id,
                institution_name=norm.get("institution_name") or bmeta["institution_name"],
                institution_address=bmeta["institution_address"],
                institution_zip=bmeta["institution_zip"],
                country_name=bmeta["country_name"],
                country_code=bmeta["country_code"],
                base_currency=curr,
            )

        if ev_type in ("DIVIDEND", "DIV"):
            if not ev_date:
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
                        source_file=path.name,
                    )
                )
        elif ev_type in ("BUY", "SELL", "VEST", "ESPP_PURCHASE", "DRIP"):
            if not ev_date:
                continue
            qty = abs(parse_number(norm.get("quantity", "0")))
            price = abs(parse_number(norm.get("price", "0")))
            gross = abs(parse_number(norm.get("gross_amount", "0"))) or round(qty * price, 6)
            fees = abs(parse_number(norm.get("fees", "0")))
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
                        is_rsu_or_espp=ev_type in ("VEST", "ESPP_PURCHASE"),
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
                        currency=curr,
                        broker=broker,
                        account_id=acct_id,
                        acquisition_date=ev_date or "",
                        source_file=path.name,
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


def _is_ftax_output_dir(dir_path: Path) -> bool:
    return (dir_path / "advance_tax_summary.json").exists() or (dir_path / "schedule_fa_payload.json").exists()


def _parse_directory(dir_path: Path, broker_hint: str = "auto", skip_dirs: Optional[set] = None) -> StatementBundle:
    resolved_dir = dir_path.resolve()
    if skip_dirs and resolved_dir in skip_dirs:
        return StatementBundle()
    if _is_ftax_output_dir(dir_path):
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
    companion_ms_pdfs: List[Path] = []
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
                # Keep companion PDFs solely to enrich missing Long Shares cost basis if CSVs left them blank
                companion_ms_pdfs.append(p)
                continue
            if ext in (".csv", ".xlsx", ".xlsm", ".xml", ".zip", ".pdf", ".tsv"):
                bundles.append(detect_and_parse(str(p), broker_hint=broker_hint, skip_dirs=skip_dirs))

    merged = merge_bundles(bundles)

    # Enrich any UNMATCHED_LONG_<WRCE...> sales from companion Shareworks PDFs (e.g. "Account Report ... (1).pdf")
    if companion_ms_pdfs:
        unmatched_refs = {
            t.lot_id.replace("UNMATCHED_LONG_", ""): t
            for t in merged.trades
            if t.lot_id.startswith("UNMATCHED_LONG_WRCE")
        }
        if unmatched_refs:
            enriched_by_ref = {}
            for pdf_p in sorted(companion_ms_pdfs):
                try:
                    pdf_txt = extract_pdf_text(str(pdf_p))
                    _, _, pdf_trades = parse_shareworks_pdf_long_shares(pdf_txt, pdf_p.name)
                    for pt in pdf_trades:
                        if pt.lot_id.startswith("MS_LONG_WRCE"):
                            ref = pt.lot_id.replace("MS_LONG_", "")
                            enriched_by_ref.setdefault(ref, []).append(pt)
                except Exception as exc:
                    merged.warnings.append(
                        f"Could not read companion Shareworks PDF {pdf_p.name} for cost-basis enrichment: {exc}"
                    )
                    continue

            replaced_count = 0
            new_trades = []
            for t in merged.trades:
                if t.lot_id.startswith("UNMATCHED_LONG_"):
                    ref = t.lot_id.replace("UNMATCHED_LONG_", "")
                    if ref in enriched_by_ref:
                        new_trades.extend(enriched_by_ref.pop(ref))
                        replaced_count += 1
                        continue
                new_trades.append(t)
            if replaced_count > 0:
                merged.trades = sorted(
                    new_trades,
                    key=lambda tr: (tr.date, 0 if tr.trade_type in ("BUY", "VEST", "ESPP_PURCHASE", "DRIP", "TRANSFER_IN", "SPLIT") else 1, tr.ticker),
                )
                merged.warnings = [
                    w for w in merged.warnings
                    if "Sales - Long Shares.csv" not in w
                ]
    return merged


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
        try:
            text = extract_pdf_text(str(path))
        except Exception as exc:
            return StatementBundle(
                source_files=[str(path)],
                warnings=[f"Skipped unreadable/encrypted PDF {path.name}: {exc}"],
            )
        t_low = text[:4000].lower()
        if any(k in t_low for k in ("term deposit interest certificate", "kotak mahindra bank", "savings account interest certificate")):
            return StatementBundle(source_files=[str(path)])
        if hint == "ibkr" or "interactive brokers" in t_low:
            return parse_ibkr_pdf_text(text, path.name)
        if hint in ("indmoney", "ind") or "indmoney" in t_low or "drivewealth" in t_low:
            return parse_indmoney_file(str(path), pdf_text=text)
        if hint in ("ms", "morgan_stanley", "etrade") or any(
            k in t_low for k in ("morgan stanley", "stockplan", "shareworks", "e*trade", "etrade", "rsu releases", "sales - long shares")
        ):
            return parse_morgan_stanley_file(str(path), pdf_text=text)
        return StatementBundle(
            source_files=[str(path)],
            warnings=[f"Skipped non-foreign-broker PDF {path.name} (did not match IBKR, Morgan Stanley, or INDmoney)."],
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
        if {"type", "date", "ticker"}.issubset(set(cols)) and "broker" in cols:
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
