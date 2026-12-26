"""SBI TTBR (Telegraphic Transfer Buying Rate) and historical price resolution engine."""

import csv
import datetime
import importlib.util
import io
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple


DEFAULT_CACHE_DIR = Path.home() / ".cache" / "foreign-tax-cli"
USER_SBI_SCRAPER_PATH = Path(__file__).resolve().parents[2] / "sbi_forex_scraper.py"

SAHILGUPTA_RAW_URL = (
    "https://raw.githubusercontent.com/sahilgupta/sbi-fx-ratekeeper/main/csv_files/"
    "SBI_REFERENCE_RATES_{currency}.csv"
)
SAHILGUPTA_SUPPORTED = {"USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "SGD", "HKD", "AED"}

# Map ISO currency codes to officialforexrates.com table currency keys
OFFER_CURRENCY_KEYS = {
    "USD": "USD/INR",
    "EUR": "EUR/INR",
    "GBP": "GBP/INR",
    "JPY": "JPY/INR",
    "CAD": "CAD/INR",
    "AUD": "AUD/INR",
    "CHF": "CHF/INR",
    "SGD": "SGD/INR",
    "HKD": "HKD/INR",
    "AED": "AED/INR",
}


class MissingTTBRRateError(RuntimeError):
    """Raised when no SBI TTBR rate can be resolved for a required date/currency."""


@dataclass
class TTBRResult:
    currency: str
    event_date: str
    specified_date: str
    actual_date: str
    rate: float
    fallback_used: bool
    source: str


def normalize_date(date_str: str) -> str:
    """Normalize common date strings to YYYY-MM-DD."""
    s = (date_str or "").strip()
    if not s:
        raise ValueError("Empty date string")
    # Strip time component if present (e.g. "2026-07-15, 10:22:01", "2026-07-15T10:22:01", "2026-07-15 10:22:01")
    if "T" in s:
        s = s.split("T", 1)[0].strip()
    elif "," in s and not any(c.isalpha() for c in s):
        s = s.split(",", 1)[0].strip()
    elif " " in s and not any(m in s for m in ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")):
        parts = s.split(" ")
        if len(parts[0]) >= 8 and ("-" in parts[0] or "/" in parts[0]):
            s = parts[0].rstrip(",")
    s = s.rstrip(",").strip()

    formats = (
        "%Y-%m-%d",
        "%Y%m%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%m/%d/%Y",
        "%d-%b-%Y",
        "%d-%b-%y",
        "%d %b %Y",
        "%b %d, %Y",
        "%B %d, %Y",
        "%Y/%m/%d",
    )
    for fmt in formats:
        try:
            return datetime.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date format: {date_str!r}")


def last_day_of_prev_month(date_str: str) -> str:
    """Return last calendar day of the month immediately preceding date_str (Rule 115 / Rule 128)."""
    d = datetime.date.fromisoformat(normalize_date(date_str))
    first_of_this_month = d.replace(day=1)
    prev_month_end = first_of_this_month - datetime.timedelta(days=1)
    return prev_month_end.isoformat()


def _load_user_sbi_scraper():
    """Dynamically load sibling sbi_forex_scraper.py if present."""
    if not USER_SBI_SCRAPER_PATH.exists():
        return None
    try:
        spec = importlib.util.spec_from_file_location("sbi_forex_scraper", str(USER_SBI_SCRAPER_PATH))
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    except Exception:
        return None
    return None


def _normalize_rate_unit(currency: str, raw_rate: float) -> float:
    """SBI publishes JPY/INR per 100 JPY (typically ~50-70); normalize to per-1 unit."""
    curr = currency.upper()
    if curr == "JPY" and raw_rate > 5.0:
        return round(raw_rate / 100.0, 6)
    return raw_rate


class TTBRResolver:
    """Resolves SBI TT Buying Rates using local cache, custom files, GitHub ratekeeper, and SBIForexScraper."""

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        offline: bool = False,
        rates_file: Optional[str] = None,
        default_fallback_rate: Optional[float] = None,
    ):
        self.cache_dir = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
        self.cache_path = self.cache_dir / "ttbr_cache.json"
        self.offline = offline
        self.default_fallback_rate = default_fallback_rate
        # Structure: { "USD": { "2026-06-30": {"rate": 85.4, "source": "..."} } }
        self.rates: Dict[str, Dict[str, Dict[str, object]]] = {}
        self.synced_currencies: set = set()
        self._github_attempted: set = set()
        self._scraper = None
        self._scraper_failed = False

        self._load_cache()
        if rates_file:
            self.load_rates_file(rates_file)

    def _load_cache(self) -> None:
        if self.cache_path.exists():
            try:
                data = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    rates = data.get("rates", data)
                    if isinstance(rates, dict):
                        for curr, entries in rates.items():
                            if isinstance(entries, dict):
                                self.rates[curr.upper()] = dict(entries)
                    for c in data.get("synced_currencies", []):
                        self.synced_currencies.add(c.upper())
            except Exception:
                pass

    def save_cache(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "synced_currencies": sorted(self.synced_currencies),
            "rates": self.rates,
        }
        self.cache_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def add_rate(self, currency: str, date_str: str, rate: float, source: str = "manual") -> None:
        curr = currency.upper()
        d_norm = normalize_date(date_str)
        norm_rate = _normalize_rate_unit(curr, float(rate))
        if norm_rate <= 0:
            return
        self.rates.setdefault(curr, {})[d_norm] = {"rate": norm_rate, "source": source}

    def load_rates_file(self, path_str: str, default_currency: str = "USD") -> int:
        """Load rates from a CSV or JSON file (supports sahilgupta/sbi-fx-ratekeeper CSV and simple formats)."""
        path = Path(path_str)
        if not path.exists():
            raise FileNotFoundError(f"Rates file not found: {path}")

        count = 0
        if path.suffix.lower() == ".json":
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, (int, float)):
                        self.add_rate(default_currency, k, float(v), source=f"file:{path.name}")
                        count += 1
                    elif isinstance(v, dict):
                        # Either {"USD": {"2026-06-30": 85.4}} or {"2026-06-30": {"USD": 85.4}}
                        if len(k) == 3 and k.isalpha():
                            for d_key, r_val in v.items():
                                val = r_val["rate"] if isinstance(r_val, dict) else r_val
                                self.add_rate(k, d_key, float(val), source=f"file:{path.name}")
                                count += 1
                        else:
                            for c_key, r_val in v.items():
                                val = r_val["rate"] if isinstance(r_val, dict) else r_val
                                self.add_rate(c_key, k, float(val), source=f"file:{path.name}")
                                count += 1
        else:
            text = path.read_text(encoding="utf-8-sig")
            count += self._ingest_csv_text(text, default_currency=default_currency, source=f"file:{path.name}")

        self.save_cache()
        return count

    def _ingest_csv_text(self, text: str, default_currency: str = "USD", source: str = "csv") -> int:
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            return 0
        headers = {h.strip().upper(): h for h in reader.fieldnames if h}
        count = 0
        for row in reader:
            date_val = (
                row.get(headers.get("DATE", ""))
                or row.get(headers.get("DT", ""))
                or row.get(headers.get("DAY", ""))
            )
            if not date_val:
                continue
            try:
                d_norm = normalize_date(date_val)
            except ValueError:
                continue

            curr = (row.get(headers.get("CURRENCY", "")) or default_currency).strip().upper()
            tt_str = (
                row.get(headers.get("TT BUY", ""))
                or row.get(headers.get("TT_BUY", ""))
                or row.get(headers.get("TTBR", ""))
                or row.get(headers.get("RATE", ""))
                or row.get(headers.get("USD/INR", ""))
                or row.get(headers.get(f"{curr}/INR", ""))
            )
            if not tt_str:
                continue
            tt_clean = tt_str.strip().replace(",", "")
            if tt_clean in ("", "N/A", "NA", "-", "0", "0.0", "0.00"):
                continue
            try:
                val = float(tt_clean)
            except ValueError:
                continue
            if val > 0:
                self.add_rate(curr, d_norm, val, source=source)
                count += 1
        return count

    def sync_github_rates(self, currencies: Iterable[str] = ("USD",), timeout: int = 15) -> Dict[str, int]:
        """Download historical SBI TTBR CSVs from sahilgupta/sbi-fx-ratekeeper."""
        results: Dict[str, int] = {}
        if self.offline:
            return results

        for curr in currencies:
            c = curr.upper()
            self._github_attempted.add(c)
            if c not in SAHILGUPTA_SUPPORTED:
                results[c] = 0
                continue
            url = SAHILGUPTA_RAW_URL.format(currency=c)
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "foreign-tax-cli/0.1 (+local-tax-tool)"},
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    csv_text = resp.read().decode("utf-8", errors="replace")
                added = self._ingest_csv_text(csv_text, default_currency=c, source="github:sbi-fx-ratekeeper")
                self.synced_currencies.add(c)
                results[c] = added
            except Exception as exc:
                print(f"Warning: Could not sync GitHub TTBR CSV for {c}: {exc}", file=sys.stderr)
                results[c] = 0

        if any(v > 0 for v in results.values()):
            self.save_cache()
        return results

    def _get_scraper(self):
        if self._scraper is not None or self._scraper_failed:
            return self._scraper
        mod = _load_user_sbi_scraper()
        if mod and hasattr(mod, "SBIForexScraper"):
            try:
                self._scraper = mod.SBIForexScraper()
                return self._scraper
            except Exception:
                self._scraper_failed = True
                return None
        self._scraper_failed = True
        return None

    def _fetch_from_officialforexrates(self, currency: str, date_str: str) -> Optional[Tuple[str, float]]:
        if self.offline:
            return None
        scraper = self._get_scraper()
        if not scraper:
            return None
        key = OFFER_CURRENCY_KEYS.get(currency.upper(), f"{currency.upper()}/INR")
        try:
            res = scraper.get_rates_for_date(date_str, fallback=True, max_fallback_days=10)
            if res and res.get("rates") and key in res["rates"]:
                tt_buy = res["rates"][key].get("tt_buy")
                actual_date = res.get("actual_date") or date_str
                if isinstance(tt_buy, (int, float)) and tt_buy > 0:
                    self.add_rate(currency, actual_date, float(tt_buy), source="officialforexrates.com")
                    self.save_cache()
                    return actual_date, _normalize_rate_unit(currency, float(tt_buy))
        except Exception:
            return None
        return None

    def _lookup_cached_with_fallback(
        self, currency: str, target_date: str, max_fallback_days: int = 15
    ) -> Optional[Tuple[str, float, str]]:
        curr_map = self.rates.get(currency.upper(), {})
        if not curr_map:
            return None
        d = datetime.date.fromisoformat(target_date)
        for offset in range(max_fallback_days + 1):
            probe = (d - datetime.timedelta(days=offset)).isoformat()
            entry = curr_map.get(probe)
            if entry and isinstance(entry.get("rate"), (int, float)) and entry["rate"] > 0:
                return probe, float(entry["rate"]), str(entry.get("source", "cache"))
        return None

    def get_ttbr(
        self,
        currency: str,
        event_date: str,
        mode: str = "rule115_prev_month_end",
        max_fallback_days: int = 15,
    ) -> TTBRResult:
        """Resolve SBI TTBR for a currency and event date.

        mode:
          - "rule115_prev_month_end": Last day of preceding month (for dividends, FTC, capital gains).
          - "exact_date": Exact date (for Schedule FA initial, peak, and Dec 31 closing valuations).
        """
        curr = (currency or "USD").strip().upper()
        ev_norm = normalize_date(event_date)
        if curr == "INR":
            return TTBRResult(
                currency="INR",
                event_date=ev_norm,
                specified_date=ev_norm,
                actual_date=ev_norm,
                rate=1.0,
                fallback_used=False,
                source="identity",
            )

        spec_date = last_day_of_prev_month(ev_norm) if mode == "rule115_prev_month_end" else ev_norm

        # 1. Check local cache first
        hit = self._lookup_cached_with_fallback(curr, spec_date, max_fallback_days=max_fallback_days)
        if hit:
            actual_d, rate_val, src = hit
            # If spec_date is newer than our newest cached date and we are online, try live fetch first
            if not self.offline and actual_d != spec_date:
                # Check if spec_date is near/after latest cached entry (e.g. recent month)
                latest_cached = max(self.rates.get(curr, {}).keys())
                if spec_date > latest_cached:
                    live = self._fetch_from_officialforexrates(curr, spec_date)
                    if live:
                        return TTBRResult(
                            currency=curr,
                            event_date=ev_norm,
                            specified_date=spec_date,
                            actual_date=live[0],
                            rate=live[1],
                            fallback_used=live[0] != spec_date,
                            source="officialforexrates.com",
                        )
            return TTBRResult(
                currency=curr,
                event_date=ev_norm,
                specified_date=spec_date,
                actual_date=actual_d,
                rate=rate_val,
                fallback_used=actual_d != spec_date,
                source=src,
            )

        # 2. If online and not yet synced from GitHub ratekeeper this session, sync now
        if not self.offline and curr not in self._github_attempted and curr in SAHILGUPTA_SUPPORTED:
            self.sync_github_rates([curr])
            hit = self._lookup_cached_with_fallback(curr, spec_date, max_fallback_days=max_fallback_days)
            if hit:
                actual_d, rate_val, src = hit
                return TTBRResult(
                    currency=curr,
                    event_date=ev_norm,
                    specified_date=spec_date,
                    actual_date=actual_d,
                    rate=rate_val,
                    fallback_used=actual_d != spec_date,
                    source=src,
                )

        # 3. Try live officialforexrates.com via SBIForexScraper
        if not self.offline:
            live = self._fetch_from_officialforexrates(curr, spec_date)
            if live:
                return TTBRResult(
                    currency=curr,
                    event_date=ev_norm,
                    specified_date=spec_date,
                    actual_date=live[0],
                    rate=live[1],
                    fallback_used=live[0] != spec_date,
                    source="officialforexrates.com",
                )

        # 4. Explicit fallback rate if user configured one
        if self.default_fallback_rate is not None and self.default_fallback_rate > 0:
            return TTBRResult(
                currency=curr,
                event_date=ev_norm,
                specified_date=spec_date,
                actual_date=spec_date,
                rate=float(self.default_fallback_rate),
                fallback_used=True,
                source="user_fallback_rate",
            )

        raise MissingTTBRRateError(
            f"No SBI TTBR found for {curr} on {spec_date} (event date {ev_norm}). "
            f"Run online without --offline, pass --rates-file, or pass --fallback-rate."
        )


