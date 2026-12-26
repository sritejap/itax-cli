"""Core data models for foreign broker statements, tax computation, and Schedule FA."""

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class BrokerAccount:
    broker: str  # "IBKR", "MORGAN_STANLEY", "INDMONEY", "GENERIC"
    account_id: str
    institution_name: str
    institution_address: str
    institution_zip: str
    country_name: str = "UNITED STATES OF AMERICA"
    country_code: str = "2"  # Income Tax Portal internal code for USA
    opening_date: str = ""
    ownership_status: str = "OWNER"  # OWNER, BENEFICIAL_OWNER, BENIFICIARY
    base_currency: str = "USD"


@dataclass
class DividendEvent:
    date: str  # YYYY-MM-DD (pay/distribution date)
    ticker: str
    company_name: str
    gross_amount: float
    withholding_tax: float = 0.0
    net_amount: float = 0.0
    currency: str = "USD"
    broker: str = ""
    account_id: str = ""
    isin: str = ""
    issuer_country: str = "US"
    description: str = ""
    source_file: str = ""
    # Computed INR & tax fields
    rule115_date: str = ""
    ttbr_rate: Optional[float] = None
    ttbr_actual_date: str = ""
    ttbr_source: str = ""
    gross_inr: float = 0.0
    wht_inr: float = 0.0
    net_inr: float = 0.0
    quarter_bucket: str = ""  # Upto15Jun, 16JunTo15Sep, 16SepTo15Dec, 16DecTo15Mar, 16MarTo31Mar


@dataclass
class TradeEvent:
    date: str  # YYYY-MM-DD
    trade_type: str  # BUY, SELL, VEST, ESPP_PURCHASE, DRIP, SELL_TO_COVER, TRANSFER_IN, SPLIT
    ticker: str
    company_name: str
    quantity: float  # always positive (for SPLIT, additional split shares or factor)
    price_per_unit: float
    gross_amount: float  # price * quantity (positive)
    fees: float = 0.0  # positive commission/fee in currency
    currency: str = "USD"
    broker: str = ""
    account_id: str = ""
    lot_id: str = ""
    isin: str = ""
    issuer_country: str = "US"
    description: str = ""
    source_file: str = ""
    is_rsu_or_espp: bool = False
    split_ratio: float = 1.0  # e.g. 8.0 for "Split 8 for 1"
    require_exact_lot: bool = False  # True if sale must not consume unrelated end-of-period snapshots
    preferred_acq_date: str = ""  # Restrict FIFO match to lots acquired on this exact date (e.g. RSU sell-to-cover)
    stc_hint: float = 0.0  # Exact shares sold-to-cover from this specific RSU release grant, if reported


@dataclass
class CashBalancePoint:
    date: str  # YYYY-MM-DD
    balance: float
    currency: str = "USD"
    broker: str = ""
    account_id: str = ""
    label: str = ""


@dataclass
class HoldingSnapshot:
    ticker: str
    company_name: str
    quantity: float
    cost_basis: float = 0.0
    cost_price: float = 0.0
    close_price: float = 0.0
    market_value: float = 0.0
    currency: str = "USD"
    broker: str = ""
    account_id: str = ""
    acquisition_date: str = ""
    as_of_date: str = ""
    isin: str = ""
    issuer_country: str = "US"
    lot_id: str = ""
    source_file: str = ""
    is_end_snapshot: bool = False  # True when statement is an end-of-period holdings snapshot


@dataclass
class StatementBundle:
    accounts: List[BrokerAccount] = field(default_factory=list)
    dividends: List[DividendEvent] = field(default_factory=list)
    trades: List[TradeEvent] = field(default_factory=list)
    cash_points: List[CashBalancePoint] = field(default_factory=list)
    holdings: List[HoldingSnapshot] = field(default_factory=list)
    precomputed_fa_a2: List["ScheduleFARowA2"] = field(default_factory=list)
    precomputed_fa_a3: List["ScheduleFARowA3"] = field(default_factory=list)
    precomputed_fa_year: Optional[int] = None
    warnings: List[str] = field(default_factory=list)
    source_files: List[str] = field(default_factory=list)


@dataclass
class RealizedGain:
    ticker: str
    company_name: str
    broker: str
    account_id: str
    buy_date: str
    sell_date: str
    quantity: float
    currency: str
    buy_price_fx: float
    sell_price_fx: float
    buy_cost_fx: float
    sell_proceeds_fx: float
    fees_fx: float
    buy_ttbr_date: str
    buy_ttbr: float
    sell_ttbr_date: str
    sell_ttbr: float
    cost_inr: float
    proceeds_inr: float
    fees_inr: float
    gain_inr: float
    holding_days: int
    gain_type: str  # "STCG" or "LTCG"
    quarter_bucket: str
    is_pre_jul23_2024: bool = False
    tax_rate_note: str = ""


