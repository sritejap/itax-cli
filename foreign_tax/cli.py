"""Command-line interface for Indian Foreign Tax: Advance Tax & ITR Upload Package generator."""

import argparse
import datetime
import json
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .models import (
    Form67Row,
    ScheduleFARowA2,
    ScheduleFARowA3,
    ScheduleFSIRow,
    ScheduleTRRow,
    TaxSummary,
)
from .parsers import detect_and_parse, merge_bundles
from .schedule_fa import (
    build_schedule_fa_json_payload,
    compute_fsi_tr_form67,
    compute_schedule_fa,
    patch_itr_json,
    validate_itr_bundle,
    write_capital_gains_csv,
    write_dividends_csv,
    write_form67_csv,
    write_form67_md,
    write_schedule_fa_a2_csv,
    write_schedule_fa_a3_csv,
    write_schedule_fsi_csv,
    write_schedule_fsi_md,
    write_schedule_tr_csv,
    write_schedule_tr_md,
)
from .tax_engine import (
    apply_exclude_sell_to_cover,
    compute_advance_tax,
    compute_fifo_capital_gains,
    convert_dividends_to_inr,
    fy_for_date,
    parse_fy_start_year,
)
from .ttbr import HistoricalPriceResolver, TTBRResolver


def _default_fy() -> str:
    return fy_for_date(datetime.date.today().isoformat())


def _default_cy_for_fy(fy: str) -> int:
    return parse_fy_start_year(fy)


def _fmt_inr(val: float) -> str:
    return f"₹{val:,.2f}"


