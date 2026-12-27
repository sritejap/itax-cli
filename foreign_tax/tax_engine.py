"""Indian Income Tax engine: Rule 115 TTBR dividends, FIFO capital gains, Form 67 FTC, and Advance Tax (Sec 234C)."""

import calendar
import datetime
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .models import (
    AdvanceTaxInstallment,
    DividendEvent,
    HoldingSnapshot,
    RealizedGain,
    StatementBundle,
    TaxSummary,
    TradeEvent,
)
from .ttbr import TTBRResolver, normalize_date


# India Cost Inflation Index (CII) for pre-July 23, 2024 LTCG if ever applicable
CII_TABLE: Dict[int, int] = {
    2001: 100, 2002: 105, 2003: 109, 2004: 113, 2005: 117, 2006: 122, 2007: 129,
    2008: 137, 2009: 148, 2010: 167, 2011: 184, 2012: 200, 2013: 220, 2014: 240,
    2015: 254, 2016: 264, 2017: 272, 2018: 280, 2019: 289, 2020: 301, 2021: 317,
    2022: 331, 2023: 348, 2024: 363, 2025: 376, 2026: 390,
}

QUARTER_ORDER = [
    "Upto15Jun",
    "16JunTo15Sep",
    "16SepTo15Dec",
    "16DecTo15Mar",
    "16MarTo31Mar",
]


def parse_fy_start_year(fy: str) -> int:
    """Parse '2026-27', '2026-2027', or '2026' -> 2026."""
    s = fy.strip()
    if "-" in s:
        left = s.split("-", 1)[0].strip()
        return int(left)
    return int(s)


def fy_bounds(fy: str) -> Tuple[str, str]:
    y = parse_fy_start_year(fy)
    return f"{y}-04-01", f"{y + 1}-03-31"


def fy_for_date(date_str: str) -> str:
    d = datetime.date.fromisoformat(normalize_date(date_str))
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y}-{str(y + 1)[-2:]}"


def quarter_bucket_for_date(date_str: str, fy: str) -> Optional[str]:
    """Return Indian advance tax bucket for date within FY, or None if outside FY."""
    d = datetime.date.fromisoformat(normalize_date(date_str))
    y = parse_fy_start_year(fy)
    start = datetime.date(y, 4, 1)
    end = datetime.date(y + 1, 3, 31)
    if d < start or d > end:
        return None
    if d <= datetime.date(y, 6, 15):
        return "Upto15Jun"
    if d <= datetime.date(y, 9, 15):
        return "16JunTo15Sep"
    if d <= datetime.date(y, 12, 15):
        return "16SepTo15Dec"
    if d <= datetime.date(y + 1, 3, 15):
        return "16DecTo15Mar"
    return "16MarTo31Mar"


def add_months(d: datetime.date, months: int) -> datetime.date:
    m0 = d.month - 1 + months
    y = d.year + m0 // 12
    m = m0 % 12 + 1
    last_day = calendar.monthrange(y, m)[1]
    return datetime.date(y, m, min(d.day, last_day))


DEFAULT_TAX_RULES_PATH = Path(__file__).resolve().parent / "tax_rules.json"


def load_tax_rules(fy: str, rules_path: Optional[str] = None) -> dict:
    """Load FY tax-law parameters (slabs, surcharge, cess, LTCG rate) from tax_rules.json."""
    src = Path(rules_path) if rules_path else DEFAULT_TAX_RULES_PATH
    data = json.loads(src.read_text(encoding="utf-8"))
    years = data.get("years", {})
    fy_key = fy.strip()
    if fy_key in years:
        return years[fy_key]
    y = parse_fy_start_year(fy_key)
    norm_key = f"{y}-{str(y + 1)[-2:]}"
    if norm_key in years:
        return years[norm_key]
    # Pick closest earlier configured FY, or fall back to default_fy
    earlier = sorted(k for k in years.keys() if parse_fy_start_year(k) <= y)
    if earlier:
        return years[earlier[-1]]
    return years[data.get("default_fy", sorted(years.keys())[-1])]


