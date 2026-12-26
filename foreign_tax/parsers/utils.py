"""Shared parsing utilities and entity/broker metadata helpers."""

import re
from typing import Dict, Iterable, List, Optional, Tuple

from ..ttbr import normalize_date


# Clean corporate metadata (without commas so Schedule FA CSV uploads pass validation)
ENTITY_DIRECTORY: Dict[str, Dict[str, str]] = {
    "AAPL": {
        "name": "Apple Inc",
        "address": "One Apple Park Way Cupertino CA",
        "zip": "95014",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "MSFT": {
        "name": "Microsoft Corporation",
        "address": "One Microsoft Way Redmond WA",
        "zip": "98052",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "GOOGL": {
        "name": "Alphabet Inc",
        "address": "1600 Amphitheatre Parkway Mountain View CA",
        "zip": "94043",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "GOOG": {
        "name": "Alphabet Inc",
        "address": "1600 Amphitheatre Parkway Mountain View CA",
        "zip": "94043",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "AMZN": {
        "name": "Amazon.com Inc",
        "address": "410 Terry Ave N Seattle WA",
        "zip": "98109",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "META": {
        "name": "Meta Platforms Inc",
        "address": "1 Meta Way Menlo Park CA",
        "zip": "94025",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "NVDA": {
        "name": "NVIDIA Corporation",
        "address": "2788 San Tomas Expressway Santa Clara CA",
        "zip": "95051",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "TSLA": {
        "name": "Tesla Inc",
        "address": "1 Tesla Road Austin TX",
        "zip": "78725",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "NFLX": {
        "name": "Netflix Inc",
        "address": "121 Albright Way Los Gatos CA",
        "zip": "95032",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "ORCL": {
        "name": "Oracle Corporation",
        "address": "2300 Oracle Way Austin TX",
        "zip": "78741",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "CRM": {
        "name": "Salesforce Inc",
        "address": "415 Mission Street San Francisco CA",
        "zip": "94105",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "ADBE": {
        "name": "Adobe Inc",
        "address": "345 Park Avenue San Jose CA",
        "zip": "95110",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "INTC": {
        "name": "Intel Corporation",
        "address": "2200 Mission College Blvd Santa Clara CA",
        "zip": "95054",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "AMD": {
        "name": "Advanced Micro Devices Inc",
        "address": "2485 Augustine Drive Santa Clara CA",
        "zip": "95054",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "AVGO": {
        "name": "Broadcom Inc",
        "address": "3421 Hillview Avenue Palo Alto CA",
        "zip": "94304",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "QCOM": {
        "name": "Qualcomm Incorporated",
        "address": "5775 Morehouse Drive San Diego CA",
        "zip": "92121",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "UBER": {
        "name": "Uber Technologies Inc",
        "address": "1725 3rd Street San Francisco CA",
        "zip": "94158",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "V": {
        "name": "Visa Inc",
        "address": "900 Metro Center Blvd Foster City CA",
        "zip": "94404",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "MA": {
        "name": "Mastercard Incorporated",
        "address": "2000 Purchase Street Purchase NY",
        "zip": "10577",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "JPM": {
        "name": "JPMorgan Chase and Co",
        "address": "383 Madison Avenue New York NY",
        "zip": "10179",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "BRK.B": {
        "name": "Berkshire Hathaway Inc",
        "address": "3555 Farnam Street Omaha NE",
        "zip": "68131",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "SPY": {
        "name": "SPDR S&P 500 ETF Trust",
        "address": "One Iron Street Boston MA",
        "zip": "02210",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "ETF / Fund",
    },
    "VOO": {
        "name": "Vanguard S&P 500 ETF",
        "address": "100 Vanguard Blvd Malvern PA",
        "zip": "19355",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "ETF / Fund",
    },
    "VTI": {
        "name": "Vanguard Total Stock Market ETF",
        "address": "100 Vanguard Blvd Malvern PA",
        "zip": "19355",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "ETF / Fund",
    },
    "QQQ": {
        "name": "Invesco QQQ Trust",
        "address": "3500 Lacey Road Downers Grove IL",
        "zip": "60515",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "ETF / Fund",
    },
    "SCHD": {
        "name": "Schwab US Dividend Equity ETF",
        "address": "211 Main Street San Francisco CA",
        "zip": "94105",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "ETF / Fund",
    },
    "TEAM": {
        "name": "Atlassian Corporation",
        "address": "350 Bush Street Floor 13 San Francisco CA",
        "zip": "94104",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "AKAM": {
        "name": "Akamai Technologies Inc",
        "address": "145 Broadway Cambridge MA",
        "zip": "02142",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "ANET": {
        "name": "Arista Networks Inc",
        "address": "5453 Great America Parkway Santa Clara CA",
        "zip": "95054",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "BABA": {
        "name": "Alibaba Group Holding Limited ADR",
        "address": "960-1 West Wen Yi Road Hangzhou China",
        "zip": "311121",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "CRWV": {
        "name": "CoreWeave Inc",
        "address": "290 West Mount Pleasant Avenue Livingston NJ",
        "zip": "07039",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "FCX": {
        "name": "Freeport McMoRan Inc",
        "address": "333 North Central Avenue Phoenix AZ",
        "zip": "85004",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "GFS": {
        "name": "GlobalFoundries Inc",
        "address": "400 Stonebreak Road Extension Malta NY",
        "zip": "12020",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "IBKR": {
        "name": "Interactive Brokers Group Inc",
        "address": "One Pickwick Plaza Greenwich CT",
        "zip": "06830",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "ISRG": {
        "name": "Intuitive Surgical Inc",
        "address": "1020 Kifer Road Sunnyvale CA",
        "zip": "94086",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "MNDY": {
        "name": "monday.com Ltd",
        "address": "6 Yitzhak Sadeh Street Tel Aviv Israel",
        "zip": "6777506",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "MP": {
        "name": "MP Materials Corp",
        "address": "1700 S Pavilion Center Drive Las Vegas NV",
        "zip": "89135",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "MU": {
        "name": "Micron Technology Inc",
        "address": "8000 South Federal Way Boise ID",
        "zip": "83716",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "NXPI": {
        "name": "NXP Semiconductors NV",
        "address": "High Tech Campus 60 Eindhoven Netherlands",
        "zip": "5656",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "ONDS": {
        "name": "Ondas Holdings Inc",
        "address": "1 Marina Park Drive Boston MA",
        "zip": "02210",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "SMCI": {
        "name": "Super Micro Computer Inc",
        "address": "980 Rock Avenue San Jose CA",
        "zip": "95131",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "SNDK": {
        "name": "SanDisk Corporation",
        "address": "951 SanDisk Drive Milpitas CA",
        "zip": "95035",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "SPCX": {
        "name": "Space Exploration Technologies Corp",
        "address": "1 Rocket Road Starbase TX",
        "zip": "78521",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "TER": {
        "name": "Teradyne Inc",
        "address": "600 Riverpark Drive North Reading MA",
        "zip": "01864",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "TMO": {
        "name": "Thermo Fisher Scientific Inc",
        "address": "168 Third Avenue Waltham MA",
        "zip": "02451",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "TSM": {
        "name": "Taiwan Semiconductor Manufacturing Co ADR",
        "address": "No 8 Li Hsin Road 6 Hsinchu Taiwan",
        "zip": "30078",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
    "VST": {
        "name": "Vistra Corp",
        "address": "6555 Sierra Drive Irving TX",
        "zip": "75039",
        "country": "UNITED STATES OF AMERICA",
        "country_code": "2",
        "nature": "Listed Company",
    },
}

COMPANY_NAME_TO_TICKER: Dict[str, str] = {
    "apple": "AAPL",
    "microsoft": "MSFT",
    "alphabet": "GOOGL",
    "amazon": "AMZN",
    "meta platforms": "META",
    "nvidia": "NVDA",
    "tesla": "TSLA",
    "netflix": "NFLX",
    "oracle": "ORCL",
    "salesforce": "CRM",
    "adobe": "ADBE",
    "intel": "INTC",
    "advanced micro devices": "AMD",
    "broadcom": "AVGO",
    "qualcomm": "QCOM",
    "uber": "UBER",
    "visa": "V",
    "mastercard": "MA",
    "jpmorgan": "JPM",
    "berkshire hathaway": "BRK.B",
    "atlassian": "TEAM",
    "akamai": "AKAM",
    "arista": "ANET",
    "alibaba": "BABA",
    "coreweave": "CRWV",
    "freeport": "FCX",
    "globalfoundries": "GFS",
    "interactive brokers": "IBKR",
    "intuitive surgical": "ISRG",
    "monday.com": "MNDY",
    "mp materials": "MP",
    "micron": "MU",
    "nxp semiconductors": "NXPI",
    "ondas": "ONDS",
    "sandisk": "SNDK",
    "space exploration": "SPCX",
    "spacex": "SPCX",
    "super micro computer": "SMCI",
    "teradyne": "TER",
    "thermo fisher": "TMO",
    "taiwan semiconductor": "TSM",
    "vistra": "VST",
    "airwa": "AIRWA",
}


def resolve_ticker_from_company(name: str) -> str:
    low = (name or "").strip().lower()
    for key, ticker in COMPANY_NAME_TO_TICKER.items():
        if key in low:
            return ticker
    return ""

BROKER_DEFAULTS: Dict[str, Dict[str, str]] = {
    "IBKR": {
        "institution_name": "Interactive Brokers LLC",
        "institution_address": "One Pickwick Plaza Greenwich CT",
        "institution_zip": "06830",
        "country_name": "UNITED STATES OF AMERICA",
        "country_code": "2",
    },
    "MORGAN_STANLEY": {
        "institution_name": "Morgan Stanley Smith Barney LLC",
        "institution_address": "1585 Broadway New York NY",
        "institution_zip": "10036",
        "country_name": "UNITED STATES OF AMERICA",
        "country_code": "2",
    },
    "ETRADE": {
        "institution_name": "E TRADE Securities LLC Morgan Stanley",
        "institution_address": "PO Box 484 Jersey City NJ",
        "institution_zip": "07303",
        "country_name": "UNITED STATES OF AMERICA",
        "country_code": "2",
    },
    "INDMONEY": {
        "institution_name": "DriveWealth LLC INDmoney US Stocks",
        "institution_address": "15 Exchange Place Jersey City NJ",
        "institution_zip": "07302",
        "country_name": "UNITED STATES OF AMERICA",
        "country_code": "2",
    },
}


def clean_csv_text(text: str) -> str:
    """Remove commas and collapse whitespace so portal CSV parsers never split columns."""
    s = (text or "").replace(",", " ").replace("\r", " ").replace("\n", " ")
    return " ".join(s.split()).strip()


def parse_number(val: object, default: float = 0.0) -> float:
    """Parse monetary/numeric strings including $(1,234.56), ₹1,234, USD 12.34, etc."""
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s or s in ("-", "--", "N/A", "NA", "null", "None"):
        return default
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()
    if s.startswith("-"):
        negative = True
        s = s[1:].strip()
    # Strip currency symbols/codes and commas
    s = re.sub(r"^(USD|EUR|GBP|INR|CAD|AUD|SGD|CHF|JPY|US\$|\$|₹|€|£)\s*", "", s, flags=re.IGNORECASE)
    s = s.replace(",", "").replace("$", "").replace("₹", "").replace("%", "").strip()
    match = re.search(r"-?\d+(?:\.\d+)?", s)
    if not match:
        return default
    num = float(match.group(0))
    return -abs(num) if negative else num


def safe_date(val: object) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in ("-", "--", "N/A", "NA"):
        return None
    try:
        return normalize_date(s)
    except ValueError:
        return None


def extract_ticker_from_description(desc: str) -> str:
    """Extract ticker from strings like 'AAPL(US0378331005) Cash Dividend USD 0.25'."""
    if not desc:
        return ""
    s = desc.strip()
    # IBKR format: AAPL(US0378331005) ... or MSFT (US5949181045) ...
    m = re.match(r"^([A-Z0-9.\-]{1,10})\s*\([A-Z]{2}[A-Z0-9]{9,10}\)", s)
    if m:
        return m.group(1).upper()
    # Format: "AAPL - Apple Inc" or "Dividend - AAPL"
    m = re.match(r"^([A-Z]{1,6}(?:\.[A-Z])?)\s*[-:]\s*", s)
    if m:
        return m.group(1).upper()
    # Look for ticker in parentheses e.g. "Apple Inc. (AAPL)"
    m = re.search(r"\(([A-Z]{1,6}(?:\.[A-Z])?)\)", s)
    if m:
        return m.group(1).upper()
    # First all-caps token <= 6 chars that isn't a common word
    stop = {"USD", "EUR", "GBP", "INR", "CASH", "DIV", "TAX", "US", "WHT", "FOR", "ON", "PER", "SHARE", "SHS"}
    for tok in re.findall(r"\b[A-Z]{1,6}(?:\.[A-Z])?\b", s):
        if tok not in stop:
            return tok
    return ""


def extract_isin_from_description(desc: str) -> str:
    if not desc:
        return ""
    m = re.search(r"\b([A-Z]{2}[A-Z0-9]{9}\d)\b", desc)
    return m.group(1) if m else ""


def infer_country_from_isin(isin: str) -> Tuple[str, str]:
    """Return (country_name, portal_country_code) best guess from ISIN prefix."""
    if not isin or len(isin) < 2:
        return "UNITED STATES OF AMERICA", "2"
    prefix = isin[:2].upper()
    mapping = {
        "US": ("UNITED STATES OF AMERICA", "2"),
        "GB": ("UNITED KINGDOM", "44"),
        "IE": ("IRELAND", "353"),
        "CA": ("CANADA", "1"),
        "DE": ("GERMANY", "49"),
        "NL": ("NETHERLANDS", "31"),
        "CH": ("SWITZERLAND", "41"),
        "SG": ("SINGAPORE", "65"),
    }
    return mapping.get(prefix, ("UNITED STATES OF AMERICA", "2"))


def lookup_entity_metadata(ticker: str, fallback_name: str = "", isin: str = "") -> Dict[str, str]:
    t = (ticker or "").strip().upper()
    if t in ENTITY_DIRECTORY:
        return dict(ENTITY_DIRECTORY[t])
    country_name, country_code = infer_country_from_isin(isin)
    return {
        "name": clean_csv_text(fallback_name or t or "Foreign Equity"),
        "address": "Foreign Listed Entity Address Verify",
        "zip": "00000",
        "country": country_name,
        "country_code": country_code,
        "nature": "Listed Company",
    }


def normalize_header(h: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (h or "").lower()).strip()


def find_table_header(
    rows: List[List[str]],
    required_any: Iterable[str],
    min_matches: int = 2,
    max_scan_rows: int = 40,
) -> Optional[Tuple[int, Dict[str, int]]]:
    """Find the first row that looks like a table header and return (row_idx, {normalized_header: col_idx})."""
    targets = [normalize_header(k) for k in required_any]
    for idx, row in enumerate(rows[:max_scan_rows]):
        norm_cells = [normalize_header(c) for c in row]
        matches = 0
        for t in targets:
            if any(t == cell or t in cell for cell in norm_cells if cell):
                matches += 1
        if matches >= min_matches:
            col_map: Dict[str, int] = {}
            for c_idx, cell in enumerate(norm_cells):
                if cell and cell not in col_map:
                    col_map[cell] = c_idx
            return idx, col_map
    return None


def pick_col(row: List[str], col_map: Dict[str, int], aliases: Iterable[str]) -> str:
    """Return cell value matching the first available column alias (exact first, then substring)."""
    norm_aliases = [normalize_header(a) for a in aliases]
    for alias in norm_aliases:
        if alias in col_map:
            idx = col_map[alias]
            return row[idx].strip() if idx < len(row) else ""
    for alias in norm_aliases:
        for hdr, idx in col_map.items():
            if alias and (alias in hdr or hdr in alias):
                return row[idx].strip() if idx < len(row) else ""
    return ""
