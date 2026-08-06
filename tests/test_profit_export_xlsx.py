"""Tests for profit report Excel export (example layout + EFD parcel sheet)."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from openpyxl import load_workbook

import db as dbmod
import exports

pytest.importorskip("flask")


def _seed_ws3_flats(conn, runs, *, parent_number: int = 100, parent_name: str = "Parent Co"):
    """
    Seed minimal WS3 data. ``runs`` maps mail_date -> list of
    (rate_type, postage_claimed, num_pieces, usps_cost_per_piece).
    """
    exists = conn.execute(
        "SELECT 1 FROM customers WHERE customer_number = ?", (parent_number,)
    ).fetchone()
    if not exists:
        conn.execute(
            "INSERT INTO customers (customer_number, customer_name, parent_number, parent_name) "
            "VALUES (?, ?, NULL, NULL)",
            (parent_number, parent_name),
        )
    ns = conn.execute(
        "SELECT 1 FROM ws3_netsort_customers WHERE customer_code = '301079'"
    ).fetchone()
    if not ns:
        conn.execute(
            "INSERT INTO ws3_netsort_customers (customer_code, customer_name) VALUES ('301079', 'Acme Dept')"
        )
    profile_name = f"Profile {parent_number}"
    conn.execute(
        "INSERT INTO ws3_profiles (profile_name, parent_customer_number, reject_fee) VALUES (?, ?, NULL)",
        (profile_name, parent_number),
    )
    profile_id = conn.execute(
        "SELECT id FROM ws3_profiles WHERE profile_name=?", (profile_name,)
    ).fetchone()["id"]
    for i, (mail_date, rows) in enumerate(sorted(runs.items()), start=1):
        mail_id = f"M{parent_number}_{i}"
        conn.execute(
            "INSERT INTO ws3_mail_runs (mail_date, mail_id, run_datetime, source_file_name) VALUES (?, ?, ?, 't.xlsx')",
            (mail_date, mail_id, f"{mail_date} 12:00:00"),
        )
        run_id = conn.execute(
            "SELECT run_id FROM ws3_mail_runs WHERE mail_date=? AND mail_id=?",
            (mail_date, mail_id),
        ).fetchone()["run_id"]
        for rate_type, claimed, pieces, cost_pp in rows:
            conn.execute(
                """
                INSERT INTO ws3_mail_detail (
                    run_id, profile_id, customer_code, rate_type,
                    postage_claimed, postage_applied, num_pieces, pcs_accepted, pcs_rejected,
                    cost_per_piece, usps_cost_per_piece
                ) VALUES (?, ?, '301079', ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (run_id, profile_id, rate_type, claimed, claimed, pieces, pieces, cost_pp, cost_pp),
            )