@dataclass
class ScheduleFARowA2:
    country_name: str
    country_code: str
    institution_name: str
    institution_address: str
    zip_code: str
    account_number: str
    status: str  # OWNER, BENEFICIAL_OWNER, BENIFICIARY
    opening_date: str  # YYYY-MM-DD
    peak_balance_inr: float
    closing_balance_inr: float
    nature_of_amount: str  # I, D, S, O, N
    amount_paid_credited_inr: float
    broker: str = ""
    peak_date: str = ""
    peak_fx: float = 0.0
    closing_fx: float = 0.0
    ttbr_peak_rate: float = 0.0
    ttbr_closing_rate: float = 0.0


@dataclass
class ScheduleFARowA3:
    country_name: str
    country_code: str
    entity_name: str
    entity_address: str
    zip_code: str
    nature_of_entity: str  # e.g. "Listed Company" or "Company"
    acquisition_date: str  # YYYY-MM-DD
    initial_value_inr: float
    peak_value_inr: float
    closing_balance_inr: float
    gross_amount_credited_inr: float
    gross_proceeds_inr: float
    ticker: str = ""
    broker: str = ""
    account_id: str = ""
    quantity_acquired: float = 0.0
    quantity_closing: float = 0.0
    peak_date: str = ""
    valuation_note: str = ""


@dataclass
class AdvanceTaxInstallment:
    name: str
    due_date: str  # YYYY-MM-DD
    cumulative_pct: float
    regular_tax_due: float
    foreign_div_cg_tax_in_window: float
    cumulative_div_cg_tax_upto_due: float
    required_cumulative_tax: float
    already_paid_cumulative: float
    net_payable_now: float


@dataclass
class ScheduleFSIRow:
    country_name: str
    country_code: str
    tin_number: str
    income_head: str  # "Capital Gains" or "Other Sources"
    head_code: str  # "CG" or "OS"
    income_inr: float
    tax_paid_outside_india_inr: float
    tax_payable_in_india_inr: float
    tax_relief_available_inr: float
    dtaa_article: str = ""
    relief_section: str = "90"
    note: str = ""


@dataclass
class ScheduleTRRow:
    country_name: str
    country_code: str
    tin_number: str
    tax_paid_outside_india_inr: float
    tax_relief_available_inr: float
    relief_section: str = "90"
    tax_relief_sec90_inr: float = 0.0
    tax_relief_sec91_inr: float = 0.0
    is_refunded: str = "N"


@dataclass
class Form67Row:
    country_name: str
    country_code: str
    nature_of_income: str
    dtaa_article: str
    income_inr: float
    foreign_tax_paid_inr: float
    indian_tax_attributable_inr: float
    effective_indian_rate_pct: float
    foreign_tax_rate_pct: float
    ftc_claimed_inr: float
    relief_section: str = "90"
    note: str = ""


@dataclass
class TaxSummary:
    financial_year: str
    regime: str
    dividend_gross_inr: float
    dividend_wht_inr: float
    dividend_net_inr: float
    stcg_inr: float
    ltcg_inr: float
    foreign_cg_total_inr: float
    base_other_income_inr: float
    total_taxable_income_inr: float
    tax_on_base_and_slab_inr: float
    tax_on_ltcg_inr: float
    surcharge_inr: float
    cess_inr: float
    gross_total_tax_inr: float
    incremental_foreign_tax_inr: float
    ftc_allowed_inr: float
    net_tax_after_ftc_inr: float
    tds_already_deducted_inr: float
    advance_tax_already_paid_inr: float
    net_tax_liability_for_advance_tax_inr: float
    advance_tax_applicable: bool
    installments: List[AdvanceTaxInstallment] = field(default_factory=list)
    dividend_by_quarter: Dict[str, float] = field(default_factory=dict)
    stcg_by_quarter: Dict[str, float] = field(default_factory=dict)
    ltcg_by_quarter: Dict[str, float] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    taxable_stcg_inr: float = 0.0
    taxable_ltcg_inr: float = 0.0
    indian_tax_on_dividends_inr: float = 0.0
    indian_tax_on_cg_inr: float = 0.0
    marginal_slab_pct: Optional[float] = None
    surcharge_pct: float = 0.0
    domestic_interest_inr: float = 0.0
    domestic_interest_tax_inr: float = 0.0