def _write_advance_tax_md(
    out_path: Path,
    fy: str,
    as_of: str,
    dividends,
    gains,
    tax: TaxSummary,
    warnings: List[str],
) -> Path:
    lines: List[str] = [
        f"# Foreign Advance Tax Report (FY {fy})",
        f"_Evaluated as of {as_of}_",
        "",
        "## 1. Foreign Dividends with SBI TTBR (Rule 115 / Rule 128)",
        f"- **Gross Dividends:** {_fmt_inr(tax.dividend_gross_inr)}",
        f"- **Foreign Tax Withheld (DTAA / Form 67 eligible):** {_fmt_inr(tax.dividend_wht_inr)}",
        f"- **Net Dividends Received:** {_fmt_inr(tax.dividend_net_inr)}",
        "",
    ]
    if dividends:
        lines.extend([
            "| Pay Date | Broker | Ticker | Gross (FX) | WHT (FX) | Rule 115 Date | TTBR Date | TTBR Rate | Gross (INR) | WHT (INR) | Quarter |",
            "|---|---|---|---:|---:|---|---|---:|---:|---:|---|",
        ])
        for d in dividends:
            lines.append(
                f"| {d.date} | {d.broker} | {d.ticker} | {d.gross_amount:.2f} {d.currency} | "
                f"{d.withholding_tax:.2f} | {d.rule115_date} | {d.ttbr_actual_date} | "
                f"{d.ttbr_rate or 0:.4f} | {d.gross_inr:,.2f} | {d.wht_inr:,.2f} | {d.quarter_bucket} |"
            )
    else:
        lines.append("_No dividend events found in the selected Financial Year._")

    lines.extend([
        "",
        "## 2. Foreign Capital Gains (FIFO, >24 Months = LTCG)",
        f"- **Raw STCG (<=24m, slab rate):** {_fmt_inr(tax.stcg_inr)}",
        f"- **Raw LTCG (>24m, 12.5% flat):** {_fmt_inr(tax.ltcg_inr)}",
        f"- **Taxable After Intra-Year Set-Off:** STCG {_fmt_inr(tax.taxable_stcg_inr)} | LTCG {_fmt_inr(tax.taxable_ltcg_inr)}",
        "",
    ])
    if gains:
        lines.extend([
            "| Ticker | Buy Date | Sell Date | Days | Type | Qty | Cost (INR) | Proceeds (INR) | Fees (INR) | Gain (INR) |",
            "|---|---|---|---:|---|---:|---:|---:|---:|---:|",
        ])
        for g in gains:
            lines.append(
                f"| {g.ticker} | {g.buy_date} | {g.sell_date} | {g.holding_days} | {g.gain_type} | "
                f"{g.quantity:.4f} | {g.cost_inr:,.2f} | {g.proceeds_inr:,.2f} | {g.fees_inr:,.2f} | {g.gain_inr:,.2f} |"
            )

    lines.extend([
        "",
        f"## 3. Advance Tax Summary & Installments (FY {fy})",
        f"- **Slab Tax (Dividends + STCG) + LTCG Tax (12.5%):** {_fmt_inr(tax.tax_on_base_and_slab_inr)} + {_fmt_inr(tax.tax_on_ltcg_inr)}",
        f"- **Surcharge + 4% H&E Cess:** {_fmt_inr(tax.surcharge_inr)} + {_fmt_inr(tax.cess_inr)}",
        f"- **Gross Foreign Tax (before FTC):** {_fmt_inr(tax.incremental_foreign_tax_inr)}",
        f"- **Form 67 FTC Allowed (Dividends):** {_fmt_inr(tax.ftc_allowed_inr)}",
        f"- **Net Foreign Tax Payable:** {_fmt_inr(tax.net_tax_after_ftc_inr)}",
    ])
    if tax.domestic_interest_inr > 0:
        lines.append(
            f"- **Optional Domestic Interest Added:** {_fmt_inr(tax.domestic_interest_inr)} "
            f"(Tax: {_fmt_inr(tax.domestic_interest_tax_inr)})"
        )
    remaining = max(0.0, round(tax.net_tax_liability_for_advance_tax_inr - tax.advance_tax_already_paid_inr, 2))
    lines.extend([
        f"- **Total Tax Liability (for Advance Tax):** {_fmt_inr(tax.net_tax_liability_for_advance_tax_inr)}",
        f"- **Advance Tax Already Paid:** {_fmt_inr(tax.advance_tax_already_paid_inr)}",
        f"- **Remaining Balance (to Mar 15 / 31):** {_fmt_inr(remaining)}",
        f"- **Advance Tax Applicable (>= ₹10,000):** {'Yes' if tax.advance_tax_applicable else 'No'}",
        "",
        "| Installment | Due Date | % | Window Foreign Tax | Required Cumulative | Paid | Net Payable Now |",
        "|---|---|---:|---:|---:|---:|---:|",
    ])
    for inst in tax.installments:
        lines.append(
            f"| {inst.name} | {inst.due_date} | {inst.cumulative_pct:.0f}% | "
            f"{inst.foreign_div_cg_tax_in_window:,.2f} | {inst.required_cumulative_tax:,.2f} | "
            f"{inst.already_paid_cumulative:,.2f} | {inst.net_payable_now:,.2f} |"
        )

    if tax.notes:
        lines.extend(["", "## Calculation Notes"])
        for n in tax.notes:
            lines.append(f"- {n}")

    if warnings:
        lines.extend(["", "## Warnings & Audit Notes"])
        for w in warnings:
            lines.append(f"- {w}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def _write_itr_checklist_md(
    out_path: Path,
    fy: str,
    cy: int,
    as_of: str,
    rows_a2: List[ScheduleFARowA2],
    rows_a3: List[ScheduleFARowA3],
    fsi_rows: List[ScheduleFSIRow],
    tr_rows: List[ScheduleTRRow],
    form67_rows: List[Form67Row],
    validation: List[Tuple[str, str]],
    output_files: Dict[str, Path],
    warnings: List[str],
    has_patched_itr: bool,
) -> Path:
    errors = [m for lvl, m in validation if lvl == "ERROR"]
    val_warns = [m for lvl, m in validation if lvl == "WARNING"]

    lines: List[str] = [
        f"# ITR Upload Checklist — Schedule FA (CY {cy}), FSI, TR & Form 67 (FY {fy})",
        f"_Generated as of {as_of}_",
        "",
        "## Pre-Flight Validation Status",
        f"- **Errors (must fix before upload):** {len(errors)}",
        f"- **Warnings (review before upload):** {len(val_warns)}",
        "",
    ]
    if errors:
        lines.append("### Errors")
        for m in errors:
            lines.append(f"- [ERROR] {m}")
        lines.append("")
    if val_warns:
        lines.append("### Warnings")
        for m in val_warns:
            lines.append(f"- [WARNING] {m}")
        lines.append("")
    if not errors and not val_warns:
        lines.append("_All portal format checks passed with zero errors or warnings._\n")

    claimable_ftc = sum(r.ftc_claimed_inr for r in form67_rows if r.foreign_tax_paid_inr > 0)
    lines.extend([
        "## Portal Filing Order (incometax.gov.in)",
        f"1. **File Form 67 FIRST** (e-File -> Income Tax Forms -> Form 67) using `form_67_summary.csv` / `form_67_summary.md` "
        f"(total FTC to claim: {_fmt_inr(claimable_ftc)}). Keep the acknowledgement number.",
        f"2. **Upload Schedule FA — Table A2 ({len(rows_a2)} rows):** Upload `schedule_fa_table_a2.csv` directly in Schedule FA -> Table A2.",
        f"3. **Upload Schedule FA — Table A3 ({len(rows_a3)} rows):** Upload `schedule_fa_table_a3.csv` directly in Schedule FA -> Table A3.",
        "   - _Note: CSV bulk upload overwrites existing manual entries in that specific table._",
        f"4. **Enter Schedule FSI ({len(fsi_rows)} head-wise rows):** Copy values from `schedule_fsi.csv` / `schedule_fsi.md` (Capital Gains + Other Sources).",
        f"5. **Enter Schedule TR ({len(tr_rows)} country rows):** Copy values from `schedule_tr.csv` / `schedule_tr.md` (reconciled to Schedule FSI, Section 90).",
        "6. **Verify Schedule OS (Dividends) & Schedule CG:** Use `dividends_ttbr.csv` and `capital_gains.csv` (and the quarter-wise breakup in `schedule_fa_payload.json`).",
    ])
    if has_patched_itr:
        lines.append(
            "7. **Alternative JSON Import:** Import the generated `*_patched.json` directly into the ITR-2 Offline Utility "
            "(always review every schedule before verifying & submitting)."
        )
    else:
        lines.append(
            "7. **Optional JSON Patch:** Download your pre-filled ITR-2 JSON from `incometax.gov.in` and run:\n"
            "   `./ftax patch-itr ITR2_prefill.json --payload schedule_fa_payload.json --out ITR2_ready.json --patch-os`"
        )

    lines.extend(["", "## Generated Files"])
    for label, p in output_files.items():
        lines.append(f"- **{label}:** `{p.name}`")

    if warnings:
        lines.extend(["", "## Parser & Audit Warnings"])
        for w in warnings:
            lines.append(f"- {w}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def _print_advance_tax_summary(
    bundle,
    fy: str,
    dividends,
    gains,
    tax: TaxSummary,
    output_files: Dict[str, Path],
    warnings: List[str],
) -> None:
    remaining = max(0.0, round(tax.net_tax_liability_for_advance_tax_inr - tax.advance_tax_already_paid_inr, 2))
    print("=" * 78)
    print(f" FTAX MODE 1: ADVANCE TAX  |  FY {fy} (Apr 1 – Mar 31)")
    print("=" * 78)
    print(
        f" Parsed {len(bundle.source_files)} file(s): "
        f"{len(bundle.accounts)} account(s), {len(bundle.dividends)} total dividend(s), {len(bundle.trades)} trade(s)\n"
    )

    print(f"[1] DIVIDENDS WITH SBI TTBR (FY {fy}) — {len(dividends)} event(s)")
    if dividends:
        print(f"  {'Date':10} {'Broker':14} {'Ticker':7} {'Gross':>10} {'WHT':>8} {'Rule115':10} {'TTBR':>8} {'Gross INR':>12} {'WHT INR':>10}")
        for d in dividends:
            print(
                f"  {d.date:10} {d.broker[:14]:14} {d.ticker[:7]:7} "
                f"{d.gross_amount:>10.2f} {d.withholding_tax:>8.2f} {d.rule115_date:10} "
                f"{(d.ttbr_rate or 0):>8.4f} {d.gross_inr:>12,.2f} {d.wht_inr:>10,.2f}"
            )
        print(f"  TOTAL -> Gross: {_fmt_inr(tax.dividend_gross_inr)} | WHT: {_fmt_inr(tax.dividend_wht_inr)} | Net: {_fmt_inr(tax.dividend_net_inr)}\n")
    else:
        print("  No dividends found for this FY.\n")

    print(f"[2] CAPITAL GAINS (FY {fy}, FIFO) — {len(gains)} closed lot(s)")
    print(f"  Raw STCG (<=24m, slab) : {_fmt_inr(tax.stcg_inr)}")
    print(f"  Raw LTCG (>24m, 12.5%) : {_fmt_inr(tax.ltcg_inr)}")
    print(f"  Taxable After Set-Off  : STCG {_fmt_inr(tax.taxable_stcg_inr)} | LTCG {_fmt_inr(tax.taxable_ltcg_inr)}\n")

    print(f"[3] ADVANCE TAX OWED (FY {fy})")
    print(f"  Foreign Tax (before FTC): {_fmt_inr(tax.incremental_foreign_tax_inr)}")
    print(f"  Form 67 FTC Allowed     : {_fmt_inr(tax.ftc_allowed_inr)} (Div Indian tax cap: {_fmt_inr(tax.indian_tax_on_dividends_inr)})")
    print(f"  Net Foreign Tax         : {_fmt_inr(tax.net_tax_after_ftc_inr)}")
    if tax.domestic_interest_inr > 0:
        print(f"  Domestic Interest (opt) : {_fmt_inr(tax.domestic_interest_inr)} -> Tax {_fmt_inr(tax.domestic_interest_tax_inr)}")
    print(f"  Total Tax Liability     : {_fmt_inr(tax.net_tax_liability_for_advance_tax_inr)} "
          f"(Advance tax applicable: {'YES' if tax.advance_tax_applicable else 'NO (< ₹10,000)'})")
    print(f"  Advance Tax Paid        : {_fmt_inr(tax.advance_tax_already_paid_inr)}")
    print(f"  Remaining Balance       : {_fmt_inr(remaining)}\n")
    print(f"  {'Installment':18} {'Due Date':10} {'%':>4} {'Window Foreign Tax':>18} {'Req Cumul':>13} {'Net Payable':>13}")
    for inst in tax.installments:
        print(
            f"  {inst.name:18} {inst.due_date:10} {inst.cumulative_pct:>3.0f}% "
            f"{inst.foreign_div_cg_tax_in_window:>18,.2f} {inst.required_cumulative_tax:>13,.2f} "
            f"{inst.net_payable_now:>13,.2f}"
        )

    print("\n[4] GENERATED FILES")
    for label, p in output_files.items():
        print(f"  - {label:26}: {p}")

    if warnings:
        print("\n[!] WARNINGS / AUDIT NOTES")
        for w in warnings:
            print(f"  * {w}")
    print()


