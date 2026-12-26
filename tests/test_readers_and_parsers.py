"""Tests for XLSX/PDF readers and IBKR, Morgan Stanley, INDmoney statement parsers."""

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from foreign_tax.parsers import detect_and_parse
from foreign_tax.readers import extract_pdf_text, read_xlsx_sheets


def build_minimal_xlsx(path: Path, sheets: dict) -> None:
    """Create a valid .xlsx workbook using only stdlib zipfile so tests don't depend on openpyxl."""
    sheet_names = list(sheets.keys())
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        ct_overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i+1}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(len(sheet_names))
        )
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            f"{ct_overrides}</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>',
        )
        wb_sheets = "".join(
            f'<sheet name="{escape(name)}" sheetId="{i+1}" r:id="rId{i+1}"/>'
            for i, name in enumerate(sheet_names)
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{wb_sheets}</sheets></workbook>",
        )
        rels_items = "".join(
            f'<Relationship Id="rId{i+1}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i+1}.xml"/>'
            for i in range(len(sheet_names))
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{rels_items}</Relationships>",
        )
        for i, name in enumerate(sheet_names):
            rows_xml = []
            for r_idx, row in enumerate(sheets[name], start=1):
                cells = []
                for c_idx, val in enumerate(row):
                    col_letter = chr(ord("A") + c_idx)
                    ref = f"{col_letter}{r_idx}"
                    if isinstance(val, (int, float)):
                        cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                    else:
                        cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>')
                rows_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
            zf.writestr(
                f"xl/worksheets/sheet{i+1}.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<sheetData>{''.join(rows_xml)}</sheetData></worksheet>",
            )


def build_minimal_pdf(path: Path, lines: list) -> None:
    """Create a tiny valid 1-page PDF with text lines."""
    content_ops = ["BT", "/F1 12 Tf", "50 750 Td", "16 TL"]
    for i, ln in enumerate(lines):
        safe = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if i == 0:
            content_ops.append(f"({safe}) Tj")
        else:
            content_ops.append(f"T* ({safe}) Tj")
    content_ops.append("ET")
    stream = "\n".join(content_ops).encode("latin1")

    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("latin1") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs)+1}\n0000000000 65535 f \n".encode("latin1"))
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("latin1"))
    out.extend(f"trailer << /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin1"))
    path.write_bytes(bytes(out))