class HistoricalPriceResolver:
    """Resolves daily closing/high prices for foreign tickers (Yahoo Finance + local cache/CSV override)."""

    YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?period1={p1}&period2={p2}&interval=1d"

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        offline: bool = False,
        prices_file: Optional[str] = None,
    ):
        self.cache_dir = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
        self.cache_path = self.cache_dir / "price_cache.json"
        self.offline = offline
        # { "AAPL": { "2025-12-31": {"close": 250.0, "high": 252.0} } }
        self.prices: Dict[str, Dict[str, Dict[str, float]]] = {}
        self._load_cache()
        if prices_file:
            self.load_prices_file(prices_file)

    def _load_cache(self) -> None:
        if self.cache_path.exists():
            try:
                data = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.prices = data
            except Exception:
                pass

    def save_cache(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.prices, indent=2, sort_keys=True), encoding="utf-8")

    def load_prices_file(self, path_str: str) -> int:
        path = Path(path_str)
        if not path.exists():
            raise FileNotFoundError(f"Prices file not found: {path}")
        count = 0
        if path.suffix.lower() == ".json":
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for ticker, date_map in raw.items():
                    if isinstance(date_map, dict):
                        t_u = ticker.upper()
                        for d_str, p_val in date_map.items():
                            d_norm = normalize_date(d_str)
                            if isinstance(p_val, dict):
                                close_p = float(p_val.get("close", p_val.get("price", 0)))
                                high_p = float(p_val.get("high", close_p))
                            else:
                                close_p = float(p_val)
                                high_p = close_p
                            if close_p > 0:
                                self.prices.setdefault(t_u, {})[d_norm] = {"close": close_p, "high": high_p}
                                count += 1
        else:
            text = path.read_text(encoding="utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            headers = {h.strip().lower(): h for h in (reader.fieldnames or []) if h}
            for row in reader:
                t_val = (row.get(headers.get("ticker", "")) or row.get(headers.get("symbol", "")) or "").strip().upper()
                d_val = (row.get(headers.get("date", "")) or "").strip()
                c_val = row.get(headers.get("close", "")) or row.get(headers.get("price", "")) or ""
                h_val = row.get(headers.get("high", "")) or c_val
                if not (t_val and d_val and c_val):
                    continue
                try:
                    d_norm = normalize_date(d_val)
                    close_p = float(str(c_val).replace(",", ""))
                    high_p = float(str(h_val).replace(",", ""))
                except ValueError:
                    continue
                if close_p > 0:
                    self.prices.setdefault(t_val, {})[d_norm] = {"close": close_p, "high": high_p}
                    count += 1
        self.save_cache()
        return count

    def ensure_range(self, ticker: str, start_date: str, end_date: str) -> bool:
        """Fetch daily bars from Yahoo Finance if online and not already cached for the period."""
        t_u = ticker.strip().upper()
        if not t_u or self.offline:
            return bool(self.prices.get(t_u))

        existing = self.prices.get(t_u, {})
        if existing:
            min_d = min(existing.keys())
            max_d = max(existing.keys())
            # Allow a few days margin for weekends/holidays at boundaries
            s_plus = (datetime.date.fromisoformat(start_date) + datetime.timedelta(days=5)).isoformat()
            e_minus = (datetime.date.fromisoformat(end_date) - datetime.timedelta(days=5)).isoformat()
            if min_d <= s_plus and max_d >= e_minus:
                return True

        p1_dt = datetime.datetime.strptime(start_date, "%Y-%m-%d") - datetime.timedelta(days=7)
        p2_dt = datetime.datetime.strptime(end_date, "%Y-%m-%d") + datetime.timedelta(days=2)
        p1 = int(p1_dt.replace(tzinfo=datetime.timezone.utc).timestamp())
        p2 = int(p2_dt.replace(tzinfo=datetime.timezone.utc).timestamp())

        url = self.YAHOO_URL.format(symbol=urllib.parse.quote(t_u), p1=p1, p2=p2)
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            res_list = payload.get("chart", {}).get("result") or []
            if not res_list:
                return False
            res = res_list[0]
            timestamps = res.get("timestamp") or []
            quote = (res.get("indicators", {}).get("quote") or [{}])[0]
            closes = quote.get("close") or []
            highs = quote.get("high") or []
            t_map = self.prices.setdefault(t_u, {})
            for idx, ts in enumerate(timestamps):
                c_val = closes[idx] if idx < len(closes) else None
                h_val = highs[idx] if idx < len(highs) else c_val
                if c_val is None:
                    continue
                d_str = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
                t_map[d_str] = {
                    "close": float(c_val),
                    "high": float(h_val) if h_val is not None else float(c_val),
                }
            self.save_cache()
            return bool(t_map)
        except Exception:
            return bool(existing)

    def get_series(self, ticker: str, start_date: str, end_date: str) -> Dict[str, Dict[str, float]]:
        t_u = ticker.strip().upper()
        self.ensure_range(t_u, start_date, end_date)
        t_map = self.prices.get(t_u, {})
        return {d: v for d, v in sorted(t_map.items()) if start_date <= d <= end_date}

    def get_price_on_or_before(self, ticker: str, target_date: str, max_days: int = 10) -> Optional[Tuple[str, float]]:
        t_u = ticker.strip().upper()
        t_map = self.prices.get(t_u, {})
        if not t_map:
            return None
        d = datetime.date.fromisoformat(target_date)
        for offset in range(max_days + 1):
            probe = (d - datetime.timedelta(days=offset)).isoformat()
            if probe in t_map:
                return probe, float(t_map[probe]["close"])
        return None
