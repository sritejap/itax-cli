"""End-to-end tests for Rule 115 dividends, FIFO capital gains, Sec 234C advance tax, Schedule FA CSVs, and ITR-2 JSON patching."""

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from foreign_tax.parsers import detect_and_parse, merge_bundles
from foreign_tax.schedule_fa import (
    FORM_67_CSV_HEADERS,
    SCHEDULE_FSI_CSV_HEADERS,
    SCHEDULE_TR_CSV_HEADERS,
    TABLE_A2_CSV_HEADERS,
    TABLE_A3_CSV_HEADERS,
    build_schedule_fa_json_payload,
    compute_fsi_tr_form67,
    compute_schedule_fa,
    patch_itr_json,
    validate_itr_bundle,
    write_schedule_fa_a2_csv,
    write_schedule_fa_a3_csv,
)
from foreign_tax.tax_engine import (
    apply_exclude_sell_to_cover,
    compute_advance_tax,
    compute_fifo_capital_gains,
    convert_dividends_to_inr,
)
from foreign_tax.ttbr import HistoricalPriceResolver, TTBRResolver


class TestTaxAndScheduleFA(unittest.TestCase):
    def _build_rates_and_prices(self, tmp_path: Path):
        rates_csv = tmp_path / "rates.csv"
        rates_csv.write_text(
            "DATE,TT BUY\n"
            "2023-04-28,81.80\n"
            "2023-05-10,82.00\n"
            "2024-03-28,83.40\n"
            "2024-04-25,83.50\n"
            "2025-12-31,84.90\n"
            "2026-01-30,85.00\n"
            "2026-02-10,85.10\n"
            "2026-04-30,85.40\n"
            "2026-05-15,85.50\n"
            "2026-05-29,85.60\n"
            "2026-06-15,85.70\n"
            "2026-07-31,86.00\n"
            "2026-08-12,86.10\n"
            "2026-09-30,86.30\n"
            "2026-10-10,86.40\n"
            "2026-10-30,86.50\n"
            "2026-11-05,86.60\n"
            "2026-11-30,86.75\n"
            "2026-12-11,86.90\n"
            "2026-12-24,86.95\n"
            "2026-12-31,87.00\n",
            encoding="utf-8",
        )
        prices_csv = tmp_path / "prices.csv"
        prices_csv.write_text(
            "ticker,date,close,high\n"
            "AAPL,2026-05-15,220.0,222.0\n"
            "AAPL,2026-08-12,230.0,235.0\n"
            "AAPL,2026-11-15,245.0,250.0\n"
            "AAPL,2026-12-31,240.0,242.0\n"
            "GOOGL,2026-06-15,175.0,178.0\n"
            "GOOGL,2026-10-10,180.0,182.0\n"
            "GOOGL,2026-12-31,190.0,192.0\n",
            encoding="utf-8",
        )
        return rates_csv, prices_csv

    def test_end_to_end_tax_fa_and_itr_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rates_csv, prices_csv = self._build_rates_and_prices(tmp_path)

            ibkr_csv = tmp_path / "ibkr.csv"
            ibkr_csv.write_text(
                "Account Information,Header,Field Name,Field Value\n"
                "Account Information,Data,Account,U111222\n"
                "Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee\n"
                "Trades,Data,Order,Stocks,USD,AAPL,2023-05-10,10,170,-1700,-1\n"
                "Trades,Data,Order,Stocks,USD,AAPL,2026-08-12,-4,230,920,-1\n"
                "Dividends,Header,Currency,Date,Description,Amount\n"
                "Dividends,Data,USD,2026-05-15,AAPL(US0378331005) Cash Dividend,100.00\n"
                "Dividends,Data,USD,2026-10-15,AAPL(US0378331005) Cash Dividend,100.00\n"
                "Withholding Tax,Header,Currency,Date,Description,Amount\n"
                "Withholding Tax,Data,USD,2026-05-15,AAPL(US0378331005) Cash Dividend - US Tax,-25.00\n"
                "Withholding Tax,Data,USD,2026-10-15,AAPL(US0378331005) Cash Dividend - US Tax,-25.00\n",
                encoding="utf-8",
            )

            ms_csv = tmp_path / "ms.csv"
            ms_csv.write_text(
                "Account Number: MS-777\n"
                "Activity Date,Activity Type,Symbol,Number of Shares,Execution Price,Gross Amount,Withholding Tax,Net Amount\n"
                "2024-04-25,Vest,GOOGL,10,160,1600,0,1600\n"
                "2026-06-15,Cash Dividend,GOOGL,0,0,50,12.50,37.50\n"
                "2026-10-10,Sale,GOOGL,4,180,720,0,720\n",
                encoding="utf-8",
            )

            b1 = detect_and_parse(str(ibkr_csv))
            b2 = detect_and_parse(str(ms_csv))
            bundle = merge_bundles([b1, b2])

            ttbr = TTBRResolver(cache_dir=tmp_path / "cache", offline=True, rates_file=str(rates_csv))
            prices = HistoricalPriceResolver(cache_dir=tmp_path / "cache", offline=True, prices_file=str(prices_csv))

            divs = convert_dividends_to_inr(bundle.dividends, ttbr, fy="2026-27")
            self.assertEqual(len(divs), 3)
            # May 15 div -> Rule 115 date 2026-04-30 -> 85.40 -> 8540 INR
            self.assertAlmostEqual(divs[0].gross_inr, 8540.0)
            self.assertEqual(divs[0].quarter_bucket, "Upto15Jun")
            # Oct 15 div -> Rule 115 date 2026-09-30 -> 86.30 -> 8630 INR
            self.assertEqual(divs[2].quarter_bucket, "16SepTo15Dec")

            gains, cg_warn = compute_fifo_capital_gains(bundle, ttbr, fy="2026-27")
            self.assertEqual(cg_warn, [])
            self.assertEqual(len(gains), 2)
            # Both AAPL (May 2023 -> Aug 2026) and GOOGL (Apr 2024 -> Oct 2026) held > 24 months -> LTCG
            self.assertTrue(all(g.gain_type == "LTCG" for g in gains))

            tax = compute_advance_tax(
                divs,
                gains,
                fy="2026-27",
                regime="new",
                base_other_income_inr=3_000_000,  # 30% bracket
                tds_already_deducted_inr=450_000,
                advance_tax_paid_inr=0,
            )
            # Sec 234C check: Q1 required cumulative tax < Q3 required cumulative tax because Oct 10 LTCG & Oct 15 div occur in Q3
            self.assertLess(tax.installments[0].required_cumulative_tax, tax.installments[2].required_cumulative_tax)
            self.assertGreater(tax.ftc_allowed_inr, 0)

            rows_a2, rows_a3, fa_warn = compute_schedule_fa(
                bundle,
                cy_year=2026,
                ttbr_resolver=ttbr,
                price_resolver=prices,
                granularity="lot",
            )
            self.assertEqual(fa_warn, [])
            self.assertGreaterEqual(len(rows_a2), 2)
            self.assertEqual(len(rows_a3), 2)

            # Verify AAPL lot: 10 acquired, 4 sold in Aug -> 6 closing @ 240 * 87 = 125280
            aapl_row = next(r for r in rows_a3 if r.ticker == "AAPL")
            self.assertAlmostEqual(aapl_row.closing_balance_inr, 6 * 240.0 * 87.0)
            self.assertAlmostEqual(aapl_row.gross_proceeds_inr, 4 * 230.0 * 86.10)

            # Export portal CSVs and validate formatting constraints (no embedded commas, exact headers)
            a2_csv = write_schedule_fa_a2_csv(rows_a2, str(tmp_path / "a2.csv"))
            a3_csv = write_schedule_fa_a3_csv(rows_a3, str(tmp_path / "a3.csv"))
            with a2_csv.open(encoding="utf-8") as f2:
                a2_rows = list(csv.reader(f2))
            with a3_csv.open(encoding="utf-8") as f3:
                a3_rows = list(csv.reader(f3))
            self.assertEqual(a2_rows[0], TABLE_A2_CSV_HEADERS)
            self.assertEqual(a3_rows[0], TABLE_A3_CSV_HEADERS)
            self.assertEqual(a3_rows[1][1], "2")  # US portal code
            self.assertRegex(a3_rows[1][6], r"^\d{4}-\d{2}-\d{2}$")

            # Patch official ITR-2 JSON
            base_itr = tmp_path / "base_itr2.json"
            base_itr.write_text(
                json.dumps({
                    "ITR": {
                        "ITR2": {
                            "PersonalInfo": {"AssesseeName": {"FirstName": "Test"}},
                            "ScheduleOS": {"IncOthThanOwnRaceHorse": {}},
                        }
                    }
                }),
                encoding="utf-8",
            )
            payload = build_schedule_fa_json_payload(rows_a2, rows_a3, tax_summary=tax)
            patched = patch_itr_json(str(base_itr), payload, str(tmp_path / "patched.json"), include_os_dividends=True)
            patched_obj = json.loads(patched.read_text(encoding="utf-8"))
            self.assertEqual(patched_obj["ITR"]["ITR2"]["PersonalInfo"]["AssesseeName"]["FirstName"], "Test")
            self.assertEqual(len(patched_obj["ITR"]["ITR2"]["ScheduleFA"]["DtlsForeignEquityDebtInterest"]), 2)
            self.assertIn("DividendInc", patched_obj["ITR"]["ITR2"]["ScheduleOS"])
            self.assertIn("ScheduleTR", patched_obj["ITR"]["ITR2"])

            # Run actual ./itax CLI end-to-end: Mode 1 (advance-tax) + Mode 2 (itr)
            cli_bin = Path(__file__).resolve().parents[1] / "itax"

            adv_out = tmp_path / "adv_out"
            proc_adv = subprocess.run(
                [
                    str(cli_bin),
                    "advance-tax",
                    str(ibkr_csv),
                    str(ms_csv),
                    "--fy", "2026-27",
                    "--slab", "30",
                    "--surcharge", "15",
                    "--interest", "10000",
                    "--advance-paid", "5000",
                    "--offline",
                    "--rates-file", str(rates_csv),
                    "--cache-dir", str(tmp_path / "cli_cache"),
                    "--out-dir", str(adv_out),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_adv.returncode, 0, msg=proc_adv.stderr + proc_adv.stdout)
            self.assertTrue((adv_out / "dividends_ttbr.csv").exists())
            self.assertTrue((adv_out / "capital_gains.csv").exists())
            self.assertTrue((adv_out / "advance_tax_summary.json").exists())
            self.assertTrue((adv_out / "advance_tax_report.md").exists())
            self.assertFalse((adv_out / "schedule_fa_table_a2.csv").exists())
            adv_json = json.loads((adv_out / "advance_tax_summary.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(adv_json["domestic_interest_inr"], 10000.0)
            self.assertAlmostEqual(adv_json["domestic_interest_tax_inr"], 10000.0 * 0.30 * 1.15 * 1.04, places=2)

            itr_out = tmp_path / "itr_out"
            proc_itr = subprocess.run(
                [
                    str(cli_bin),
                    "itr",
                    str(ibkr_csv),
                    str(ms_csv),
                    "--fy", "2026-27",
                    "--cy", "2026",
                    "--slab", "30",
                    "--surcharge", "15",
                    "--tin", "ABCDE1234F",
                    "--offline",
                    "--rates-file", str(rates_csv),
                    "--prices-file", str(prices_csv),
                    "--cache-dir", str(tmp_path / "cli_cache"),
                    "--base-itr", str(base_itr),
                    "--patch-os",
                    "--out-dir", str(itr_out),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_itr.returncode, 0, msg=proc_itr.stderr + proc_itr.stdout)
            for fname in (
                "schedule_fa_table_a2.csv",
                "schedule_fa_table_a3.csv",
                "schedule_fsi.csv",
                "schedule_fsi.md",
                "schedule_tr.csv",
                "schedule_tr.md",
                "form_67_summary.csv",
                "form_67_summary.md",
                "dividends_ttbr.csv",
                "capital_gains.csv",
                "schedule_fa_payload.json",
                "base_itr2_patched.json",
                "itr_upload_checklist.md",
            ):
                self.assertTrue((itr_out / fname).exists(), f"Missing {fname}")

            with (itr_out / "schedule_fsi.csv").open(encoding="utf-8") as f:
                fsi_csv_rows = list(csv.reader(f))
            self.assertEqual(fsi_csv_rows[0], SCHEDULE_FSI_CSV_HEADERS)
            heads = {r[3] for r in fsi_csv_rows[1:]}
            self.assertEqual(heads, {"Capital Gains", "Other Sources"})

            with (itr_out / "schedule_tr.csv").open(encoding="utf-8") as f:
                tr_csv_rows = list(csv.reader(f))
            self.assertEqual(tr_csv_rows[0], SCHEDULE_TR_CSV_HEADERS)
            self.assertEqual(tr_csv_rows[1][5], "90")
            self.assertEqual(tr_csv_rows[1][8], "N")

            with (itr_out / "form_67_summary.csv").open(encoding="utf-8") as f:
                f67_csv_rows = list(csv.reader(f))
            self.assertEqual(f67_csv_rows[0], FORM_67_CSV_HEADERS)

            itr_payload = json.loads((itr_out / "schedule_fa_payload.json").read_text(encoding="utf-8"))
            self.assertIn("ScheduleCG_Summary", itr_payload)
            self.assertIn("Form67Summary", itr_payload)
            self.assertGreater(itr_payload["ScheduleFSI"]["ScheduleFSIDtls"][0]["IncFromCG"], 0)
            self.assertGreater(itr_payload["ScheduleFSI"]["ScheduleFSIDtls"][0]["IncFromOS"], 0)

            # Verify `process` subcommand is gone; tests already cover `advance-tax` and `itr` directly above.

            # Test standalone patch-itr and ttbr subcommands + marginal-slab mode
            tax_marginal = compute_advance_tax(
                divs,
                gains,
                fy="2026-27",
                marginal_slab_pct=30.0,
                surcharge_pct=15.0,
            )
            self.assertGreater(tax_marginal.surcharge_inr, 0)
            self.assertGreater(tax_marginal.incremental_foreign_tax_inr, 0)
            self.assertGreater(tax_marginal.ftc_allowed_inr, 0)
            # In foreign-only mode, OS dividend tax is attributed at marginal slab+surcharge+cess (not diluted by LTCG)
            expected_div_tax = round(tax_marginal.dividend_gross_inr * 0.30 * 1.15 * 1.04, 2)
            self.assertAlmostEqual(tax_marginal.indian_tax_on_dividends_inr, expected_div_tax, places=2)
            self.assertAlmostEqual(
                tax_marginal.indian_tax_on_dividends_inr + tax_marginal.indian_tax_on_cg_inr,
                tax_marginal.gross_total_tax_inr,
                places=2,
            )

            fsi_rows, tr_rows, f67_rows = compute_fsi_tr_form67(divs, gains, tax_marginal, tin_number="TESTTIN")
            self.assertEqual(len(fsi_rows), 2)
            self.assertEqual(len(tr_rows), 1)
            self.assertAlmostEqual(
                sum(r.tax_relief_available_inr for r in fsi_rows),
                sum(r.tax_relief_available_inr for r in tr_rows),
                places=2,
            )
            self.assertEqual(sum(r.tax_paid_outside_india_inr for r in fsi_rows if r.head_code == "CG"), 0.0)
            val_issues = validate_itr_bundle(rows_a2, rows_a3, fsi_rows, tr_rows, tin_number="", cy=2026, as_of_date="2026-12-27")
            self.assertFalse(any(lvl == "ERROR" for lvl, _ in val_issues))
            self.assertTrue(any("--tin" in msg for lvl, msg in val_issues if lvl == "WARNING"))
            self.assertTrue(any("Dec 31" in msg for lvl, msg in val_issues if lvl == "WARNING"))

            # Verify Up16Of6To15Of9 schema key preservation when patching existing base ITR JSON
            base_itr_alt = tmp_path / "base_itr2_alt.json"
            base_itr_alt.write_text(
                json.dumps({
                    "ITR": {
                        "ITR2": {
                            "ScheduleOS": {
                                "DividendInc": {
                                    "DateRange": {
                                        "Upto15Of6": 0,
                                        "Up16Of6To15Of9": 0,
                                        "Up16Of9To15Of12": 0,
                                        "Up16Of12To15Of3": 0,
                                        "Up16Of3To31Of3": 0,
                                    }
                                }
                            }
                        }
                    }
                }),
                encoding="utf-8",
            )
            patched_alt = patch_itr_json(
                str(base_itr_alt),
                itr_payload,
                str(tmp_path / "patched_alt.json"),
                include_os_dividends=True,
            )
            alt_dr = json.loads(patched_alt.read_text(encoding="utf-8"))["ITR"]["ITR2"]["ScheduleOS"]["DividendInc"]["DateRange"]
            self.assertIn("Up16Of6To15Of9", alt_dr)
            self.assertNotIn("Upto15Of9", alt_dr)

            standalone_patched = tmp_path / "standalone_patched.json"
            proc_patch = subprocess.run(
                [
                    str(cli_bin),
                    "patch-itr",
                    str(base_itr),
                    "--payload", str(itr_out / "schedule_fa_payload.json"),
                    "--out", str(standalone_patched),
                    "--patch-os",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_patch.returncode, 0, msg=proc_patch.stderr + proc_patch.stdout)
            self.assertTrue(standalone_patched.exists())

            proc_ttbr = subprocess.run(
                [
                    str(cli_bin),
                    "ttbr",
                    "2026-07-15",
                    "--rule115",
                    "--offline",
                    "--rates-file", str(rates_csv),
                    "--cache-dir", str(tmp_path / "cli_cache"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_ttbr.returncode, 0, msg=proc_ttbr.stderr + proc_ttbr.stdout)
            self.assertIn("2026-06-30", proc_ttbr.stdout)

    def test_exclude_sell_to_cover(self):
        from foreign_tax.models import StatementBundle, TradeEvent
        b = StatementBundle(
            trades=[
                TradeEvent(
                    date="2026-05-13",
                    trade_type="VEST",
                    ticker="TEAM",
                    company_name="Atlassian",
                    quantity=10.0,
                    price_per_unit=80.0,
                    gross_amount=800.0,
                    stc_hint=4.0,
                ),
                TradeEvent(
                    date="2026-05-14",
                    trade_type="SELL_TO_COVER",
                    ticker="TEAM",
                    company_name="Atlassian",
                    quantity=4.0,
                    price_per_unit=82.0,
                    gross_amount=328.0,
                    preferred_acq_date="2026-05-13",
                ),
            ]
        )
        apply_exclude_sell_to_cover(b)
        self.assertEqual(len(b.trades), 1)
        self.assertEqual(b.trades[0].trade_type, "VEST")
        self.assertAlmostEqual(b.trades[0].quantity, 6.0)
        self.assertAlmostEqual(b.trades[0].gross_amount, 480.0)

    def test_exclude_unvested_holding(self):
        from foreign_tax.models import BrokerAccount, HoldingSnapshot, StatementBundle
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rates_csv, prices_csv = self._build_rates_and_prices(tmp_path)
            b = StatementBundle(
                accounts=[
                    BrokerAccount(
                        broker="IBKR",
                        account_id="U1",
                        institution_name="Interactive Brokers LLC",
                        institution_address="One Pickwick Plaza",
                        institution_zip="06830",
                    )
                ],
                holdings=[
                    HoldingSnapshot(
                        ticker="IBKR",
                        company_name="Interactive Brokers Group Inc (Vesting: 2027-09-29)",
                        quantity=5.0,
                        cost_price=50.0,
                        close_price=60.0,
                        broker="IBKR",
                        account_id="U1",
                        is_end_snapshot=True,
                    )
                ],
            )
            ttbr = TTBRResolver(cache_dir=tmp_path / "cache", offline=True, rates_file=str(rates_csv))
            prices = HistoricalPriceResolver(cache_dir=tmp_path / "cache", offline=True, prices_file=str(prices_csv))
            _, a3_incl, w_incl = compute_schedule_fa(b, 2026, ttbr, prices, as_of_date="2026-12-27", exclude_unvested=False)
            self.assertEqual(len(a3_incl), 1)
            self.assertTrue(any("--exclude-unvested" in w for w in w_incl))
            _, a3_excl, _ = compute_schedule_fa(b, 2026, ttbr, prices, as_of_date="2026-12-27", exclude_unvested=True)
            self.assertEqual(len(a3_excl), 0)

    def test_init_config_and_short_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rates_csv, _ = self._build_rates_and_prices(tmp_path)
            ibkr_csv = tmp_path / "ibkr.csv"
            ibkr_csv.write_text(
                "Account Information,Header,Field Name,Field Value\n"
                "Account Information,Data,Account,U111222\n"
                "Dividends,Header,Currency,Date,Description,Amount\n"
                "Dividends,Data,USD,2026-05-15,AAPL(US0378331005) Cash Dividend,100.00\n",
                encoding="utf-8",
            )
            cli_bin = Path(__file__).resolve().parents[1] / "itax"
            cfg_path = tmp_path / "itax.json"

            p_init = subprocess.run(
                [str(cli_bin), "init", str(ibkr_csv), "--path", str(cfg_path), "--fy", "2026-27", "--slab", "30", "--surcharge", "15", "--advance-paid", "1234"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_init.returncode, 0, msg=p_init.stderr + p_init.stdout)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg["advance_paid"], 1234.0)

            out_dir = tmp_path / "tax_out"
            # Run `advance-tax` using config + CLI override for --advance-paid
            p_tax = subprocess.run(
                [
                    str(cli_bin),
                    "advance-tax",
                    "--config", str(cfg_path),
                    "--advance-paid", "2000",
                    "--offline",
                    "--rates-file", str(rates_csv),
                    "--cache-dir", str(tmp_path / "cache"),
                    "--out-dir", str(out_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_tax.returncode, 0, msg=p_tax.stderr + p_tax.stdout)
            summary = json.loads((out_dir / "advance_tax_summary.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(summary["advance_tax_already_paid_inr"], 2000.0)
            self.assertAlmostEqual(summary["surcharge_pct"], 15.0)

    def test_tax_rules_json_loading_and_override(self):
        from foreign_tax.tax_engine import load_tax_rules, _compute_tax_components
        r24 = load_tax_rules("2024-25")
        r26 = load_tax_rules("2026-27")
        self.assertEqual(r24["regimes"]["new"]["rebate_87a_limit"], 700000)
        self.assertEqual(r26["regimes"]["new"]["rebate_87a_limit"], 1200000)
        # 12L normal income -> 0 tax under FY 2026-27 new regime rebate
        _, _, _, _, t_new = _compute_tax_components(1_200_000, 0.0, "2026-27", "new")
        self.assertEqual(t_new, 0.0)
        # 1.2Cr normal + 10L LTCG under new regime -> LTCG surcharge capped at 15%
        slab_t, ltcg_t, sur_t, _, _ = _compute_tax_components(12_000_000, 1_000_000, "2026-27", "new")
        self.assertAlmostEqual(ltcg_t, 125_000.0)
        self.assertAlmostEqual(sur_t, round(slab_t * 0.15 + ltcg_t * 0.15, 2))
        # Custom rules_path override
        with tempfile.TemporaryDirectory() as tmp:
            custom_rules = Path(tmp) / "rules.json"
            custom = json.loads((Path(__file__).resolve().parents[1] / "foreign_tax" / "tax_rules.json").read_text(encoding="utf-8"))
            custom["years"]["2026-27"]["cess_rate"] = 0.05
            custom_rules.write_text(json.dumps(custom), encoding="utf-8")
            t_custom = compute_advance_tax([], [], fy="2026-27", marginal_slab_pct=30.0, rules_path=str(custom_rules))
            self.assertTrue(any("5% cess" in n for n in t_custom.notes))


if __name__ == "__main__":
    unittest.main()