def is_long_term_foreign_equity(buy_date_str: str, sell_date_str: str, holding_months: int = 24) -> bool:
    """Foreign shares (not listed in India) are LTCG if held > holding_months (default 24)."""
    b = datetime.date.fromisoformat(normalize_date(buy_date_str))
    s = datetime.date.fromisoformat(normalize_date(sell_date_str))
    return s > add_months(b, holding_months)


def convert_dividends_to_inr(
    dividends: List[DividendEvent],
    ttbr_resolver: TTBRResolver,
    fy: Optional[str] = None,
    ttbr_mode: str = "rule115_prev_month_end",
) -> List[DividendEvent]:
    """Convert dividend gross, WHT, and net to INR using SBI TTBR (Rule 115 / Rule 128)."""
    start_d, end_d = fy_bounds(fy) if fy and fy.lower() != "all" else ("0000-01-01", "9999-12-31")
    out: List[DividendEvent] = []
    for div in dividends:
        if not (start_d <= div.date <= end_d):
            continue
        res = ttbr_resolver.get_ttbr(div.currency, div.date, mode=ttbr_mode)
        div.rule115_date = res.specified_date
        div.ttbr_rate = res.rate
        div.ttbr_actual_date = res.actual_date
        div.ttbr_source = res.source
        div.gross_inr = round(div.gross_amount * res.rate, 2)
        div.wht_inr = round(div.withholding_tax * res.rate, 2)
        div.net_inr = round(div.net_amount * res.rate, 2)
        div.quarter_bucket = quarter_bucket_for_date(div.date, fy) if (fy and fy.lower() != "all") else ""
        out.append(div)
    return out


def apply_exclude_sell_to_cover(bundle: StatementBundle) -> None:
    """Exclude RSU Sell-To-Cover sales and reduce RSU VEST quantities to net Shares Held."""
    filtered_trades: List[TradeEvent] = []
    for tr in bundle.trades:
        desc_low = (tr.description or "").lower()
        if tr.trade_type == "SELL_TO_COVER" or (
            tr.trade_type == "SELL" and ("sell-to-cover" in desc_low or "sell to cover" in desc_low)
        ):
            continue
        if tr.trade_type == "VEST" and tr.stc_hint > 0:
            net_qty = max(0.0, round(tr.quantity - tr.stc_hint, 6))
            tr.quantity = net_qty
            tr.gross_amount = round(net_qty * tr.price_per_unit, 6)
            tr.stc_hint = 0.0
            if net_qty <= 0:
                continue
        filtered_trades.append(tr)
    bundle.trades = filtered_trades


