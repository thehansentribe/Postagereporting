"""Tests for Lineage-style EFD weekly invoice PDFs."""

from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path

import pytest

import db
import invoice_pdf


def test_efd_lineage_invoice_number() -> None:
    assert invoice_pdf.efd_lineage_invoice_number("BCBS", "2026-08-14") == "BCBS08142026"
    assert invoice_pdf.efd_lineage_invoice_number("GEHA", "2026-08-14") == "GEHA08142026"
    assert invoice_pdf.efd_lineage_invoice_number("Zinnia", "2026-08-14") == "Zinnia08142026"


def test_efd_lineage_invoice_filename() -> None:
    assert invoice_pdf.efd_lineage_invoice_filename("BCBS", "2026-08-14") == "BCBS 8-14.pdf"
    assert invoice_pdf.efd_lineage_invoice_filename("GEHA", "2026-01-05") == "GEHA 1-5.pdf"


def _seed_geha_week(conn) -> None:
    conn.execute(
        "INSERT INTO customers (customer_number, customer_name) VALUES (3899, 'GEHA -EFD Mailing')"
    )
    conn.execute(
        """
        INSERT INTO flat_rate_costs (weight_not_over_oz, rate_retail, effective_date)
        VALUES (1, 3.1187, '2026-01-01')
        """
    )
    conn.execute(
        "INSERT INTO postage_imports (file_name, file_date, row_count) VALUES ('x.csv', '2026-08-10', 1)"
    )
    conn.execute(
        """
        INSERT INTO postage_data (
            import_id, file_date, account_code, mail_class,
            weight_oz, pieces, total_cost, unmatched_account
        ) VALUES (1, '2026-08-10', 3899, '1CA5DFlt', 1.0, 46, 100.0, 0)
        """
    )
    conn.execute(
        "INSERT INTO billing_imports (billing_id, file_name, row_count) VALUES ('b1', 'p.csv', 9)"
    )
    import_id = conn.execute(
        "SELECT id FROM billing_imports WHERE billing_id = 'b1'"
    ).fetchone()["id"]
    amounts = [8.08] * 8 + [8.12]
    for i, amt in enumerate(amounts, 1):
        conn.execute(
            """
            INSERT INTO billing_records (
                billing_import_id, custom_account_code, time_stamp, weight_oz, billing_amount
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (import_id, 3899, "8/10/2026 10:00", 16.0, amt),
        )
    conn.commit()


def test_compute_efd_lineage_invoice_lines_geha_style(monkeypatch) -> None:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "geha_invoice.db"
        monkeypatch.setattr(db, "DB_PATH", p)
        db.init_db()
        conn = db.get_connection()
        try:
            _seed_geha_week(conn)
            invoice = invoice_pdf.compute_efd_lineage_invoice_lines(
                conn,
                3899,
                "2026-08-10",
                "2026-08-14",
                discount=0.23,
                efd_parcel_fee=1.25,
                print_date=date(2026, 8, 16),
            )
        finally:
            conn.close()

    assert invoice["invoice_number"] == "GEHA08142026"
    assert invoice["flats_qty"] == 46
    assert invoice["flats_total"] == pytest.approx(132.88, abs=0.01)
    assert invoice["parcels_qty"] == 9
    assert invoice["parcels_total"] == pytest.approx(84.01, abs=0.01)
    assert invoice["postage"] == pytest.approx(216.89, abs=0.01)
    assert invoice["balance_due"] == invoice["postage"]
    assert invoice["bill_to"]["name"] == "GEHA -EFD Mailing"


def test_export_efd_lineage_invoice_pdf_contains_key_text(monkeypatch) -> None:
    pytest.importorskip("reportlab")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "geha_pdf.db"
        monkeypatch.setattr(db, "DB_PATH", p)
        db.init_db()
        conn = db.get_connection()
        try:
            _seed_geha_week(conn)
        finally:
            conn.close()

        out = invoice_pdf.export_efd_lineage_invoice_pdf(
            3899,
            "2026-08-10",
            "2026-08-14",
            discount=0.23,
            efd_parcel_fee=1.25,
            print_date=date(2026, 8, 16),
        )
        raw = out.read_bytes()
        out.unlink(missing_ok=True)

    assert raw.startswith(b"%PDF")
    assert b"GEHA08142026" in raw
    assert b"Lineage Connect KC" in raw
    assert b"Net 30 Days" in raw
    assert b"Balance Due" in raw
    assert b"GEHA -EFD Mailing" in raw