def _print_itr_summary(
    bundle,
    fy: str,
    cy: int,
    tax: TaxSummary,
    rows_a2: List[ScheduleFARowA2],
    rows_a3: List[ScheduleFARowA3],
    fsi_rows: List[ScheduleFSIRow],
    tr_rows: List[ScheduleTRRow],
    form67_rows: List[Form67Row],
    validation: List[Tuple[str, str]],
    output_files: Dict[str, Path],
    warnings: List[str],
) -> None:
    print("=" * 78)
    print(f" FTAX MODE 2: ITR UPLOAD PACKAGE  |  FSI/TR/Form 67: FY {fy}  |  FA: CY {cy}")
    print("=" * 78)
    print(
        f" Parsed {len(bundle.source_files)} file(s): "
        f"{len(bundle.accounts)} account(s), {len(bundle.dividends)} total dividend(s), "
        f"{len(bundle.trades)} trade(s), {len(bundle.holdings)} holding snapshot(s)\n"
    )

    print(f"[1] SCHEDULE FA (CY {cy}: Jan 1 – Dec 31)")
    print(f"  Table A2 (Custodial Accounts): {len(rows_a2)} row(s)")
    for r in rows_a2:
        print(
            f"    - {r.institution_name} ({r.account_number}) [{r.nature_of_amount}]: "
            f"Peak ₹{r.peak_balance_inr:,.0f} | Closing ₹{r.closing_balance_inr:,.0f} | Credited ₹{r.amount_paid_credited_inr:,.0f}"
        )
    print(f"  Table A3 (Foreign Equity/Debt): {len(rows_a3)} row(s)")
    for r in rows_a3[:10]:
        print(
            f"    - {r.ticker:6} ({r.acquisition_date}): Init ₹{r.initial_value_inr:,.0f} | "
            f"Peak ₹{r.peak_value_inr:,.0f} | Close ₹{r.closing_balance_inr:,.0f} | "
            f"Div ₹{r.gross_amount_credited_inr:,.0f} | Sale ₹{r.gross_proceeds_inr:,.0f}"
        )
    if len(rows_a3) > 10:
        print(f"    ... and {len(rows_a3) - 10} more row(s) in schedule_fa_table_a3.csv")

    print(f"\n[2] SCHEDULE FSI (FY {fy}) — {len(fsi_rows)} head-wise row(s)")
    for r in fsi_rows:
        print(
            f"  - [{r.country_code}] {r.income_head:13}: Income ₹{r.income_inr:,.0f} | "
            f"Tax Paid Abroad ₹{r.tax_paid_outside_india_inr:,.0f} | "
            f"India Tax ₹{r.tax_payable_in_india_inr:,.0f} | Relief ₹{r.tax_relief_available_inr:,.0f}"
        )

    print(f"\n[3] SCHEDULE TR & FORM 67 (FY {fy})")
    if tr_rows:
        for r in tr_rows:
            print(
                f"  - [{r.country_code}] {r.country_name} (Sec {r.relief_section}): "
                f"Paid Abroad ₹{r.tax_paid_outside_india_inr:,.0f} | Relief ₹{r.tax_relief_available_inr:,.0f}"
            )
    else:
        print("  - No foreign tax paid outside India (TR / Form 67 relief = ₹0).")
    claimable = [r for r in form67_rows if r.foreign_tax_paid_inr > 0]
    if claimable:
        tot_ftc = sum(r.ftc_claimed_inr for r in claimable)
        print(f"  - Form 67 FTC Claimable (file BEFORE ITR): {_fmt_inr(tot_ftc)}")

    errs = [m for lvl, m in validation if lvl == "ERROR"]
    vwarns = [m for lvl, m in validation if lvl == "WARNING"]
    print(f"\n[4] PRE-FLIGHT PORTAL VALIDATION: {len(errs)} error(s), {len(vwarns)} warning(s)")
    for lvl, m in validation:
        print(f"  [{lvl}] {m}")

    print("\n[5] GENERATED UPLOAD-READY FILES")
    for label, p in output_files.items():
        print(f"  - {label:26}: {p}")

    if warnings:
        print("\n[!] PARSER / AUDIT NOTES")
        for w in warnings:
            print(f"  * {w}")
    print()