def compute_fifo_capital_gains(
    bundle: StatementBundle,
    ttbr_resolver: TTBRResolver,
    fy: Optional[str] = None,
    ttbr_mode: str = "rule115_prev_month_end",
) -> Tuple[List[RealizedGain], List[str]]:
    """Compute FIFO realized capital gains across all trades with SBI TTBR conversion."""
    warnings: List[str] = []
    start_d, end_d = fy_bounds(fy) if fy and fy.lower() != "all" else ("0000-01-01", "9999-12-31")

    acq_types = {"BUY", "VEST", "ESPP_PURCHASE", "DRIP", "TRANSFER_IN"}
    trades_sorted = sorted(
        bundle.trades,
        key=lambda t: (
            t.date,
            0 if t.trade_type in acq_types else (1 if t.trade_type == "SPLIT" else 2),
            t.ticker,
        ),
    )

    open_queues: Dict[Tuple[str, str, str], List[dict]] = {}

    # Seed from HoldingSnapshots ONLY for lots that don't have trade acquisitions
    for h in bundle.holdings:
        if h.quantity <= 0 or not h.acquisition_date:
            continue
        key = (h.broker, h.account_id, h.ticker)
        unit_c = h.cost_price if h.cost_price > 0 else (h.cost_basis / h.quantity if h.quantity > 0 else 0.0)
        open_queues.setdefault(key, []).append(
            {
                "date": h.acquisition_date,
                "qty_rem": h.quantity,
                "unit_cost_fx": unit_c,
                "currency": h.currency,
                "lot_id": h.lot_id,
                "company_name": h.company_name,
                "is_end_snapshot": h.is_end_snapshot,
            }
        )

    realized: List[RealizedGain] = []

    for tr in trades_sorted:
        key = (tr.broker, tr.account_id, tr.ticker)
        queue = open_queues.setdefault(key, [])

        if tr.trade_type in acq_types:
            unit_cost = tr.price_per_unit
            if unit_cost == 0 and tr.quantity > 0:
                unit_cost = tr.gross_amount / tr.quantity
            total_cost = (tr.gross_amount if tr.gross_amount > 0 else tr.quantity * unit_cost) + tr.fees
            queue.append(
                {
                    "date": tr.date,
                    "qty_rem": tr.quantity,
                    "unit_cost_fx": total_cost / tr.quantity if tr.quantity > 0 else 0.0,
                    "currency": tr.currency,
                    "lot_id": tr.lot_id,
                    "company_name": tr.company_name,
                    "is_end_snapshot": False,
                    "stc_rem": tr.stc_hint,
                }
            )
            queue.sort(key=lambda x: x["date"])
            continue

        if tr.trade_type == "SPLIT":
            ratio = tr.split_ratio if tr.split_ratio > 0 else 1.0
            if ratio != 1.0:
                for lot in queue:
                    if lot["qty_rem"] > 1e-9 and lot["date"] <= tr.date:
                        lot["qty_rem"] *= ratio
                        lot["unit_cost_fx"] /= ratio
            continue

        if tr.trade_type not in ("SELL", "SELL_TO_COVER"):
            continue

        sell = tr
        qty_needed = sell.quantity
        sell_price = sell.price_per_unit if sell.price_per_unit > 0 else (
            sell.gross_amount / sell.quantity if sell.quantity > 0 else 0.0
        )

        matched_indices: List[int] = []
        if sell.lot_id:
            for idx, lot in enumerate(queue):
                if lot["qty_rem"] > 1e-9 and lot.get("lot_id") == sell.lot_id:
                    matched_indices.append(idx)

        if not sell.require_exact_lot:
            for idx, lot in enumerate(queue):
                if idx in matched_indices or lot["qty_rem"] <= 1e-9 or lot["date"] > sell.date:
                    continue
                if sell.preferred_acq_date and lot["date"] != sell.preferred_acq_date:
                    continue
                if lot.get("is_end_snapshot"):
                    # Do not let current sales consume post-sale end-of-period snapshot holdings
                    continue
                matched_indices.append(idx)

        use_stc_hints = bool(
            sell.preferred_acq_date
            and abs(sum(queue[i].get("stc_rem", 0.0) for i in matched_indices) - qty_needed) <= 1e-4
        )
        for idx in matched_indices:
            if qty_needed <= 1e-9:
                break
            lot = queue[idx]
            cap = lot.get("stc_rem", 0.0) if use_stc_hints else lot["qty_rem"]
            take = min(qty_needed, lot["qty_rem"], cap)
            if take <= 1e-9:
                continue
            lot["qty_rem"] -= take
            if use_stc_hints:
                lot["stc_rem"] = max(0.0, lot.get("stc_rem", 0.0) - take)
            qty_needed -= take

            if not (start_d <= sell.date <= end_d):
                continue

            buy_ttbr = ttbr_resolver.get_ttbr(lot["currency"], lot["date"], mode=ttbr_mode)
            sell_ttbr = ttbr_resolver.get_ttbr(sell.currency, sell.date, mode=ttbr_mode)

            buy_cost_fx = take * lot["unit_cost_fx"]
            sell_proceeds_fx = take * sell_price
            fees_fx = sell.fees * (take / sell.quantity) if sell.quantity > 0 else 0.0

            cost_inr = round(buy_cost_fx * buy_ttbr.rate, 2)
            proceeds_inr = round(sell_proceeds_fx * sell_ttbr.rate, 2)
            fees_inr = round(fees_fx * sell_ttbr.rate, 2)
            gain_inr = round(proceeds_inr - cost_inr - fees_inr, 2)

            b_dt = datetime.date.fromisoformat(lot["date"])
            s_dt = datetime.date.fromisoformat(sell.date)
            holding_days = (s_dt - b_dt).days
            is_ltcg = is_long_term_foreign_equity(lot["date"], sell.date)
            pre_jul23 = sell.date < "2024-07-23"

            realized.append(
                RealizedGain(
                    ticker=sell.ticker,
                    company_name=sell.company_name or lot["company_name"] or sell.ticker,
                    broker=sell.broker,
                    account_id=sell.account_id,
                    buy_date=lot["date"],
                    sell_date=sell.date,
                    quantity=round(take, 6),
                    currency=sell.currency,
                    buy_price_fx=round(lot["unit_cost_fx"], 6),
                    sell_price_fx=round(sell_price, 6),
                    buy_cost_fx=round(buy_cost_fx, 4),
                    sell_proceeds_fx=round(sell_proceeds_fx, 4),
                    fees_fx=round(fees_fx, 4),
                    buy_ttbr_date=buy_ttbr.actual_date,
                    buy_ttbr=buy_ttbr.rate,
                    sell_ttbr_date=sell_ttbr.actual_date,
                    sell_ttbr=sell_ttbr.rate,
                    cost_inr=cost_inr,
                    proceeds_inr=proceeds_inr,
                    fees_inr=fees_inr,
                    gain_inr=gain_inr,
                    holding_days=holding_days,
                    gain_type="LTCG" if is_ltcg else "STCG",
                    quarter_bucket=quarter_bucket_for_date(sell.date, fy) if (fy and fy.lower() != "all") else "",
                    is_pre_jul23_2024=pre_jul23,
                    tax_rate_note="12.5% (no indexation)" if (is_ltcg and not pre_jul23) else (
                        "20% w/ indexation option" if is_ltcg else "Slab rate"
                    ),
                )
            )

        if qty_needed > 1e-5 and (start_d <= sell.date <= end_d):
            warnings.append(
                f"Unmatched SELL of {qty_needed:.4f} {sell.ticker} on {sell.date} ({sell.broker} {sell.account_id}): "
                "acquisition date/cost basis missing; provide earlier statement or cost basis for exact capital gain."
            )

    return realized, warnings


