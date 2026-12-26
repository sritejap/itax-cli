"""Tests for Rule 115 TTBR resolution, weekend fallback, and ratekeeper CSV ingestion."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from foreign_tax.ttbr import TTBRResolver, last_day_of_prev_month, normalize_date


class TestTTBR(unittest.TestCase):
    def test_normalize_date_formats(self):
        self.assertEqual(normalize_date("2026-07-15"), "2026-07-15")
        self.assertEqual(normalize_date("2026-07-15, 10:22:01"), "2026-07-15")
        self.assertEqual(normalize_date("15/07/2026"), "2026-07-15")
        self.assertEqual(normalize_date("15-Jul-2026"), "2026-07-15")

    def test_rule115_prev_month_end(self):
        self.assertEqual(last_day_of_prev_month("2026-07-15"), "2026-06-30")
        self.assertEqual(last_day_of_prev_month("2026-01-10"), "2025-12-31")
        self.assertEqual(last_day_of_prev_month("2024-03-05"), "2024-02-29")  # leap year

    def test_ratekeeper_csv_and_weekend_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_file = tmp_path / "rates.csv"
            csv_file.write_text(
                "DATE,PDF FILE,TT BUY,TT SELL\n"
                "2026-05-29 10:00,https://example/1.pdf,85.20,86.10\n"
                "2026-06-30 10:00,https://example/2.pdf,85.65,86.55\n"
                "2026-10-30 10:00,https://example/3.pdf,86.40,87.30\n",
                encoding="utf-8",
            )
            resolver = TTBRResolver(cache_dir=tmp_path / "cache", offline=True, rates_file=str(csv_file))

            # June 12 dividend -> Rule 115 date 2026-05-31 (Sunday) -> falls back to 2026-05-29
            res = resolver.get_ttbr("USD", "2026-06-12", mode="rule115_prev_month_end")
            self.assertEqual(res.specified_date, "2026-05-31")
            self.assertEqual(res.actual_date, "2026-05-29")
            self.assertTrue(res.fallback_used)
            self.assertAlmostEqual(res.rate, 85.20)

            # July 15 dividend -> Rule 115 date 2026-06-30 (exact match)
            res2 = resolver.get_ttbr("USD", "2026-07-15", mode="rule115_prev_month_end")
            self.assertEqual(res2.actual_date, "2026-06-30")
            self.assertFalse(res2.fallback_used)
            self.assertAlmostEqual(res2.rate, 85.65)

            # JPY per-100 normalization check
            resolver.add_rate("JPY", "2026-06-30", 56.40, source="test")
            jpy_res = resolver.get_ttbr("JPY", "2026-07-05", mode="rule115_prev_month_end")
            self.assertAlmostEqual(jpy_res.rate, 0.5640)


if __name__ == "__main__":
    unittest.main()