def test_export_profit_report_xlsx_summary_formulas_and_parcel_efd_sheet(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "profit_export.db"
        monkeypatch.setattr(dbmod, "DB_PATH", p)
        dbmod.init_db()

        conn = dbmod.get_connection()
        try:
            conn.execute(
                "INSERT INTO customers (customer_number, customer_name, parent_number, parent_name) "
                "VALUES (100, 'Parent Co', NULL, NULL)"
            )
            conn.execute(
                "INSERT INTO customers (customer_number, customer_name, parent_number, parent_name) "
                "VALUES (101, 'Child Co', 100, 'Parent Co')"
            )
            conn.execute(
                "INSERT INTO billing_imports (billing_id, file_name, row_count) VALUES ('bx', 'b.csv', 1)"
            )
            conn.execute(
                """
                INSERT INTO billing_records (
                    billing_import_id, custom_account_code, account_name, time_stamp,
                    weight_oz, usps_mail_class,
                    final_postage, fully_paid_postage, billing_amount,
                    zone
                ) VALUES (1, 101, 'Child Co', '4/15/2026 10:00', 16.0, 'CLS', 2.00, 3.00, 5.00, '1')
                """
            )
            conn.commit()
        finally:
            conn.close()

        out = exports.export_profit_report_xlsx(
            "2026-04-01",
            "2026-04-30",
            parent_number=100,
            customer_number=None,
            show_parents=True,
            show_main=True,
            flats_discount=0.10,
            flats_discount_efd=0.23,
            efd_parcel_fee=0.5,
            parcel_fee=0.5,
        )
        assert out.is_file()
        wb = load_workbook(out, data_only=False)

        assert wb.sheetnames[:4] == ["Summary", "Daily", "Flats Detail", "Parcel Profit"]
        assert any(s.startswith("100 ") for s in wb.sheetnames[4:])

        summary = wb["Summary"]
        assert summary["A1"].value == "Profit Report"
        assert summary["B6"].value == 1.63
        assert summary["B7"].value == pytest.approx(0.1, rel=1e-9)
        assert summary["B8"].value == pytest.approx(0.23, rel=1e-9)
        assert summary["B9"].value == "=B6-B7"
        assert summary["A10"].value == "Parcel fee to EFD ($/pc)"
        assert summary["B10"].value == pytest.approx(0.5, rel=1e-9)
        assert summary["A11"].value == "Parcel Reseller fee ($/pc)"
        assert summary["B11"].value == pytest.approx(0.5, rel=1e-9)

        pp = wb["Parcel Profit"]
        assert pp.cell(exports._EFD_PARCEL_INVOICE_HEADER_ROW, 24).value == "billing_amount"
        assert pp.cell(10, 25).value == "=X10+0.5"
        assert pp.cell(5, 2).value == "=B4-B3"

        r8 = None
        for r in range(1, summary.max_row + 1):
            if summary.cell(r, 2).value == "EFD Profit":
                r8 = r
                break
        assert r8 is not None
        assert "Parcel Profit" in str(summary.cell(r8, 3).value)
        assert "B5" in str(summary.cell(r8, 3).value)

        # Supplier = billing − final + qty × reseller fee
        r_sup = None
        for r in range(1, summary.max_row + 1):
            if summary.cell(r, 2).value == "Supplier (Lineage) Profit":
                r_sup = r
                break
        assert r_sup is not None
        assert "$B$11" in str(summary.cell(r_sup, 3).value)

        # Combined parcel supplier is day-then-sum (billing 5 − final 2 + fee 0.5 = 3.5)
        comb_parcel = None
        for r in range(1, summary.max_row + 1):
            if summary.cell(r, 1).value == "Parcel ":
                comb_parcel = r
                break
        assert comb_parcel is not None
        assert summary.cell(comb_parcel, 3).value == pytest.approx(3.5, rel=1e-9)

        daily = wb["Daily"]
        assert daily.cell(1, 1).value == "Date"
        assert daily.cell(1, 4).value == "Flats Profit EFD"
        assert daily.cell(2, 1).value == "2026-04-15"
        assert daily.cell(2, 3).value == 1
        assert daily.cell(2, 7).value == pytest.approx(3.5, rel=1e-9)

        wb.close()
        out.unlink(missing_ok=True)


def test_parcel_profit_from_raw_unit():
    raw = {
        "parcel_count": 2,
        "total_final_postage": 2.0,
        "total_fully_paid_postage": 3.0,
        "total_billing_amount": 7.0,
    }
    out = dbmod.parcel_profit_from_raw(raw)
    assert out["computed"]["postage_fee"] == pytest.approx(2.5, rel=1e-9)
    assert out["computed"]["lineage_revenue"] == pytest.approx(7.5, rel=1e-9)
    assert out["computed"]["efd_profit"] == pytest.approx(-6.5, rel=1e-9)
    assert len(out["lines"]) == 7


def test_parcel_profit_from_raw_custom_fee_per_piece():
    raw = {
        "parcel_count": 3,
        "total_final_postage": 1.0,
        "total_fully_paid_postage": 1.0,
        "total_billing_amount": 10.0,
    }
    out = dbmod.parcel_profit_from_raw(raw, parcel_fee_per_piece=2.0)
    assert out["computed"]["postage_fee"] == pytest.approx(6.0, rel=1e-9)
    line6 = next(x for x in out["lines"] if x["line_no"] == 6)
    assert "2.00" in line6["label"]


def test_export_profit_report_custom_efd_parcel_fee_b10(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "profit_export_fee.db"
        monkeypatch.setattr(dbmod, "DB_PATH", p)
        dbmod.init_db()

        out = exports.export_profit_report_xlsx(
            "2026-04-01",
            "2026-04-30",
            parent_number=None,
            customer_number=None,
            show_parents=True,
            show_main=True,
            flats_discount=0.10,
            flats_discount_efd=0.23,
            efd_parcel_fee=1.33,
            parcel_fee=1.33,
        )
        wb = load_workbook(out, data_only=False)
        summary = wb["Summary"]
        assert summary["A10"].value == "Parcel fee to EFD ($/pc)"
        assert summary["B10"].value == pytest.approx(1.33, rel=1e-9)
        assert summary["B11"].value == pytest.approx(1.33, rel=1e-9)
        parcel_title_row = None
        for r in range(1, summary.max_row + 1):
            if summary.cell(r, 1).value == "Parcel Profit":
                parcel_title_row = r
                break
        assert parcel_title_row is not None
        ph = parcel_title_row + 1
        r_fee = ph + 5  # count, final, fully, billing, then fee
        assert summary.cell(r_fee, 2).value == "Parcel fee to EFD (total)"
        assert summary.cell(r_fee, 3).value == f"=$B$10*C{ph + 1}"
        wb.close()
        out.unlink(missing_ok=True)


def test_export_profit_report_daily_sum_across_rate_case(monkeypatch):
    """Daily sheet splits by mail_date; Combined flats = sum of daily EFD/supplier."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "profit_daily_rate.db"
        monkeypatch.setattr(dbmod, "DB_PATH", p)
        dbmod.init_db()

        conn = dbmod.get_connection()
        try:
            conn.execute(
                "INSERT INTO flat_rate_costs (weight_not_over_oz, rate_retail, effective_date) VALUES (1.0, 1.63, '1900-01-01')"
            )
            conn.execute(
                "INSERT INTO flat_rate_costs (weight_not_over_oz, rate_retail, effective_date) VALUES (1.0, 1.69, '2026-07-12')"
            )
            _seed_ws3_flats(
                conn,
                {
                    "2026-07-10": [("ADC Auto", 123.0, 100, 1.23)],
                    "2026-07-13": [("ADC Auto", 123.0, 100, 1.23)],
                },
            )
            conn.commit()
        finally:
            conn.close()

        out = exports.export_profit_report_xlsx(
            "2026-07-01",
            "2026-07-16",
            parent_number=100,
            customer_number=None,
            show_parents=True,
            show_main=True,
            flats_discount=0.10,
            flats_discount_efd=0.23,
            efd_parcel_fee=1.25,
            parcel_fee=1.25,
        )
        wb = load_workbook(out, data_only=False)
        daily = wb["Daily"]
        # Header + 2 days + total
        assert daily.cell(2, 1).value == "2026-07-10"
        assert daily.cell(3, 1).value == "2026-07-13"
        # EFD/pc = efd_disc - cust_disc = 0.13; ×100 = 13.00 each day
        assert daily.cell(2, 4).value == pytest.approx(13.0, rel=1e-9)
        assert daily.cell(3, 4).value == pytest.approx(13.0, rel=1e-9)
        # Supplier day1: (1.63-0.23-1.23)*100 = 17; day2: (1.69-0.23-1.23)*100 = 23
        assert daily.cell(2, 6).value == pytest.approx(17.0, rel=1e-9)
        assert daily.cell(3, 6).value == pytest.approx(23.0, rel=1e-9)

        summary = wb["Summary"]
        comb_flats = None
        for r in range(1, summary.max_row + 1):
            if summary.cell(r, 1).value == "Flats total profit":
                comb_flats = r
                break
        assert comb_flats is not None
        assert summary.cell(comb_flats, 2).value == pytest.approx(26.0, rel=1e-9)
        assert summary.cell(comb_flats, 3).value == pytest.approx(40.0, rel=1e-9)

        wb.close()
        out.unlink(missing_ok=True)


def test_export_profit_report_parent_sheets(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "profit_parents.db"
        monkeypatch.setattr(dbmod, "DB_PATH", p)
        dbmod.init_db()

        conn = dbmod.get_connection()
        try:
            _seed_ws3_flats(
                conn,
                {"2026-04-03": [("ADC Auto", 123.0, 50, 1.23)]},
                parent_number=100,
                parent_name="Alpha Parent",
            )
            _seed_ws3_flats(
                conn,
                {"2026-04-04": [("ADC Auto", 123.0, 40, 1.23)]},
                parent_number=200,
                parent_name="Beta Parent",
            )
            conn.commit()
        finally:
            conn.close()

        out = exports.export_profit_report_xlsx(
            "2026-04-01",
            "2026-04-30",
            parent_number=None,
            customer_number=None,
            show_parents=True,
            show_main=True,
            flats_discount=0.10,
            flats_discount_efd=0.23,
            efd_parcel_fee=1.25,
            parcel_fee=1.25,
            profit_account_ids=[100, 200],
        )
        wb = load_workbook(out, data_only=False)
        assert wb.sheetnames[:4] == ["Summary", "Daily", "Flats Detail", "Parcel Profit"]
        parent_sheets = wb.sheetnames[4:]
        assert len(parent_sheets) == 2
        assert any("100" in s and "Alpha" in s for s in parent_sheets)
        assert any("200" in s and "Beta" in s for s in parent_sheets)

        alpha = next(s for s in parent_sheets if "100" in s)
        assert "Alpha Parent" in str(wb[alpha]["A1"].value)
        assert wb[alpha]["E4"].value == 50

        wb.close()
        out.unlink(missing_ok=True)


def test_query_profit_daily_breakdown_unit(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "daily_unit.db"
        monkeypatch.setattr(dbmod, "DB_PATH", p)
        dbmod.init_db()
        conn = dbmod.get_connection()
        try:
            conn.execute(
                "INSERT INTO customers (customer_number, customer_name, parent_number, parent_name) "
                "VALUES (100, 'Parent Co', NULL, NULL)"
            )
            conn.execute(
                "INSERT INTO customers (customer_number, customer_name, parent_number, parent_name) "
                "VALUES (101, 'Child Co', 100, 'Parent Co')"
            )
            _seed_ws3_flats(
                conn,
                {"2026-04-10": [("ADC Auto", 123.0, 10, 1.23)]},
                parent_number=100,
            )
            conn.execute(
                "INSERT INTO billing_imports (billing_id, file_name, row_count) VALUES ('bx', 'b.csv', 2)"
            )
            conn.executemany(
                """
                INSERT INTO billing_records (
                    billing_import_id, custom_account_code, account_name, time_stamp,
                    weight_oz, usps_mail_class,
                    final_postage, fully_paid_postage, billing_amount,
                    zone
                ) VALUES (1, 101, 'Child Co', ?, 16.0, 'CLS', ?, ?, ?, '1')
                """,
                [
                    ("4/10/2026 10:00", 1.0, 2.0, 4.0),
                    ("4/11/2026 10:00", 2.0, 3.0, 5.0),
                ],
            )
            conn.commit()
            rows = dbmod.query_profit_daily_breakdown(
                conn,
                "2026-04-01",
                "2026-04-30",
                parent_number=100,
                customer_number=None,
                show_parents=True,
                show_main=True,
                customer_discount=0.10,
                efd_discount=0.23,
                parcel_fee_per_piece=1.25,
                parcel_customer_discount=0.25,
            )
        finally:
            conn.close()

        by_date = {r["date"]: r for r in rows}
        assert set(by_date) == {"2026-04-10", "2026-04-11"}
        assert by_date["2026-04-10"]["flats_volume"] == 10
        assert by_date["2026-04-10"]["parcel_volume"] == 1
        assert by_date["2026-04-11"]["flats_volume"] == 0
        assert by_date["2026-04-11"]["parcel_volume"] == 1
        # Day 4/10 supplier parcel: 4 - 1 + 1.25 = 4.25
        assert by_date["2026-04-10"]["parcel_supplier_profit"] == pytest.approx(4.25, rel=1e-9)
        # Day 4/11: 5 - 2 + 1.25 = 4.25
        assert by_date["2026-04-11"]["parcel_supplier_profit"] == pytest.approx(4.25, rel=1e-9)
