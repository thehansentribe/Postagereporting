"""Lineage-style EFD weekly invoice PDFs (BCBS / GEHA / Zinnia)."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

from reportlab.lib.colors import Color, HexColor, white
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas

import db
import exports

NAVY = HexColor("#1B365D")
TEAL = HexColor("#2E6B8A")
RULE = HexColor("#8AA0B5")
ROW_ALT = HexColor("#F4F7FA")
SECTION = HexColor("#E8EEF3")
MUTED = HexColor("#4A5560")
BLACK = HexColor("#1A1A1A")

EFD_LINEAGE_BILL_TO: dict[int, dict[str, str]] = {
    3901: {"attn": "Bill Duckworth", "name": "EFD Mailing"},
    3899: {"attn": "", "name": "GEHA -EFD Mailing"},
    3900: {"attn": "Bill Duckworth", "name": "Security Benefit/Zinnia -EFD"},
}

EFD_LINEAGE_BILL_ADDRESS = (
    "15595 W. 207th Street",
    "Spring Hill, KS 66083",
)

EFD_LINEAGE_COMPANY = {
    "name": "Lineage Connect KC",
    "street": "1700 Broadway Blvd",
    "city_state_zip": "Kansas City, MO 64108",
    "phone": "(816) 756-2733",
    "terms": "Net 30 Days",
    "acct_mgr": "Elaina Moore",
    "sales_rep": "Jason Hansen",
    "project": "Presort and Postage",
}


def efd_lineage_invoice_number(label: str, end_date: str) -> str:
    """Invoice number: BCBS08142026 (label + MMDDYYYY of week end)."""
    d = datetime.strptime(end_date, "%Y-%m-%d")
    return f"{label.strip()}{d.strftime('%m%d%Y')}"


def efd_lineage_invoice_filename(label: str, end_date: str) -> str:
    """Download name matching samples: ``BCBS 8-14.pdf``."""
    d = datetime.strptime(end_date, "%Y-%m-%d")
    return f"{label.strip()} {d.month}-{d.day}.pdf"


def _bill_to_for_parent(parent_number: int, fallback_name: str) -> dict[str, str]:
    mapped = EFD_LINEAGE_BILL_TO.get(int(parent_number))
    if mapped:
        return {"attn": mapped["attn"], "name": mapped["name"]}
    return {"attn": "Bill Duckworth", "name": (fallback_name or "").strip() or f"Account {parent_number}"}


def _affixed_rate(total: float, qty: int) -> float:
    if int(qty or 0) <= 0:
        return 0.0
    return round(float(total) / int(qty), 4)


def compute_efd_lineage_invoice_lines(
    conn: sqlite3.Connection,
    parent_number: int,
    start_date: str,
    end_date: str,
    *,
    discount: float = 0.23,
    efd_parcel_fee: float = 1.25,
    show_parents: bool = True,
    show_main: bool = True,
    remove_zeros: bool = False,
    summary_label: str | None = None,
    print_date: date | None = None,
) -> dict[str, Any]:
    """
    Totals matching the EFD weekly Summary tab: flats L31/I32, parcels B3/B6.

    ``discount`` is the EFD/reseller flats discount (same as weekly bundle).
    """
    label = summary_label or exports.efd_weekly_summary_label(parent_number)
    data = exports.collect_postage_invoice_data(
        conn,
        parent_number,
        start_date,
        end_date,
        discount=float(discount),
        show_parents=show_parents,
        show_main=show_main,
        remove_zeros=remove_zeros,
    )
    flats_total, flats_qty = exports.postage_invoice_flats_totals(data, float(discount))
    parcels_total, parcels_qty = exports.efd_parcel_price_to_efd_totals(
        conn,
        start_date,
        end_date,
        parent_number,
        efd_parcel_fee=float(efd_parcel_fee),
        show_parents=show_parents,
        show_main=show_main,
    )
    postage = round(flats_total + parcels_total, 2)
    bill_to = _bill_to_for_parent(parent_number, data["parent_name"])
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    printed = print_date or date.today()
    return {
        "parent_number": int(parent_number),
        "label": label,
        "invoice_number": efd_lineage_invoice_number(label, end_date),
        "start_date": start_date,
        "end_date": end_date,
        "end_dt": end_dt,
        "print_date": printed,
        "bill_to": bill_to,
        "flats_qty": int(flats_qty),
        "flats_total": float(flats_total),
        "flats_rate": _affixed_rate(flats_total, flats_qty),
        "parcels_qty": int(parcels_qty),
        "parcels_total": float(parcels_total),
        "parcels_rate": _affixed_rate(parcels_total, parcels_qty),
        "postage": postage,
        "balance_due": postage,
    }


def _fmt_money(value: float) -> str:
    return f"${value:,.2f}"


def _fmt_qty(value: int) -> str:
    return f"{int(value):,}"


def _fmt_rate(value: float) -> str:
    return f"{value:.4f}"


def _fmt_mdy(d: date | datetime) -> str:
    return d.strftime("%m/%d/%Y")


def _draw_right(c: canvas.Canvas, x: float, y: float, text: str, font: str, size: float) -> None:
    c.setFont(font, size)
    c.drawRightString(x, y, text)


def _hline(c: canvas.Canvas, x1: float, x2: float, y: float, color: Color, width: float = 0.6) -> None:
    c.setStrokeColor(color)
    c.setLineWidth(width)
    c.line(x1, y, x2, y)


def render_efd_lineage_invoice_pdf(path: Path, invoice: dict[str, Any]) -> None:
    """Draw one Lineage-style invoice page to ``path``."""
    c = canvas.Canvas(str(path), pagesize=letter, pageCompression=0)
    width, height = letter
    left = 0.65 * inch
    right = width - 0.65 * inch
    company = EFD_LINEAGE_COMPANY
    bill = invoice["bill_to"]
    printed: date = invoice["print_date"]
    end_dt: datetime = invoice["end_dt"]

    y = height - 0.45 * inch
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 8)
    c.drawString(left, y, _fmt_mdy(printed))
    _draw_right(c, right, y, "Page 1 of 1", "Helvetica", 8)

    y -= 18
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 13)
    c.drawString(left, y, company["name"])
    y -= 13
    c.setFillColor(BLACK)
    c.setFont("Helvetica", 8.5)
    c.drawString(
        left,
        y,
        f"{company['name']} | {company['street']} | {company['city_state_zip']}",
    )
    y -= 12
    c.drawString(left, y, f"Phone: {company['phone']}")
    y -= 8
    _hline(c, left, right, y, TEAL, 1.4)

    y -= 22
    meta_x = 4.15 * inch
    meta_label_x = meta_x
    meta_value_x = right
    bill_y = y

    c.setFillColor(MUTED)
    c.setFont("Helvetica", 8)
    attn = (bill.get("attn") or "").strip()
    if attn:
        c.drawString(left, bill_y, "Attn:")
        c.setFillColor(BLACK)
        c.setFont("Helvetica", 9)
        c.drawString(left + 32, bill_y, attn)
        bill_y -= 13
    c.setFillColor(BLACK)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(left, bill_y, bill["name"])
    bill_y -= 13
    c.setFont("Helvetica", 9)
    for line in EFD_LINEAGE_BILL_ADDRESS:
        c.drawString(left, bill_y, line)
        bill_y -= 12

    meta_rows = [
        ("Cust. Code:", str(invoice["parent_number"])),
        ("PO #:", ""),
        ("Terms:", company["terms"]),
        ("Invoice Date:", _fmt_mdy(end_dt)),
        ("Date of Service:", _fmt_mdy(end_dt)),
        ("Acct. Mgr:", company["acct_mgr"]),
        ("Sales Rep:", company["sales_rep"]),
        ("Project:", company["project"]),
        ("Invoice #:", invoice["invoice_number"]),
    ]
    my = y
    for label, value in meta_rows:
        c.setFillColor(MUTED)
        c.setFont("Helvetica", 8)
        c.drawString(meta_label_x, my, label)
        c.setFillColor(BLACK)
        c.setFont("Helvetica-Bold" if label.startswith("Invoice") else "Helvetica", 8.5)
        _draw_right(
            c,
            meta_value_x,
            my,
            value,
            "Helvetica-Bold" if label.startswith("Invoice") else "Helvetica",
            8.5,
        )
        my -= 12

    y = min(bill_y, my) - 10
    _hline(c, left, right, y, RULE, 0.6)

    y -= 22
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 16)
    c.drawCentredString(width / 2, y, "Invoice")
    y -= 16
    c.setFillColor(BLACK)
    c.setFont("Helvetica", 10)
    c.drawCentredString(width / 2, y, bill["name"])

    y -= 18
    y = _draw_service_section(
        c,
        left,
        right,
        y,
        "Mailing/Presort",
        [("Meter Flat", 0.0, 0.0), ("Presort Flat", 0.0, 0.0)],
        unit_header=True,
    )
    y -= 8
    y = _draw_service_section(
        c,
        left,
        right,
        y,
        "Delivery/Pickup",
        [("Daily Pick-Up", 0.0, 0.0)],
        unit_header=False,
    )
    y -= 8
    y = _draw_postage_section(c, left, right, y, invoice)

    y -= 16
    _draw_totals(c, right, y, invoice)

    c.save()


def _col_xs(left: float, right: float) -> dict[str, float]:
    return {
        "qty": left + 0.05 * inch,
        "desc": left + 1.15 * inch,
        "rate": right - 2.15 * inch,
        "ext": right - 0.08 * inch,
        "left": left,
        "right": right,
    }


def _draw_section_bar(c: canvas.Canvas, left: float, right: float, y: float, title: str) -> float:
    c.setFillColor(SECTION)
    c.rect(left, y - 4, right - left, 16, fill=1, stroke=0)
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(left + 6, y, title)
    return y - 16


def _draw_service_section(
    c: canvas.Canvas,
    left: float,
    right: float,
    y: float,
    title: str,
    rows: list[tuple[str, float, float]],
    *,
    unit_header: bool,
) -> float:
    cols = _col_xs(left, right)
    if unit_header:
        c.setFillColor(MUTED)
        c.setFont("Helvetica-Bold", 7.5)
        c.drawString(cols["qty"], y, "Quantity")
        c.drawString(cols["desc"], y, "Description")
        _draw_right(c, cols["rate"] + 0.7 * inch, y, "Unit Price", "Helvetica-Bold", 7.5)
        _draw_right(c, cols["ext"], y, "Ext Price", "Helvetica-Bold", 7.5)
        y -= 6
        _hline(c, left, right, y, RULE, 0.5)
        y -= 12

    y = _draw_section_bar(c, left, right, y, title)
    y -= 4
    for i, (desc, unit, ext) in enumerate(rows):
        if i % 2 == 0:
            c.setFillColor(ROW_ALT)
            c.rect(left, y - 4, right - left, 14, fill=1, stroke=0)
        c.setFillColor(BLACK)
        c.setFont("Helvetica", 8.5)
        c.drawString(cols["desc"], y, desc)
        _draw_right(c, cols["rate"] + 0.7 * inch, y, f"{unit:.5f}", "Helvetica", 8.5)
        _draw_right(c, cols["ext"], y, _fmt_money(ext), "Helvetica", 8.5)
        y -= 14
    c.setFillColor(MUTED)
    c.setFont("Helvetica", 8)
    _draw_right(c, cols["rate"] + 0.7 * inch, y, "Subtotal:", "Helvetica", 8)
    c.setFillColor(BLACK)
    _draw_right(c, cols["ext"], y, _fmt_money(0.0), "Helvetica", 8.5)
    y -= 6
    _hline(c, left, right, y, RULE, 0.4)
    return y - 4


def _draw_postage_section(
    c: canvas.Canvas, left: float, right: float, y: float, invoice: dict[str, Any]
) -> float:
    cols = _col_xs(left, right)
    y = _draw_section_bar(c, left, right, y, "Postage")
    y -= 2
    c.setFillColor(MUTED)
    c.setFont("Helvetica-Bold", 7.5)
    c.drawString(cols["qty"], y, "Quantity")
    c.drawString(cols["desc"], y, "Description")
    _draw_right(c, cols["rate"] + 0.7 * inch, y, "Postage Affixed Rate", "Helvetica-Bold", 7.5)
    _draw_right(c, cols["ext"], y, "Total", "Helvetica-Bold", 7.5)
    y -= 6
    _hline(c, left, right, y, RULE, 0.5)
    y -= 12

    rows = [
        ("Flats", invoice["flats_qty"], invoice["flats_rate"], invoice["flats_total"]),
        ("Parcels", invoice["parcels_qty"], invoice["parcels_rate"], invoice["parcels_total"]),
    ]
    for i, (desc, qty, rate, total) in enumerate(rows):
        if i % 2 == 0:
            c.setFillColor(ROW_ALT)
            c.rect(left, y - 4, right - left, 14, fill=1, stroke=0)
        c.setFillColor(BLACK)
        c.setFont("Helvetica", 8.5)
        c.drawString(cols["qty"], y, _fmt_qty(qty))
        c.drawString(cols["desc"], y, desc)
        _draw_right(c, cols["rate"] + 0.7 * inch, y, _fmt_rate(rate), "Helvetica", 8.5)
        _draw_right(c, cols["ext"], y, _fmt_money(total), "Helvetica", 8.5)
        y -= 14
    return y


def _draw_totals(c: canvas.Canvas, right: float, y: float, invoice: dict[str, Any]) -> None:
    label_x = right - 1.85 * inch
    rows = [
        ("Subtotal:", 0.0, False),
        ("Tax:", 0.0, False),
        ("Total:", 0.0, False),
        ("Postage:", invoice["postage"], False),
        ("Balance Due:", invoice["balance_due"], True),
    ]
    for label, amount, emphasize in rows:
        if emphasize:
            c.setFillColor(NAVY)
            c.rect(label_x - 8, y - 5, right - (label_x - 8), 16, fill=1, stroke=0)
            c.setFillColor(white)
            font = "Helvetica-Bold"
        else:
            c.setFillColor(MUTED if label != "Postage:" else BLACK)
            font = "Helvetica-Bold" if label in ("Postage:", "Total:") else "Helvetica"
        c.setFont(font, 9 if emphasize else 8.5)
        c.drawString(label_x, y, label)
        _draw_right(c, right, y, _fmt_money(amount), font, 9 if emphasize else 8.5)
        y -= 15


def export_efd_lineage_invoice_pdf(
    parent_number: int,
    start_date: str,
    end_date: str,
    *,
    discount: float = 0.23,
    efd_parcel_fee: float = 1.25,
    show_parents: bool = True,
    show_main: bool = True,
    remove_zeros: bool = False,
    print_date: date | None = None,
    conn: sqlite3.Connection | None = None,
) -> Path:
    """Write one EFD Lineage invoice PDF to a temp path."""
    own_conn = conn is None
    if own_conn:
        conn = db.get_connection()
    try:
        invoice = compute_efd_lineage_invoice_lines(
            conn,
            parent_number,
            start_date,
            end_date,
            discount=discount,
            efd_parcel_fee=efd_parcel_fee,
            show_parents=show_parents,
            show_main=show_main,
            remove_zeros=remove_zeros,
            print_date=print_date,
        )
        label = invoice["label"]
        fd, tmp = tempfile.mkstemp(
            suffix=f"_EFD_Invoice_{label}_{end_date}.pdf",
            prefix="efd_invoice_",
        )
        os.close(fd)
        out = Path(tmp)
        render_efd_lineage_invoice_pdf(out, invoice)
        return out
    finally:
        if own_conn:
            conn.close()