def _compute_slab_tax(normal_income: float, regime_rules: dict) -> float:
    """Compute progressive slab tax and Sec 87A rebate from tax_rules.json."""
    inc = max(0.0, normal_income)
    tax = 0.0
    rem = inc
    for bracket in regime_rules.get("slabs", []):
        width = bracket.get("width")
        rate = float(bracket.get("rate", 0.0))
        chunk = rem if width is None else min(rem, float(width))
        tax += chunk * rate
        rem -= chunk
        if rem <= 0:
            break
    limit = float(regime_rules.get("rebate_87a_limit", 0.0))
    if limit > 0 and inc <= limit:
        return 0.0
    if limit > 0 and regime_rules.get("rebate_87a_marginal_relief", False):
        excess = inc - limit
        if tax > excess:
            tax = excess
    return tax


def _lookup_surcharge_rate(total_income: float, regime_rules: dict) -> float:
    """Return applicable surcharge rate from configured brackets."""
    for bracket in regime_rules.get("surcharge_brackets", []):
        max_inc = bracket.get("max_income")
        if max_inc is None or total_income <= float(max_inc):
            return float(bracket.get("rate", 0.0))
    return 0.0


def _compute_tax_components(
    normal_income: float,
    ltcg_income: float,
    fy: str,
    regime: str,
    rules: Optional[dict] = None,
) -> Tuple[float, float, float, float, float]:
    """Return (slab_tax, ltcg_tax, surcharge, cess, total_tax) using tax_rules.json."""
    cfg = rules or load_tax_rules(fy)
    reg_key = regime.lower() if regime.lower() in cfg.get("regimes", {}) else "new"
    reg_rules = cfg["regimes"][reg_key]

    slab_tax = _compute_slab_tax(normal_income, reg_rules)
    ltcg_rate = float(cfg.get("foreign_ltcg_rate", 0.125))
    ltcg_cap = float(cfg.get("ltcg_surcharge_cap", 0.15))
    cess_rate = float(cfg.get("cess_rate", 0.04))

    ltcg_tax = max(0.0, ltcg_income) * ltcg_rate
    total_income = max(0.0, normal_income) + max(0.0, ltcg_income)
    s_normal_rate = _lookup_surcharge_rate(total_income, reg_rules)
    s_ltcg_rate = min(ltcg_cap, s_normal_rate)

    surcharge = slab_tax * s_normal_rate + ltcg_tax * s_ltcg_rate
    cess = (slab_tax + ltcg_tax + surcharge) * cess_rate
    total = slab_tax + ltcg_tax + surcharge + cess
    return round(slab_tax, 2), round(ltcg_tax, 2), round(surcharge, 2), round(cess, 2), round(total, 2)