def _load_config(config_path: Optional[str] = None) -> Tuple[dict, Optional[Path]]:
    """Load optional ftax.json config from --config, ./ftax.json, or ~/.config/ftax/config.json."""
    candidates: List[Path] = []
    if config_path:
        p = Path(config_path).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"Config file not found: {p}")
        candidates.append(p)
    else:
        candidates.extend([
            Path.cwd() / "ftax.json",
            Path.home() / ".config" / "ftax" / "config.json",
        ])
    for c in candidates:
        if c.exists() and c.is_file():
            data = json.loads(c.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data, c
    return {}, None


def _apply_config_defaults(args: argparse.Namespace) -> argparse.Namespace:
    """Fill unset CLI arguments from optional ftax.json config (CLI flags always win)."""
    cfg, cfg_path = _load_config(getattr(args, "config", None))
    if not cfg:
        return args

    key_map = {
        "files": "files",
        "broker": "broker",
        "fy": "fy",
        "cy": "cy",
        "regime": "regime",
        "slab": "marginal_slab",
        "surcharge": "surcharge",
        "advance_paid": "advance_paid",
        "interest": "interest",
        "exclude_sell_to_cover": "exclude_sell_to_cover",
        "exclude_unvested": "exclude_unvested",
        "ttbr_mode": "ttbr_mode",
        "fa_granularity": "fa_granularity",
        "tin": "tin",
        "base_itr": "base_itr",
        "patch_os": "patch_os",
        "offline": "offline",
        "rates_file": "rates_file",
        "prices_file": "prices_file",
        "fallback_rate": "fallback_rate",
        "cache_dir": "cache_dir",
        "out_dir": "out_dir",
    }
    provided = getattr(args, "_explicit_flags", set())
    for cfg_key, attr in key_map.items():
        if cfg_key not in cfg or not hasattr(args, attr):
            continue
        if attr == "files":
            if not args.files:
                val = cfg[cfg_key]
                args.files = [val] if isinstance(val, str) else list(val)
            continue
        if attr in provided:
            continue
        setattr(args, attr, cfg[cfg_key])

    if cfg_path and not getattr(args, "quiet_config", False):
        print(f"Using config: {cfg_path}")
    return args


def _load_and_prepare(args: argparse.Namespace, out_dir: Path):
    if not args.files:
        raise SystemExit("Error: provide statement file(s)/folder, or set \"files\" in ftax.json.")
    out_resolved = out_dir.resolve()
    bundles = [detect_and_parse(f, broker_hint=args.broker, skip_dirs={out_resolved}) for f in args.files]
    bundle = merge_bundles(bundles)
    if args.exclude_sell_to_cover:
        apply_exclude_sell_to_cover(bundle)
    return bundle


def _build_resolvers(args: argparse.Namespace, need_prices: bool = True):
    ttbr = TTBRResolver(
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
        offline=args.offline,
        rates_file=args.rates_file,
        default_fallback_rate=args.fallback_rate,
    )
    prices = None
    if need_prices:
        prices = HistoricalPriceResolver(
            cache_dir=Path(args.cache_dir) if args.cache_dir else None,
            offline=args.offline,
            prices_file=args.prices_file,
        )
    return ttbr, prices


def cmd_init(args: argparse.Namespace) -> int:
    """Create a readable starter ftax.json config file."""
    target = Path(args.path).expanduser()
    if target.exists() and not args.force:
        print(f"Config already exists: {target} (pass --force to overwrite)")
        return 1
    fy = args.fy or _default_fy()
    starter = {
        "files": [args.files] if args.files else ["./statements"],
        "fy": fy,
        "cy": args.cy or _default_cy_for_fy(fy),
        "slab": args.slab,
        "surcharge": args.surcharge,
        "advance_paid": args.advance_paid,
        "exclude_sell_to_cover": True,
        "exclude_unvested": False,
        "tin": args.tin or "",
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(starter, indent=2) + "\n", encoding="utf-8")
    print(f"Created config -> {target}")
    print("Now run:")
    print("  ./ftax advance-tax")
    print("  ./ftax itr")
    return 0


def cmd_advance_tax(args: argparse.Namespace) -> int:
    _apply_config_defaults(args)
    out_dir = Path(args.out_dir)
    bundle = _load_and_prepare(args, out_dir)
    ttbr, _ = _build_resolvers(args, need_prices=False)

    fy = args.fy or _default_fy()
    as_of = args.as_of or datetime.date.today().isoformat()

    dividends_fy = convert_dividends_to_inr(
        bundle.dividends,
        ttbr,
        fy=fy,
        ttbr_mode=args.ttbr_mode,
    )
    gains_fy, cg_warnings = compute_fifo_capital_gains(
        bundle,
        ttbr,
        fy=fy,
        ttbr_mode=args.ttbr_mode,
    )
    tax_summary = compute_advance_tax(
        dividends_fy,
        gains_fy,
        fy=fy,
        regime=args.regime,
        base_other_income_inr=args.other_income,
        tds_already_deducted_inr=args.tds_paid,
        advance_tax_paid_inr=args.advance_paid,
        marginal_slab_pct=None if args.other_income > 0 else args.marginal_slab,
        surcharge_pct=args.surcharge,
        as_of_date=as_of,
        domestic_interest_inr=args.interest,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    div_path = write_dividends_csv(dividends_fy, str(out_dir / "dividends_ttbr.csv"))
    cg_path = write_capital_gains_csv(gains_fy, str(out_dir / "capital_gains.csv"))
    adv_path = out_dir / "advance_tax_summary.json"
    adv_path.write_text(json.dumps(asdict(tax_summary), indent=2), encoding="utf-8")

    all_warnings = list(dict.fromkeys(bundle.warnings + cg_warnings))
    md_path = _write_advance_tax_md(
        out_dir / "advance_tax_report.md",
        fy,
        as_of,
        dividends_fy,
        gains_fy,
        tax_summary,
        all_warnings,
    )

    output_files = {
        "Dividends TTBR CSV": div_path,
        "Capital Gains CSV": cg_path,
        "Advance Tax JSON": adv_path,
        "Advance Tax Report (MD)": md_path,
    }
    _print_advance_tax_summary(bundle, fy, dividends_fy, gains_fy, tax_summary, output_files, all_warnings)
    return 0


def cmd_itr(args: argparse.Namespace) -> int:
    _apply_config_defaults(args)
    out_dir = Path(args.out_dir)
    bundle = _load_and_prepare(args, out_dir)
    ttbr, prices = _build_resolvers(args, need_prices=True)

    fy = args.fy or _default_fy()
    cy = args.cy or _default_cy_for_fy(fy)
    as_of = args.as_of or datetime.date.today().isoformat()

    dividends_fy = convert_dividends_to_inr(
        bundle.dividends,
        ttbr,
        fy=fy,
        ttbr_mode=args.ttbr_mode,
    )
    gains_fy, cg_warnings = compute_fifo_capital_gains(
        bundle,
        ttbr,
        fy=fy,
        ttbr_mode=args.ttbr_mode,
    )
    tax_summary = compute_advance_tax(
        dividends_fy,
        gains_fy,
        fy=fy,
        regime=args.regime,
        base_other_income_inr=args.other_income,
        tds_already_deducted_inr=args.tds_paid,
        advance_tax_paid_inr=args.advance_paid,
        marginal_slab_pct=None if args.other_income > 0 else args.marginal_slab,
        surcharge_pct=args.surcharge,
        as_of_date=as_of,
    )
    rows_a2, rows_a3, fa_warnings = compute_schedule_fa(
        bundle,
        cy_year=cy,
        ttbr_resolver=ttbr,
        price_resolver=prices,
        granularity=args.fa_granularity,
        as_of_date=as_of if cy == datetime.date.today().year else None,
        exclude_unvested=args.exclude_unvested,
    )
    fsi_rows, tr_rows, form67_rows = compute_fsi_tr_form67(
        dividends_fy,
        gains_fy,
        tax_summary,
        tin_number=args.tin or "",
    )
    validation = validate_itr_bundle(
        rows_a2,
        rows_a3,
        fsi_rows,
        tr_rows,
        tin_number=args.tin or "",
        cy=cy,
        as_of_date=as_of,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    a2_path = write_schedule_fa_a2_csv(rows_a2, str(out_dir / "schedule_fa_table_a2.csv"))
    a3_path = write_schedule_fa_a3_csv(rows_a3, str(out_dir / "schedule_fa_table_a3.csv"))
    fsi_csv = write_schedule_fsi_csv(fsi_rows, str(out_dir / "schedule_fsi.csv"))
    fsi_md = write_schedule_fsi_md(fsi_rows, str(out_dir / "schedule_fsi.md"), fy)
    tr_csv = write_schedule_tr_csv(tr_rows, str(out_dir / "schedule_tr.csv"))
    tr_md = write_schedule_tr_md(tr_rows, str(out_dir / "schedule_tr.md"), fy)
    f67_csv = write_form67_csv(form67_rows, str(out_dir / "form_67_summary.csv"))
    f67_md = write_form67_md(form67_rows, str(out_dir / "form_67_summary.md"), fy)
    div_path = write_dividends_csv(dividends_fy, str(out_dir / "dividends_ttbr.csv"))
    cg_path = write_capital_gains_csv(gains_fy, str(out_dir / "capital_gains.csv"))

    fa_payload = build_schedule_fa_json_payload(
        rows_a2,
        rows_a3,
        tax_summary=tax_summary,
        tin_number=args.tin or "",
        fsi_rows=fsi_rows,
        tr_rows=tr_rows,
        form67_rows=form67_rows,
    )
    payload_path = out_dir / "schedule_fa_payload.json"
    payload_path.write_text(json.dumps(fa_payload, indent=2), encoding="utf-8")

    output_files: Dict[str, Path] = {
        "Portal Table A2 CSV": a2_path,
        "Portal Table A3 CSV": a3_path,
        "Schedule FSI CSV": fsi_csv,
        "Schedule FSI Guide (MD)": fsi_md,
        "Schedule TR CSV": tr_csv,
        "Schedule TR Guide (MD)": tr_md,
        "Form 67 CSV": f67_csv,
        "Form 67 Guide (MD)": f67_md,
        "Dividends TTBR CSV": div_path,
        "Capital Gains CSV": cg_path,
        "ITR JSON Payload": payload_path,
    }

    has_patched = False
    if args.base_itr:
        patched_out = out_dir / (Path(args.base_itr).stem + "_patched.json")
        patch_itr_json(
            args.base_itr,
            fa_payload,
            str(patched_out),
            include_os_dividends=args.patch_os,
        )
        output_files["Patched ITR JSON"] = patched_out
        has_patched = True

    all_warnings = list(dict.fromkeys(bundle.warnings + cg_warnings + fa_warnings))
    checklist_path = _write_itr_checklist_md(
        out_dir / "itr_upload_checklist.md",
        fy,
        cy,
        as_of,
        rows_a2,
        rows_a3,
        fsi_rows,
        tr_rows,
        form67_rows,
        validation,
        output_files,
        all_warnings,
        has_patched,
    )
    output_files["Upload Checklist (MD)"] = checklist_path

    _print_itr_summary(
        bundle,
        fy,
        cy,
        tax_summary,
        rows_a2,
        rows_a3,
        fsi_rows,
        tr_rows,
        form67_rows,
        validation,
        output_files,
        all_warnings,
    )
    return 1 if any(lvl == "ERROR" for lvl, _ in validation) else 0


def cmd_ttbr(args: argparse.Namespace) -> int:
    ttbr = TTBRResolver(
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
        offline=args.offline,
        rates_file=args.rates_file,
        default_fallback_rate=args.fallback_rate,
    )
    if args.sync:
        currs = [c.strip().upper() for c in args.currency.split(",")]
        synced = ttbr.sync_github_rates(currs)
        print(f"Synced historical SBI TTBR rates: {synced}")

    dates = args.dates or [datetime.date.today().isoformat()]
    mode = "rule115_prev_month_end" if args.rule115 else "exact_date"
    curr = args.currency.split(",")[0].strip().upper()
    for d in dates:
        res = ttbr.get_ttbr(curr, d, mode=mode)
        fb = f" (fallback from {res.specified_date})" if res.fallback_used else ""
        print(
            f"{res.currency} | event={res.event_date} | specified={res.specified_date} | "
            f"actual={res.actual_date}{fb} | TTBR={res.rate:.4f} | source={res.source}"
        )
    return 0


def cmd_patch_itr(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
    out = patch_itr_json(
        args.base_itr,
        payload,
        args.out,
        include_os_dividends=args.patch_os,
        include_fsi_tr=not args.fa_only,
    )
    print(f"Successfully patched ITR JSON -> {out}")
    return 0


def _add_common_input_args(p: argparse.ArgumentParser, default_out_dir: str) -> None:
    p.add_argument("files", nargs="*", help="Statement file(s), .zip, or folder (optional if set in ftax.json)")
    p.add_argument("--config", default=None, help="Path to ftax.json config (auto-loads ./ftax.json if present)")
    p.add_argument("--fy", default=None, help="Financial Year e.g. 2026-27 (default: current FY)")
    p.add_argument("--slab", dest="marginal_slab", type=float, default=30.0, help="Tax slab %% for dividends & STCG (default: 30)")
    p.add_argument("--surcharge", type=float, default=0.0, help="Surcharge %% e.g. 10 (50L-1Cr), 15 (1Cr-2Cr), 25 (>2Cr)")
    p.add_argument("--advance-paid", type=float, default=0.0, help="Advance tax already paid this FY (INR)")
    p.add_argument("--exclude-sell-to-cover", action="store_true", help="Exclude RSU sell-to-cover tax sales")
    p.add_argument("--out-dir", default=default_out_dir, help=f"Output folder (default: {default_out_dir})")
    p.add_argument("--broker", default="auto", choices=["auto", "ibkr", "ms", "indmoney", "generic"], help="Force broker parser (default: auto)")
    p.add_argument("--regime", default="new", choices=["new", "old"], help="Indian tax regime (default: new)")
    p.add_argument("--other-income", "--salary", dest="other_income", type=float, default=0.0, help=argparse.SUPPRESS)
    p.add_argument("--tds-paid", type=float, default=0.0, help=argparse.SUPPRESS)
    p.add_argument("--ttbr-mode", default="rule115_prev_month_end", choices=["rule115_prev_month_end", "exact_date"], help="FX rate rule (default: rule115_prev_month_end)")
    p.add_argument("--rates-file", default=None, help="Custom CSV/JSON of SBI TTBR rates")
    p.add_argument("--offline", action="store_true", help="Use cached rates/prices only (no network)")
    p.add_argument("--fallback-rate", type=float, default=None, help="Fallback TTBR if offline cache misses")
    p.add_argument("--cache-dir", default=None, help="Override local cache directory")
    p.add_argument("--as-of", default=None, help="Evaluation date YYYY-MM-DD (default: today)")


def _add_itr_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cy", type=int, default=None, help="Calendar Year for Schedule FA (default: start year of --fy)")
    p.add_argument("--tin", default="", help="US TIN or Indian Passport No. for Schedule FSI/TR")
    p.add_argument("--exclude-unvested", action="store_true", help="Exclude future-vesting promo shares from Schedule FA")
    p.add_argument("--fa-granularity", default="lot", choices=["lot", "ticker"], help="Table A3 grouping: lot or ticker (default: lot)")
    p.add_argument("--base-itr", default=None, help="Pre-filled ITR-2/ITR-3 JSON to patch")
    p.add_argument("--patch-os", action="store_true", help="Also fill ScheduleOS dividend dates when patching --base-itr")
    p.add_argument("--prices-file", default=None, help="Custom CSV/JSON of historical stock prices")


def _detect_explicit_flags(argv: Optional[List[str]], parser: argparse.ArgumentParser) -> set:
    """Return destination attribute names explicitly passed on the command line."""
    import sys
    raw = argv if argv is not None else sys.argv[1:]
    flag_to_dest: Dict[str, str] = {}
    for action in parser._actions:
        for opt in action.option_strings:
            flag_to_dest[opt] = action.dest
        if isinstance(action, argparse._SubParsersAction):
            for sp in action.choices.values():
                for sub_act in sp._actions:
                    for opt in sub_act.option_strings:
                        flag_to_dest[opt] = sub_act.dest
    explicit = set()
    for tok in raw:
        if not tok.startswith("-"):
            continue
        opt = tok.split("=", 1)[0]
        if opt in flag_to_dest:
            explicit.add(flag_to_dest[opt])
    return explicit


def build_parser() -> argparse.ArgumentParser:
    root_epilog = """examples:
  # 1. Generate foreign schedules (Schedule FA, FSI, TR, Form 67)
  ftax itr ./statements --fy 2026-27 --slab 30 --surcharge 15 --tin YOUR_TIN --exclude-sell-to-cover

  # 2. Compute advance tax owed (FY only)
  ftax advance-tax ./statements --fy 2026-27 --slab 30 --surcharge 15 --advance-paid 30000 --exclude-sell-to-cover

  # 3. Optional: save defaults in ./ftax.json so you can run just `ftax itr` or `ftax advance-tax`
  ftax init ./statements --fy 2026-27 --slab 30 --surcharge 15 --advance-paid 30000 --tin YOUR_TIN

  # Helpers
  ftax ttbr --sync
  ftax patch-itr ITR2.json --payload ./itr_output/schedule_fa_payload.json --out ITR2_ready.json
"""
    parser = argparse.ArgumentParser(
        prog="ftax",
        description="Indian Foreign Tax CLI — Foreign Schedules (FA, FSI, TR, Form 67) & Advance Tax",
        epilog=root_epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # Mode: itr (foreign schedules & ITR upload package)
    p_itr = sub.add_parser(
        "itr",
        help="Generate upload-ready Schedule FA (CY), Schedule FSI, Schedule TR, Form 67 & optional ITR-2 JSON patch",
        epilog="example:\n  ftax itr ./statements --fy 2026-27 --slab 30 --surcharge 15 --tin YOUR_TIN --exclude-sell-to-cover\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_input_args(p_itr, "./itr_output")
    _add_itr_args(p_itr)
    p_itr.set_defaults(func=cmd_itr)

    # Mode: advance-tax
    p_adv = sub.add_parser(
        "advance-tax",
        help="Compute FY advance tax owed (dividends, capital gains, Form 67 FTC, Sec 234C)",
        epilog="example:\n  ftax advance-tax ./statements --fy 2026-27 --slab 30 --surcharge 15 --advance-paid 30000 --exclude-sell-to-cover\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_input_args(p_adv, "./advance_tax_output")
    p_adv.add_argument("--interest", type=float, default=0.0, help="Optional domestic bank interest (INR, excluded from foreign schedules)")
    p_adv.set_defaults(func=cmd_advance_tax)

    # init (config helper)
    p_init = sub.add_parser(
        "init",
        help="Create ./ftax.json to save your default flags",
    )
    p_init.add_argument("files", nargs="?", default=None, help="Default statements folder or file")
    p_init.add_argument("--path", default="ftax.json", help="Config file path (default: ./ftax.json)")
    p_init.add_argument("--fy", default=None, help="Financial Year e.g. 2026-27")
    p_init.add_argument("--cy", type=int, default=None, help="Calendar Year for Schedule FA")
    p_init.add_argument("--slab", type=float, default=30.0, help="Tax slab %% (default: 30)")
    p_init.add_argument("--surcharge", type=float, default=0.0, help="Surcharge %% (default: 0)")
    p_init.add_argument("--advance-paid", type=float, default=0.0, help="Advance tax paid (INR)")
    p_init.add_argument("--tin", default="", help="US TIN or Indian Passport No.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config file")
    p_init.set_defaults(func=cmd_init)

    # ttbr
    p_ttbr = sub.add_parser(
        "ttbr",
        help="Query or sync SBI TTBR exchange rates",
    )
    p_ttbr.add_argument("dates", nargs="*", help="Dates in YYYY-MM-DD format")
    p_ttbr.add_argument("--currency", default="USD", help="Currency code (default: USD)")
    p_ttbr.add_argument("--rule115", action="store_true", help="Use last day of preceding month (Rule 115 / Rule 128)")
    p_ttbr.add_argument("--sync", action="store_true", help="Sync historical SBI TTBR CSV")
    p_ttbr.add_argument("--rates-file", default=None, help="Load custom CSV/JSON rates file into cache")
    p_ttbr.add_argument("--offline", action="store_true", help="Offline mode")
    p_ttbr.add_argument("--fallback-rate", type=float, default=None, help="Fallback rate if offline")
    p_ttbr.add_argument("--cache-dir", default=None, help="Override local cache directory")
    p_ttbr.set_defaults(func=cmd_ttbr)

    # patch-itr
    p_patch = sub.add_parser(
        "patch-itr",
        help="Patch an official ITR-2/ITR-3 JSON with schedule_fa_payload.json",
    )
    p_patch.add_argument("base_itr", help="ITR-2/ITR-3 JSON from incometax.gov.in")
    p_patch.add_argument("--payload", required=True, help="Path to schedule_fa_payload.json")
    p_patch.add_argument("--out", required=True, help="Output path for patched ITR JSON")
    p_patch.add_argument("--patch-os", action="store_true", help="Also patch ScheduleOS dividend dates")
    p_patch.add_argument("--fa-only", action="store_true", help="Patch only ScheduleFA without ScheduleFSI/TR")
    p_patch.set_defaults(func=cmd_patch_itr)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args._explicit_flags = _detect_explicit_flags(argv, parser)
    return args.func(args)