class TestParsersAndReaders(unittest.TestCase):
    def test_ibkr_activity_csv(self):
        sample = (
            "Statement,Header,Field Name,Field Value\n"
            'Statement,Data,Period,"January 1, 2026 - December 10, 2026"\n'
            "Account Information,Header,Field Name,Field Value\n"
            "Account Information,Data,Account,U1234567\n"
            "Account Information,Data,Base Currency,USD\n"
            "Financial Instrument Information,Header,Asset Category,Symbol,Description,Security ID\n"
            "Financial Instrument Information,Data,Stocks,AAPL,APPLE INC,US0378331005\n"
            "Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Code\n"
            'Trades,Data,Order,Stocks,USD,AAPL,"2023-05-10, 10:00:00",10,170.00,-1700.00,-1.00,O\n'
            'Trades,Data,SubTotal,Stocks,USD,AAPL,,10,,,,\n'
            'Trades,Data,Order,Stocks,USD,AAPL,"2026-08-12, 11:00:00",-4,230.00,920.00,-1.00,C\n'
            "Dividends,Header,Currency,Date,Description,Amount\n"
            "Dividends,Data,USD,2026-05-15,AAPL(US0378331005) Cash Dividend USD 0.25 per Share,25.00\n"
            "Dividends,Data,Total,,,25.00\n"
            "Withholding Tax,Header,Currency,Date,Description,Amount\n"
            "Withholding Tax,Data,USD,2026-05-15,AAPL(US0378331005) Cash Dividend USD 0.25 per Share - US Tax,-6.25\n"
            "Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Cost Price,Cost Basis,Close Price,Value\n"
            "Open Positions,Data,Summary,Stocks,USD,AAPL,6,170.10,1020.60,240.00,1440.00\n"
            "Cash Report,Header,Currency Summary,Currency,Total\n"
            "Cash Report,Data,Ending Cash,USD,1500.00\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ibkr_2026.csv"
            p.write_text(sample, encoding="utf-8")
            b = detect_and_parse(str(p))
            self.assertEqual(b.accounts[0].broker, "IBKR")
            self.assertEqual(b.accounts[0].account_id, "U1234567")
            self.assertEqual(len(b.dividends), 1)
            self.assertAlmostEqual(b.dividends[0].gross_amount, 25.0)
            self.assertAlmostEqual(b.dividends[0].withholding_tax, 6.25)
            self.assertAlmostEqual(b.dividends[0].net_amount, 18.75)
            self.assertEqual(len(b.trades), 2)
            self.assertEqual(b.trades[0].trade_type, "BUY")
            self.assertEqual(b.trades[1].trade_type, "SELL")
            self.assertEqual(len(b.holdings), 1)
            self.assertEqual(len(b.cash_points), 1)

    def test_ibkr_flex_xml(self):
        xml_data = """<?xml version="1.0" encoding="UTF-8"?>
        <FlexQueryResponse queryName="Tax" type="AF">
          <FlexStatements count="1">
            <FlexStatement accountId="U999888" fromDate="20260101" toDate="20261210">
              <AccountInformation accountId="U999888" currency="USD" dateOpened="20220315"/>
              <CashTransactions>
                <CashTransaction type="Dividends" settleDate="2026-09-10" currency="USD" symbol="MSFT" isin="US5949181045" amount="40.00" description="MSFT Cash Dividend"/>
                <CashTransaction type="Withholding Tax" settleDate="2026-09-10" currency="USD" symbol="MSFT" isin="US5949181045" amount="-10.00" description="MSFT US Tax"/>
              </CashTransactions>
              <Trades>
                <Trade assetCategory="STK" symbol="MSFT" tradeDate="2025-01-15" quantity="5" tradePrice="410" proceeds="-2050" ibCommission="-1" currency="USD" isin="US5949181045"/>
              </Trades>
              <EquitySummaryInBase>
                <EquitySummaryByReportDateInBase reportDate="2026-09-10" cash="500" total="2750"/>
              </EquitySummaryInBase>
            </FlexStatement>
          </FlexStatements>
        </FlexQueryResponse>"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "flex.xml"
            p.write_text(xml_data, encoding="utf-8")
            b = detect_and_parse(str(p))
            self.assertEqual(b.accounts[0].account_id, "U999888")
            self.assertEqual(b.accounts[0].opening_date, "2022-03-15")
            self.assertEqual(len(b.dividends), 1)
            self.assertAlmostEqual(b.dividends[0].withholding_tax, 10.0)
            self.assertEqual(len(b.trades), 1)
            self.assertEqual(len(b.cash_points), 1)

    def test_morgan_stanley_stockplan_csv(self):
        csv_data = (
            "Account Number: MS-987654\n"
            "Company: GOOGL\n"
            "Activity Date,Activity Type,Symbol,Number of Shares,Execution Price,Gross Amount,Withholding Tax,Net Amount,Description\n"
            "2024-04-25,Vest / Release,GOOGL,20,160.00,3200.00,0,3200.00,RSU Vest Release\n"
            "2026-06-15,Cash Dividend,GOOGL,0,0,16.00,4.00,12.00,Quarterly Dividend\n"
            "2026-10-10,Sale,GOOGL,5,180.00,900.00,0,895.00,RSU Sale\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "MorganStanley_Activity.csv"
            p.write_text(csv_data, encoding="utf-8")
            b = detect_and_parse(str(p))
            self.assertEqual(b.accounts[0].broker, "MORGAN_STANLEY")
            self.assertEqual(b.accounts[0].account_id, "MS-987654")
            self.assertEqual(len(b.dividends), 1)
            self.assertAlmostEqual(b.dividends[0].gross_amount, 16.0)
            self.assertAlmostEqual(b.dividends[0].withholding_tax, 4.0)
            self.assertEqual(len(b.trades), 2)
            self.assertEqual(b.trades[0].trade_type, "VEST")
            self.assertEqual(b.trades[1].trade_type, "SELL")

    def test_indmoney_xlsx(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "INDmoney_US_Tax_Report.xlsx"
            build_minimal_xlsx(
                p,
                {
                    "Capital Gains": [
                        ["INDmoney US Stocks Tax Report - DriveWealth Account DW-554433"],
                        ["Stock Name", "Symbol", "Buy Date", "Quantity", "Buy Price (USD)", "Sell Date", "Sell Price (USD)", "Charges (USD)"],
                        ["NVIDIA Corporation", "NVDA", "2026-02-10", 10, 120.0, "2026-11-05", 145.0, 2.0],
                    ],
                    "Dividends": [
                        ["Payment Date", "Ticker", "Stock Name", "Gross Dividend (USD)", "Tax Withheld (USD)", "Net Dividend (USD)"],
                        ["2026-10-02", "NVDA", "NVIDIA Corporation", 8.0, 2.0, 6.0],
                    ],
                    "Holdings": [
                        ["Ticker", "Stock Name", "Quantity", "Average Buy Price (USD)", "Current Price (USD)", "Acquisition Date"],
                        ["AMZN", "Amazon.com Inc", 4, 180.0, 210.0, "2025-05-12"],
                    ],
                },
            )
            sheets = read_xlsx_sheets(str(p))
            self.assertIn("Capital Gains", sheets)
            b = detect_and_parse(str(p))
            self.assertEqual(b.accounts[0].broker, "INDMONEY")
            self.assertEqual(len(b.dividends), 1)
            self.assertAlmostEqual(b.dividends[0].gross_amount, 8.0)
            self.assertAlmostEqual(b.dividends[0].withholding_tax, 2.0)
            self.assertEqual(len(b.trades), 2)
            self.assertEqual(len(b.holdings), 1)

    def test_pdf_reader_with_swift_pdfkit(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ms_statement.pdf"
            build_minimal_pdf(
                p,
                [
                    "Morgan Stanley StockPlan Connect",
                    "Account Number: MS-112233",
                    "2026-09-15 Cash Dividend GOOGL $20.00",
                    "2026-09-15 Non-Resident Tax Withholding GOOGL -$5.00",
                ],
            )
            txt = extract_pdf_text(str(p))
            self.assertIn("Morgan Stanley StockPlan Connect", txt)
            b = detect_and_parse(str(p))
            self.assertEqual(len(b.dividends), 0)
            self.assertTrue(any("CSV_FORMAT.md" in w for w in b.warnings))

    def test_etrade_gain_loss_and_generic_csv(self):
        etrade_csv = (
            "Record Type,Symbol,Plan Type,Date Acquired,Date Sold,Quantity,Proceeds,Adjusted Cost Basis,Commission\n"
            "Sell,CRM,RSU,05/15/2023,08/20/2026,10,$2800.00,$2000.00,$5.00\n"
        )
        generic_csv = (
            "type,date,ticker,quantity,price,gross_amount,fees,withholding_tax,currency,account_id,broker\n"
            "DIVIDEND,2026-07-15,AAPL,0,0,40.00,0,10.00,USD,ACCT1,IBKR\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "etrade_gain_loss.csv"
            p1.write_text(etrade_csv, encoding="utf-8")
            b1 = detect_and_parse(str(p1))
            self.assertEqual(b1.accounts[0].broker, "MORGAN_STANLEY")
            self.assertEqual(len(b1.trades), 2)
            self.assertEqual(b1.trades[0].trade_type, "VEST")
            self.assertEqual(b1.trades[1].trade_type, "SELL")
            self.assertAlmostEqual(b1.trades[1].gross_amount, 2800.0)

            p2 = Path(tmp) / "custom_generic.csv"
            p2.write_text(generic_csv, encoding="utf-8")
            b2 = detect_and_parse(str(p2))
            self.assertEqual(len(b2.dividends), 1)
            self.assertAlmostEqual(b2.dividends[0].withholding_tax, 10.0)

    def test_shareworks_zip_and_directory_dedup_plus_indmoney_stacked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Build Shareworks zip + unzipped folder + duplicate PDF
            ms_dir = root / "Account Report - Demo"
            ms_dir.mkdir()
            (ms_dir / "Employee ID & Name.csv").write_text(
                "Employee ID & Name\nEmployee ID,Last Name,First Name\n999999,DOE,JANE\n",
                encoding="utf-8",
            )
            (ms_dir / "Quote History.csv").write_text(
                "Quote History\nFund,Quote Date,Price\nAtlassian Corporation - NASDAQ,11-Dec-2026,$122.23\n",
                encoding="utf-8",
            )
            (ms_dir / "RSU Releases.csv").write_text(
                "RSU Releases\n"
                "Period Start Date,Period End Date,Grant Date,Grant Number,Grant Type,Grant Name,Grant Reason,"
                "Release Date,Shares Vested,Shares Sold-To-Cover,Shares Held,Value,,Fair Market Value Per Share,,"
                "Sale Date (Sell-To-Cover only),Sale Price Per Share,,Sale Proceeds,,Sell-To-Cover Amount,,Release Reference Number\n"
                "01-Jan-2026,11-Dec-2026,15-Sep-2023,10001,Share Units (RSU),Grant,Ongoing,13-Nov-2026,11,5,6,$1649.89,USD,$149.99,USD,16-Nov-2026,$148.95,USD,$744.77,USD,$744.65,USD,REL1\n"
                "01-Jan-2026,11-Dec-2026,20-Sep-2024,10002,Share Units (RSU),Grant,Ongoing,13-Nov-2026,13,5,8,$1949.87,USD,$149.99,USD,16-Nov-2026,$148.95,USD,$744.77,USD,$744.65,USD,REL2\n",
                encoding="utf-8",
            )
            (ms_dir / "Sales - Sell-To-Cover from RSU Releases.csv").write_text(
                "Sales - Sell-To-Cover from RSU Releases\n"
                "Period Start Date,Period End Date,Sale Type,Sale Date,Acquisition Date,Cost Basis,,Cost Basis Per Share,,Shares Sold,Sale Proceeds,,Sale Price Per Share,,Brokerage Commission,,Supplemental Transaction Fee,,Payment Fee,\n"
                "01-Jan-2026,11-Dec-2026,Sell-To-Cover,16-Nov-2026,13-Nov-2026,$1499.90,USD,$149.99,USD,10,$1489.50,USD,$148.95,USD,$0.20,USD,$0.05,USD,$0.00,USD\n",
                encoding="utf-8",
            )
            (ms_dir / "Share Holdings.csv").write_text(
                "Share Holdings\n"
                "As Of Date,Source,Acquisition Date,Lot,Cost Basis,,Cost Basis Per Share,,Total Shares You Hold,Current Price Per Share,,Current Value,\n"
                "11-Dec-2026,Long Shares,18-Aug-2023,1,$5589.00,USD,$186.30,USD,30,$122.23,USD,$3666.90,USD\n"
                "11-Dec-2026,Long Shares,13-Nov-2026,1,$1649.89,USD,$149.99,USD,6,$122.23,USD,$733.38,USD\n",
                encoding="utf-8",
            )
            # Also create matching zip & pdf to confirm deduplication
            with zipfile.ZipFile(root / "Account Report - Demo.zip", "w") as zf:
                for p in ms_dir.glob("*.csv"):
                    zf.write(p, p.name)
            build_minimal_pdf(root / "Account Report - Demo.pdf", ["Account Report Demo"])

            # Stacked INDmoney workbook with Schedule FA sheet
            ind_xlsx = root / "tax_us-stocks_fy2026-27_demo.xlsx"
            build_minimal_xlsx(
                ind_xlsx,
                {
                    "US Stocks": [
                        ["Short-term (Categorised as Income from Capital Gains)"],
                        ["Name of Stock", "Sell date", "Purchase date", "Qty sold", "Per unit (in US$)", "", "Total (in US$)", "", "Expense (in US$)", ""],
                        ["", "", "", "", "Sell Value", "Purchase Value", "Sell Value", "Purchase Value", "On Sale of Shares", "On Purchase of Shares"],
                        ["THERMO FISHER SCIENTIFIC INC.", "2026-08-21", "2025-09-19", 0.5, 600, 500, 300, 250, 1, 1],
                        ["Dividend (Categorised as Income from Other Sources)"],
                        ["Name of the company", "Date Received", "Exchange Rates (SBI TT Buying Rates)", "Amount", "", "Tax deducted", "", "Broker Name"],
                        ["", "", "", "US$", "INR", "US$", "INR", ""],
                        ["MICROSOFT CORPORATION", "2026-09-10", 95.0, 2.0, 190.0, 0.5, 47.5, "Alpaca"],
                    ],
                    "Schedule FA": [
                        ["Report as on Date:", "31st December, 2026"],
                        ["A2. Details of Foreign Custodial Accounts"],
                        ["Country Name", "Country Code", "Name of financial institution", "Address of financial institution", "ZIP Code", "Account Number", "Status", "Account Opening date", "Peak Balance", "Closing Balance", "Gross", ""],
                        ["", "", "", "", "", "", "", "", "", "", "Nature of Amount", "Amount"],
                        ["United States of America", "002", "Alpaca Securities LLC", "San Mateo CA", "94401", "100000001", "Beneficial owner", "2022-12-31", 50000, 10000, "-", "-"],
                    ],
                },
            )

            # Also simulate an existing itax_output directory inside root (must be skipped!)
            prev_out = root / "itax_output"
            prev_out.mkdir()
            (prev_out / "advance_tax_summary.json").write_text("{}", encoding="utf-8")
            (prev_out / "dividends_ttbr.csv").write_text("Pay Date,Ticker\n2026-09-10,MSFT\n", encoding="utf-8")

            b = detect_and_parse(str(root))
            # Should NOT double-count Morgan Stanley from folder + zip + pdf
            ms_vests = [t for t in b.trades if t.broker == "MORGAN_STANLEY" and t.trade_type == "VEST"]
            self.assertEqual(len(ms_vests), 2)
            self.assertEqual(ms_vests[0].ticker, "TEAM")
            self.assertEqual(ms_vests[0].account_id, "MS_999999")
            # Only 2023 lot from Share Holdings (2026 lot deduplicated against RSU Releases)
            self.assertEqual(len([h for h in b.holdings if h.broker == "MORGAN_STANLEY"]), 1)
            # INDmoney Alpaca account_id propagated onto Dividend & Trades
            ind_divs = [d for d in b.dividends if d.broker == "INDMONEY"]
            self.assertEqual(len(ind_divs), 1)
            self.assertEqual(ind_divs[0].account_id, "100000001")

    def test_shareworks_pdf_long_shares_enrichment(self):
        from foreign_tax.parsers.morgan_stanley import parse_shareworks_pdf_long_shares
        sample_pdf_txt = (
            "Employee ID Last Name First Name\n"
            "999999 DOE JANE\n"
            "Sales - Long Shares\n"
            "WRCEDEMO0001-1AA RBADEMO001 10003 15 AUG 2022 RSU Grant 1 Long Shares "
            "31-Aug-2026 18-Aug-2023 NO $186.30 USD $186.30 USD 1 $195.11 USD "
            "Brokerage Commission Supplemental Transaction Fee $0.00 USD $0.86 USD $0.00 USD $0.86 USD\n"
            "Share Holdings\n"
            "Atlassian Corporation - NASDAQ 14-Dec-2026 $124.12 USD\n"
        )
        acct_id, ticker, trades = parse_shareworks_pdf_long_shares(sample_pdf_txt, "demo.pdf")
        self.assertEqual(acct_id, "MS_999999")
        self.assertEqual(ticker, "TEAM")
        self.assertEqual(len(trades), 2)
        self.assertEqual(trades[0].date, "2023-08-18")
        self.assertAlmostEqual(trades[0].price_per_unit, 186.30)
        self.assertEqual(trades[1].date, "2026-08-31")
        self.assertAlmostEqual(trades[1].fees, 0.86)

    def test_canonical_csv_full_schema_and_pdf_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_p = root / "canonical.csv"
            csv_p.write_text(
                "type,date,ticker,quantity,price,gross_amount,fees,withholding_tax,currency,account_id,broker,"
                "company_name,isin,lot_id,split_ratio,stc_hint,preferred_acq_date,close_price,as_of_date,"
                "opening_date,ownership_status,institution_name,institution_address,institution_zip,description\n"
                "VEST,2023-08-18,TEAM,10,186.30,1863.00,0,0,USD,MS_999999,MORGAN_STANLEY,Atlassian Corporation,,LOT1,,2,,, ,2023-08-18,OWNER,Morgan Stanley,1585 Broadway NY,10036,RSU vest\n"
                "SELL_TO_COVER,2023-08-20,TEAM,2,188.00,376.00,0,0,USD,MS_999999,MORGAN_STANLEY,,,, ,0,2023-08-18,,,,,,,,STC\n"
                "SELL,2026-08-31,TEAM,4,195.00,780.00,0.50,0,USD,MS_999999,MORGAN_STANLEY,,,LOT1,,,,,,,,,,,Long sale\n"
                "SPLIT,2026-06-01,NVDA,0,0,0,0,0,USD,U0000001,IBKR,,,,10,,,,,,,,,,10 for 1 split\n"
                "DIVIDEND,2026-09-10,MSFT,0,0,10.00,0,2.50,USD,U0000001,IBKR,,,,,,,,,,,,,Div\n"
                "HOLDING,2025-01-15,AAPL,5,180.00,900.00,0,0,USD,U0000001,IBKR,,,,,,,230.00,2026-12-31,,,,,,Snap\n"
                "CASH,2026-12-31,USD,0,0,250.50,0,0,USD,U0000001,IBKR,,,,,,,,,,,,,End cash\n"
                "BOGUS,2026-12-31,AAPL,1,100,100,0,0,USD,U0000001,IBKR,,,,,,,,,,,,,Bad row\n",
                encoding="utf-8",
            )
            b = detect_and_parse(str(csv_p))
            self.assertEqual(len(b.dividends), 1)
            self.assertAlmostEqual(b.dividends[0].withholding_tax, 2.50)
            self.assertEqual(len(b.trades), 4)
            self.assertEqual(len(b.holdings), 1)
            self.assertTrue(b.holdings[0].is_end_snapshot)
            self.assertEqual(len(b.cash_points), 1)
            self.assertAlmostEqual(b.cash_points[0].balance, 250.50)
            self.assertTrue(any("BOGUS" in w for w in b.warnings))

            pdf_p = root / "statement.pdf"
            build_minimal_pdf(pdf_p, ["Some broker PDF"])
            b_pdf = detect_and_parse(str(pdf_p))
            self.assertEqual(len(b_pdf.trades), 0)
            self.assertTrue(any("CSV_FORMAT.md" in w for w in b_pdf.warnings))


if __name__ == "__main__":
    unittest.main()