def compute_advance_tax(
    dividends: List[DividendEvent],
    gains: List[RealizedGain],
    fy: str,
    regime: str = "new",
    base_other_income_inr: float = 0.0,
    tds_already_deducted_inr: float = 0.0,
    advance_tax_paid_inr: float = 0.0,
    marginal_slab_pct: Optional[float] = None,
    surcharge_pct: float = 0.0,
    as_of_date: Optional[str] = None,
    domestic_interest_inr: float = 0.0,
    rules_path: Optional[str] = None,
) -> TaxSummary:
    """Compute Indian tax, Form 67 FTC, and Sec 234C advance tax installments for the FY."""
    rules = load_tax_rules(fy, rules_path=rules_path)
    ltcg_rate = float(rules.get("foreign_ltcg_rate", 0.125))
    ltcg_cap = float(rules.get("ltcg_surcharge_cap", 0.15))
    cess_rate = float(rules.get("cess_rate", 0.04))
    adv_threshold = float(rules.get("advance_tax_threshold_inr", 10_000.0))
    y = parse_fy_start_year(fy)
    div_gross = round(sum(d.gross_inr for d in dividends), 2)
    div_wht = round(sum(d.wht_inr for d in dividends), 2)
    div_net = round(sum(d.net_inr for d in dividends), 2)

    stcg_total = round(sum(g.gain_inr for g in gains if g.gain_type == "STCG"), 2)
    ltcg_total = round(sum(g.gain_inr for g in gains if g.gain_type == "LTCG"), 2)
    # Net capital gains cannot be negative against dividend/salary; carry-forward loss handled cleanly
    net_stcg = stcg_total
    net_ltcg = ltcg_total
    # Intra-year set-off: STCL can offset STCG or LTCG; LTCL can only offset LTCG
    if net_stcg < 0 and net_ltcg > 0:
        offset = min(-net_stcg, net_ltcg)
        net_stcg += offset
        net_ltcg -= offset
    taxable_stcg = round(max(0.0, net_stcg), 2)
    taxable_ltcg = round(max(0.0, net_ltcg), 2)

    div_by_q: Dict[str, float] = {q: 0.0 for q in QUARTER_ORDER}
    wht_by_q: Dict[str, float] = {q: 0.0 for q in QUARTER_ORDER}
    stcg_by_q: Dict[str, float] = {q: 0.0 for q in QUARTER_ORDER}
    ltcg_by_q: Dict[str, float] = {q: 0.0 for q in QUARTER_ORDER}

    for d in dividends:
        qb = d.quarter_bucket or quarter_bucket_for_date(d.date, fy)
        if qb in div_by_q:
            div_by_q[qb] = round(div_by_q[qb] + d.gross_inr, 2)
            wht_by_q[qb] = round(wht_by_q[qb] + d.wht_inr, 2)
    for g in gains:
        qb = g.quarter_bucket or quarter_bucket_for_date(g.sell_date, fy)
        if qb in stcg_by_q:
            if g.gain_type == "STCG":
                stcg_by_q[qb] = round(stcg_by_q[qb] + g.gain_inr, 2)
            else:
                ltcg_by_q[qb] = round(ltcg_by_q[qb] + g.gain_inr, 2)

    notes: List[str] = []
    if net_stcg < 0 or net_ltcg < 0:
        notes.append(
            f"Unadjusted capital loss detected (STCL={min(0.0, net_stcg):.2f}, LTCL={min(0.0, net_ltcg):.2f} INR): "
            "capital losses cannot set off against dividend/salary income; eligible for 8-year carry-forward."
        )

    foreign_normal_inc = div_gross + taxable_stcg
    total_taxable_income = base_other_income_inr + foreign_normal_inc + taxable_ltcg
    dom_interest = round(max(0.0, domestic_interest_inr), 2)
    dom_interest_tax = 0.0

    if marginal_slab_pct is not None and base_other_income_inr == 0.0:
        # Standalone foreign-only mode using configured/passed slab %, surcharge %, LTCG rate & cess
        s_norm = max(0.0, surcharge_pct) / 100.0
        s_ltcg = min(ltcg_cap, s_norm)
        eff_slab_rate = (marginal_slab_pct / 100.0) * (1.0 + s_norm) * (1.0 + cess_rate)
        slab_tax = round(foreign_normal_inc * (marginal_slab_pct / 100.0), 2)
        ltcg_tax = round(taxable_ltcg * ltcg_rate, 2)
        surcharge = round(slab_tax * s_norm + ltcg_tax * s_ltcg, 2)
        cess = round((slab_tax + ltcg_tax + surcharge) * cess_rate, 2)
        gross_total_tax = round(slab_tax + ltcg_tax + surcharge + cess, 2)
        incremental_foreign_tax = gross_total_tax
        # Attribute Indian tax accurately per head so FSI OS + FSI CG == gross_total_tax
        indian_tax_on_div = round(div_gross * eff_slab_rate, 2)
        indian_tax_on_cg = round(max(0.0, gross_total_tax - indian_tax_on_div), 2)
        if dom_interest > 0:
            dom_interest_tax = round(dom_interest * eff_slab_rate, 2)
            notes.append(
                f"Optional domestic bank interest of ₹{dom_interest:,.2f} adds ₹{dom_interest_tax:,.2f} "
                f"at {eff_slab_rate * 100:.2f}% effective rate (excluded from foreign Schedule FSI/TR/FA)."
            )
        notes.append(
            f"Foreign-only advance tax computed using {marginal_slab_pct:.1f}% slab on dividends/STCG, "
            f"{ltcg_rate * 100:.1f}% on LTCG, {surcharge_pct:.0f}% surcharge (LTCG capped at {ltcg_cap * 100:.0f}%), "
            f"and {cess_rate * 100:.0f}% cess."
        )
    else:
        _, _, _, _, base_tax_only = _compute_tax_components(base_other_income_inr, 0.0, fy, regime, rules=rules)
        slab_tax, ltcg_tax, surcharge, cess, gross_total_tax = _compute_tax_components(
            base_other_income_inr + foreign_normal_inc,
            taxable_ltcg,
            fy,
            regime,
            rules=rules,
        )
        incremental_foreign_tax = round(max(0.0, gross_total_tax - base_tax_only), 2)
        avg_indian_rate = (gross_total_tax / total_taxable_income) if total_taxable_income > 0 else 0.0
        indian_tax_on_div = round(div_gross * avg_indian_rate, 2)
        indian_tax_on_cg = round(max(0.0, incremental_foreign_tax - indian_tax_on_div), 2)
        if dom_interest > 0:
            _, _, _, _, with_int_tax = _compute_tax_components(
                base_other_income_inr + foreign_normal_inc + dom_interest,
                taxable_ltcg,
                fy,
                regime,
                rules=rules,
            )
            dom_interest_tax = round(max(0.0, with_int_tax - gross_total_tax), 2)
        if base_other_income_inr == 0.0:
            notes.append(
                "Base salary/other Indian income set to 0 INR. Pass --slab 30 "
                "to see exact tax impact at your full slab bracket."
            )

    # Form 67 FTC cap: lower of Foreign Tax Paid (INR) and Indian Tax attributable to foreign dividend income
    ftc_allowed = round(min(div_wht, indian_tax_on_div), 2)
    net_tax_after_ftc = round(max(0.0, gross_total_tax - ftc_allowed), 2)
    net_liability = round(max(0.0, net_tax_after_ftc - tds_already_deducted_inr + dom_interest_tax), 2)
    adv_applicable = net_liability >= adv_threshold

    # Regular tax (non-dividend/non-CG base income tax after TDS)
    _, _, _, _, base_gross_tax = _compute_tax_components(base_other_income_inr, 0.0, fy, regime, rules=rules) if (
        marginal_slab_pct is None or base_other_income_inr > 0
    ) else (0.0, 0.0, 0.0, 0.0, 0.0)
    regular_net_tax = max(0.0, base_gross_tax - tds_already_deducted_inr)

    # Installment schedule (Sec 234C proviso: tax on div+CG arises only from that quarter onward)
    due_schedule = [
        ("Q1 (Jun 15)", f"{y}-06-15", 0.15, "Upto15Jun"),
        ("Q2 (Sep 15)", f"{y}-09-15", 0.45, "16JunTo15Sep"),
        ("Q3 (Dec 15)", f"{y}-12-15", 0.75, "16SepTo15Dec"),
        ("Q4 (Mar 15)", f"{y + 1}-03-15", 1.00, "16DecTo15Mar"),
        ("Year-End (Mar 31)", f"{y + 1}-03-31", 1.00, "16MarTo31Mar"),
    ]

    # Pre-compute cumulative incremental tax on foreign div+CG realized up to each bucket
    installments: List[AdvanceTaxInstallment] = []
    cum_div = 0.0
    cum_wht = 0.0
    cum_stcg = 0.0
    cum_ltcg = 0.0
    prev_cum_foreign_tax = 0.0

    for label, due_d, pct, q_key in due_schedule:
        cum_div += div_by_q[q_key]
        cum_wht += wht_by_q[q_key]
        cum_stcg += stcg_by_q[q_key]
        cum_ltcg += ltcg_by_q[q_key]

        c_stcg = max(0.0, cum_stcg)
        c_ltcg = max(0.0, cum_ltcg)
        if cum_stcg < 0 and c_ltcg > 0:
            c_ltcg = max(0.0, c_ltcg + cum_stcg)

        if marginal_slab_pct is not None and base_other_income_inr == 0.0:
            s_norm = max(0.0, surcharge_pct) / 100.0
            s_ltcg = min(ltcg_cap, s_norm)
            eff_slab_rate = (marginal_slab_pct / 100.0) * (1.0 + s_norm) * (1.0 + cess_rate)
            c_slab = (cum_div + c_stcg) * (marginal_slab_pct / 100.0)
            c_lt = c_ltcg * ltcg_rate
            c_sur = c_slab * s_norm + c_lt * s_ltcg
            c_tot = (c_slab + c_lt + c_sur) * (1.0 + cess_rate)
            c_ftc = min(cum_wht, cum_div * eff_slab_rate)
            cum_foreign_tax_net = round(max(0.0, c_tot - c_ftc), 2)
        else:
            _, _, _, _, c_tot = _compute_tax_components(
                base_other_income_inr + cum_div + c_stcg,
                c_ltcg,
                fy,
                regime,
                rules=rules,
            )
            c_tot_inc = base_other_income_inr + cum_div + c_stcg + c_ltcg
            c_avg = (c_tot / c_tot_inc) if c_tot_inc > 0 else 0.0
            c_ftc = min(cum_wht, cum_div * c_avg)
            cum_foreign_tax_net = round(max(0.0, (c_tot - base_gross_tax) - c_ftc), 2)

        win_tax = round(max(0.0, cum_foreign_tax_net - prev_cum_foreign_tax), 2)
        prev_cum_foreign_tax = cum_foreign_tax_net

        req_cum = round((regular_net_tax + dom_interest_tax + cum_foreign_tax_net) * pct, 2)
        net_pay_now = round(max(0.0, req_cum - advance_tax_paid_inr), 2)

        installments.append(
            AdvanceTaxInstallment(
                name=label,
                due_date=due_d,
                cumulative_pct=pct * 100.0,
                regular_tax_due=round((regular_net_tax + dom_interest_tax) * pct, 2),
                foreign_div_cg_tax_in_window=win_tax,
                cumulative_div_cg_tax_upto_due=cum_foreign_tax_net,
                required_cumulative_tax=req_cum,
                already_paid_cumulative=round(advance_tax_paid_inr, 2),
                net_payable_now=net_pay_now,
            )
        )

    if div_wht > 0:
        notes.append(
            f"Form 67 required before ITR due date to claim Foreign Tax Credit of ₹{ftc_allowed:,.2f} "
            f"(foreign TDS paid ₹{div_wht:,.2f}, Indian tax attributable to dividends ₹{indian_tax_on_div:,.2f})."
        )
    if as_of_date:
        notes.append(f"Installment status evaluated as of {as_of_date}.")

    return TaxSummary(
        financial_year=fy,
        regime=regime.lower(),
        dividend_gross_inr=div_gross,
        dividend_wht_inr=div_wht,
        dividend_net_inr=div_net,
        stcg_inr=stcg_total,
        ltcg_inr=ltcg_total,
        foreign_cg_total_inr=round(stcg_total + ltcg_total, 2),
        base_other_income_inr=round(base_other_income_inr, 2),
        total_taxable_income_inr=round(total_taxable_income, 2),
        tax_on_base_and_slab_inr=slab_tax,
        tax_on_ltcg_inr=ltcg_tax,
        surcharge_inr=surcharge,
        cess_inr=cess,
        gross_total_tax_inr=gross_total_tax,
        incremental_foreign_tax_inr=incremental_foreign_tax,
        ftc_allowed_inr=ftc_allowed,
        net_tax_after_ftc_inr=net_tax_after_ftc,
        tds_already_deducted_inr=round(tds_already_deducted_inr, 2),
        advance_tax_already_paid_inr=round(advance_tax_paid_inr, 2),
        net_tax_liability_for_advance_tax_inr=net_liability,
        advance_tax_applicable=adv_applicable,
        installments=installments,
        dividend_by_quarter=div_by_q,
        stcg_by_quarter=stcg_by_q,
        ltcg_by_quarter=ltcg_by_q,
        notes=notes,
        taxable_stcg_inr=taxable_stcg,
        taxable_ltcg_inr=taxable_ltcg,
        indian_tax_on_dividends_inr=indian_tax_on_div,
        indian_tax_on_cg_inr=indian_tax_on_cg,
        marginal_slab_pct=marginal_slab_pct,
        surcharge_pct=surcharge_pct,
        domestic_interest_inr=dom_interest,
        domestic_interest_tax_inr=dom_interest_tax,
    )
