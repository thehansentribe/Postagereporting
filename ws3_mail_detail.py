"""NetSort WS3 FCFL Customer Mail Detail XLS import (see Helper Files WS3 skill)."""

from __future__ import annotations

import csv
import logging
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

import db
from importer import resolve_xlsx_path

logger = logging.getLogger(__name__)

SKIP_COL0 = {
    "Customer Mail Details",
    "Name of Customer",
    "Profile Name",
    "Report:",
    "Entry:",
    "Sort:",
    "Date:",
}
# Rate-type labels captured from column 19. NetSort renamed some labels when the new
# postage rates took effect (e.g. "MXD ADC Auto" -> "MXDAuto"); both spellings are kept
# and stored as-is so historical and new mailings both import. "ADCAuto" is included
# defensively, mirroring the same rename pattern for "ADC Auto".
# Later NetSort exports also emit FiveDigitAuto / MXD Machinable / SCF Machinable.
RATE_TYPES = frozenset(
    {
        "ThreeDigitAuto",
        "FiveDigitAuto",
        "ADC Auto",
        "ADCAuto",
        "MXD ADC Auto",
        "MXDAuto",
        "MXD Machinable",
        "SCF Machinable",
        "Single Piece",
    }
)
TOTAL_LABELS = frozenset({"Profile Total", "Customer Total"})

# Rate-like labels that are intentionally NOT imported (legacy non-automation label).
# Kept separate so they don't trigger the unrecognized-label warning below.
# Note: "MXD Machinable" (no "ADC") is a current NetSort label and IS imported above.
KNOWN_IGNORED_RATE_TYPES = frozenset({"MXD ADC Machinable"})

MAIL_ID_LABELS = frozenset({"Mail ID :", "Mail ID:"})
PROFILE_RE = re.compile(r"^(\d{6})\s+(.*)$")


def parse_date_from_filename(path: str) -> str | None:
    """YYYY-MM-DD from WS3_FCFL_CustomerMailDetail[_ ]M-D-YY.xls"""
    base = os.path.basename(path)
    m = re.search(r"(\d{1,2})-(\d{1,2})-(\d{2,4})\.(?:xls|xlsx)$", base, re.IGNORECASE)
    if not m:
        return None
    month, day, year = m.group(1), m.group(2), m.group(3)
    if len(year) == 2:
        year = "20" + year
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def parse_mail_id_date(mail_id: str | None) -> str | None:
    """
    Parse NetSort Mail ID (MMDDYY_F) to YYYY-MM-DD.

    Input examples: '040626_F', '041726_F'. Primary source is BI8; backups are
    other Mail ID cells on the sheet when BI8 is empty.
    """
    if mail_id is None:
        return None
    s = str(mail_id).strip()
    if not s:
        return None
    date_part = s.split("_", 1)[0].strip()
    if len(date_part) != 6 or not date_part.isdigit():
        return None
    month = date_part[0:2]
    day = date_part[2:4]
    yy = date_part[4:6]
    year = f"20{yy}"
    try:
        datetime.strptime(f"{year}-{month}-{day}", "%Y-%m-%d")
    except ValueError:
        return None
    return f"{year}-{month}-{day}"


def _cell_str(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip()


def read_bi8_mail_id(xlsx_path: str) -> str | None:
    """Mail ID string from cell BI8 (e.g. '040626_F')."""
    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        ws = wb.active
        v = ws["BI8"].value
    finally:
        wb.close()
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _mail_id_from_row(cells: tuple[Any, ...] | list[Any]) -> str | None:
    """If this row has a Mail ID label, return the first parseable Mail ID on the row."""
    strs = [_cell_str(v) for v in cells]
    if not any(s in MAIL_ID_LABELS for s in strs):
        return None
    for s in strs:
        if parse_mail_id_date(s):
            return s
    return None


def _scan_sheet_for_mail_id(xlsx_path: str) -> str | None:
    """First labeled Mail ID on the sheet, else first parseable MMDDYY_F cell."""
    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        ws = wb.active
        unlabeled: str | None = None
        for raw_row in ws.iter_rows(values_only=True):
            cells = raw_row or ()
            labeled = _mail_id_from_row(cells)
            if labeled:
                return labeled
            if unlabeled is None:
                for v in cells:
                    s = _cell_str(v)
                    if parse_mail_id_date(s):
                        unlabeled = s
                        break
        return unlabeled
    finally:
        wb.close()


def read_ws3_mail_id(xlsx_path: str) -> str | None:
    """Mail ID from BI8 when parseable; otherwise scan the sheet for MMDDYY_F."""
    bi8 = read_bi8_mail_id(xlsx_path)
    if parse_mail_id_date(bi8):
        return bi8
    return _scan_sheet_for_mail_id(xlsx_path)


def read_mail_date_from_bi8(xlsx_path: str) -> str | None:
    """WS3 mail_date from Mail ID (BI8 first, then other Mail ID cells)."""
    return parse_mail_id_date(read_ws3_mail_id(xlsx_path))


def parse_currency(val: Any) -> float | None:
    if val is None:
        return None
    s = re.sub(r"^[^\d\-]+", "", str(val).strip()).replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def parse_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        return int(float(str(val).strip().replace(",", "")))
    except ValueError:
        return None


def calc_cost_per_piece(postage_applied: float | None, num_pieces: int | None) -> float | None:
    if postage_applied is None or not num_pieces or num_pieces == 0:
        return None
    return round(float(postage_applied) / int(num_pieces), 4)


def calc_usps_cost_per_piece(postage_claimed: float | None, num_pieces: int | None) -> float | None:
    if postage_claimed is None or not num_pieces or num_pieces == 0:
        return None
    return round(float(postage_claimed) / int(num_pieces), 4)


def _row_run_datetime(cells: tuple[Any, ...] | list[Any]) -> str | None:
    strs = [_cell_str(v) for v in cells]
    for i, s in enumerate(strs):
        if s != "Date:":
            continue
        for later in strs[i + 1 :]:
            if later:
                return later
    return None


def _classic_rate_row(
    g,
    current_customer_code: str | None,
    current_profile_name: str | None,
    col19: str,
) -> dict[str, Any] | None:
    if col19 not in RATE_TYPES or not current_customer_code:
        return None
    is_single = col19 == "Single Piece"
    num_pieces = parse_int(g(66))
    pcs_accepted = parse_int(g(75)) if is_single else parse_int(g(70))
    if is_single:
        pcs_rejected = parse_int(g(75))
    else:
        pcs_rejected = (
            (num_pieces - pcs_accepted)
            if (num_pieces is not None and pcs_accepted is not None)
            else None
        )
    if pcs_rejected is not None and pcs_rejected < 0:
        pcs_rejected = 0
    postage_applied = parse_currency(g(53))
    return {
        "customer_code": current_customer_code,
        "profile_name": current_profile_name or "",
        "rate_type": col19,
        "postage_claimed": parse_currency(g(40)),
        "postage_applied": postage_applied,
        "num_pieces": num_pieces,
        "pcs_accepted": pcs_accepted,
        "pcs_rejected": pcs_rejected,
        "cost_per_piece": calc_cost_per_piece(postage_applied, num_pieces),
    }


def _parse_ws3_classic(
    data_rows: list[tuple[Any, ...]],
) -> tuple[str | None, str | None, dict[str, str], list[dict[str, Any]]]:
    mail_id = None
    run_datetime = None
    customers: dict[str, str] = {}
    rows: list[dict[str, Any]] = []

    current_customer_name: str | None = None
    current_customer_code: str | None = None
    current_profile_name: str | None = None

    for c in data_rows:

        def g(i: int, _c: tuple[Any, ...] = c) -> Any:
            try:
                return _c[i]
            except (IndexError, TypeError):
                return None

        col0 = str(g(0) or "").strip()
        col1 = str(g(1) or "").strip()
        col5 = str(g(5) or "").strip()
        col7 = str(g(7) or "").strip()
        col19 = str(g(19) or "").strip()
        col21 = str(g(21) or "").strip()

        labeled = _mail_id_from_row(c)
        if labeled:
            mail_id = labeled
        rdt = _row_run_datetime(c)
        if rdt:
            run_datetime = rdt

        if col5 == "Customer Mail Details":
            continue
        if col0 in SKIP_COL0:
            continue
        if col21 in TOTAL_LABELS:
            continue

        if (
            col1
            and str(g(14) or "").strip().startswith("$")
            and str(g(16) or "").strip() == "Metered"
        ):
            current_customer_name = col1
            current_customer_code = None
            current_profile_name = None
            continue

        if col7 and re.match(r"^\d{6}\s", col7):
            current_profile_name = col7
            m = re.match(r"^(\d{6})", col7)
            current_customer_code = m.group(1) if m else None
            if current_customer_code and current_customer_name:
                customers.setdefault(current_customer_code, current_customer_name)
            # No `continue`: this NetSort layout puts the first rate type on the
            # same row as the profile name, so fall through to the rate block.

        if (
            col19
            and col19 not in RATE_TYPES
            and col19 not in TOTAL_LABELS
            and col19 not in KNOWN_IGNORED_RATE_TYPES
            and current_customer_code
            and (parse_currency(g(40)) is not None or parse_int(g(66)) is not None)
        ):
            logger.warning(
                "WS3 unrecognized rate_type %r skipped (customer_code=%s, profile=%r)",
                col19,
                current_customer_code,
                current_profile_name,
            )

        rate_row = _classic_rate_row(g, current_customer_code, current_profile_name, col19)
        if rate_row:
            rows.append(rate_row)

    return mail_id, run_datetime, customers, rows


def _content_numeric_tokens(cells: tuple[Any, ...]) -> list[tuple[str, float | int]]:
    """Left-to-right currency then integer tokens, skipping labels and profile text."""
    out: list[tuple[str, float | int]] = []
    for v in cells:
        s = _cell_str(v)
        if not s:
            continue
        if s in RATE_TYPES or s in MAIL_ID_LABELS or s in TOTAL_LABELS or s in SKIP_COL0:
            continue
        if s == "Metered" or PROFILE_RE.match(s):
            continue
        has_decimal = "." in s.replace(",", "")
        cur = parse_currency(v)
        if cur is not None and has_decimal:
            out.append(("currency", cur))
            continue
        iv = parse_int(v)
        if iv is not None:
            out.append(("int", iv))
    return out


def _content_rate_row(
    cells: tuple[Any, ...],
    current_customer_code: str | None,
    current_profile_name: str | None,
) -> dict[str, Any] | None:
    if not current_customer_code:
        return None
    strs = [_cell_str(v) for v in cells]
    rate = next((s for s in strs if s in RATE_TYPES), None)
    if not rate:
        return None
    tokens = _content_numeric_tokens(cells)
    currencies = [float(v) for kind, v in tokens if kind == "currency"]
    ints = [int(v) for kind, v in tokens if kind == "int"]
    postage_claimed = currencies[0] if currencies else None
    postage_applied = currencies[1] if len(currencies) > 1 else None
    num_pieces = ints[0] if ints else None
    pcs_accepted = ints[1] if len(ints) > 1 else num_pieces
    pcs_rejected = None
    if num_pieces is not None and pcs_accepted is not None:
        pcs_rejected = max(0, num_pieces - pcs_accepted)
    return {
        "customer_code": current_customer_code,
        "profile_name": current_profile_name or "",
        "rate_type": rate,
        "postage_claimed": postage_claimed,
        "postage_applied": postage_applied,
        "num_pieces": num_pieces,
        "pcs_accepted": pcs_accepted,
        "pcs_rejected": pcs_rejected,
        "cost_per_piece": calc_cost_per_piece(postage_applied, num_pieces),
    }


def _parse_ws3_content(
    data_rows: list[tuple[Any, ...]],
) -> tuple[str | None, str | None, dict[str, str], list[dict[str, Any]]]:
    """Locate profile / rate by cell content when NetSort shifts columns."""
    mail_id = None
    run_datetime = None
    customers: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    current_customer_code: str | None = None
    current_profile_name: str | None = None

    for c in data_rows:
        labeled = _mail_id_from_row(c)
        if labeled:
            mail_id = labeled
        rdt = _row_run_datetime(c)
        if rdt:
            run_datetime = rdt

        strs = [_cell_str(v) for v in c]
        if any(s in TOTAL_LABELS for s in strs):
            continue

        for s in strs:
            m = PROFILE_RE.match(s)
            if not m:
                continue
            current_customer_code = m.group(1)
            current_profile_name = s
            rest = (m.group(2) or "").strip()
            if rest:
                customers.setdefault(current_customer_code, rest)
            break

        rate_row = _content_rate_row(c, current_customer_code, current_profile_name)
        if rate_row:
            rows.append(rate_row)

    return mail_id, run_datetime, customers, rows


def parse_ws3_xlsx(xlsx_path: str) -> tuple[str | None, str | None, dict[str, str], list[dict[str, Any]]]:
    """Returns mail_id, run_datetime, customers dict, detail rows."""
    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        data_rows = [tuple(r) for r in wb.active.iter_rows(values_only=True)]
    finally:
        wb.close()

    mail_id, run_datetime, customers, rows = _parse_ws3_classic(data_rows)
    if rows:
        return mail_id, run_datetime, customers, rows

    c_mail, c_dt, c_cust, c_rows = _parse_ws3_content(data_rows)
    return (
        mail_id or c_mail,
        run_datetime or c_dt,
        c_cust or customers,
        c_rows,
    )


def _ensure_profile_id(conn: sqlite3.Connection, profile_name: str) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO ws3_profiles (profile_name) VALUES (?)",
        (profile_name,),
    )
    r = conn.execute(
        "SELECT id FROM ws3_profiles WHERE profile_name = ?", (profile_name,)
    ).fetchone()
    return int(r[0])


def write_mail_detail_export_csv(conn: sqlite3.Connection, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "run_id",
                "mail_date",
                "mail_id",
                "customer_code",
                "customer_name",
                "profile_name",
                "rate_type",
                "postage_claimed",
                "postage_applied",
                "num_pieces",
                "pcs_accepted",
                "pcs_rejected",
                "cost_per_piece",
            ]
        )
        for row in conn.execute(
            """
            SELECT d.run_id, r.mail_date, r.mail_id,
                   d.customer_code, nc.customer_name,
                   p.profile_name, d.rate_type,
                   d.postage_claimed, d.postage_applied,
                   d.num_pieces, d.pcs_accepted, d.pcs_rejected, d.cost_per_piece
            FROM ws3_mail_detail d
            JOIN ws3_mail_runs r ON r.run_id = d.run_id
            JOIN ws3_netsort_customers nc ON nc.customer_code = d.customer_code
            JOIN ws3_profiles p ON p.id = d.profile_id
            ORDER BY r.mail_date, d.customer_code, d.id
            """
        ):
            w.writerow(list(row))


def process_ws3_mail_detail_file(
    xls_path: str,
    db_path: Path | str,
    csv_out_path: Path | str | None = None,
    *,
    replace_existing: bool = False,
) -> dict[str, Any]:
    """
    Convert .xls to .xlsx, parse, insert into postage.db, refresh mail_detail_export.csv.

    De-duplication is by mailing identity (mail_date, mail_id) from Mail ID
    (BI8 first, then other Mail ID cells), not by filename: browsers reuse
    download suffixes like "(15)", so the same name can hold unrelated mailings.
    Skips if (mail_date, mail_id) already exists unless ``replace_existing`` is
    True (deletes the prior run, then imports).
    """
    db_path = Path(db_path)
    file_name = os.path.basename(xls_path)

    root = Path(__file__).resolve().parent
    if csv_out_path is None:
        csv_out_path = root / "reports" / "mail_detail_export.csv"
    else:
        csv_out_path = Path(csv_out_path)

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    xlsx_path = resolve_xlsx_path(xls_path)

    bi8_mail_id = read_bi8_mail_id(xlsx_path)
    used_backup_mail_id = parse_mail_id_date(bi8_mail_id) is None
    resolved_mail_id = read_ws3_mail_id(xlsx_path)
    mail_date = parse_mail_id_date(resolved_mail_id)
    if not mail_date:
        conn.close()
        raise ValueError(
            "Cannot determine WS3 mail date from Mail ID (expected MMDDYY_F in BI8 "
            f"or on a Mail ID row): {file_name!r} BI8={bi8_mail_id!r}"
        )

    mail_id, run_dt, customers, detail_rows = parse_ws3_xlsx(xlsx_path)
    if not mail_id or not parse_mail_id_date(mail_id):
        mail_id = resolved_mail_id or ""
    mail_id = mail_id or ""
    if bi8_mail_id and mail_id and parse_mail_id_date(bi8_mail_id) and bi8_mail_id.strip() != mail_id.strip():
        logger.warning(
            "WS3 Mail ID mismatch: BI8=%r parse_ws3_xlsx=%r file=%r",
            bi8_mail_id,
            mail_id,
            file_name,
        )

    if not detail_rows and used_backup_mail_id:
        conn.close()
        raise ValueError(
            "WS3 file has a Mail ID but no parseable rate rows "
            f"(shifted layout not recognized): {file_name!r} mail_id={mail_id!r}"
        )

    for r in detail_rows:
        code = str(r.get("customer_code") or "")
        if code and code not in customers:
            customers[code] = r.get("profile_name") or f"Account {code}"

    existing_run = conn.execute(
        "SELECT run_id FROM ws3_mail_runs WHERE mail_date = ? AND mail_id = ?",
        (mail_date, mail_id),
    ).fetchone()
    if existing_run:
        if not replace_existing:
            conn.close()
            return {
                "skipped": True,
                "reason": "duplicate_mail_run",
                "file_name": file_name,
                "mail_date": mail_date,
                "mail_id": mail_id,
            }
        conn.execute("DELETE FROM ws3_mail_runs WHERE run_id = ?", (int(existing_run["run_id"]),))
        conn.commit()

    try:
        for code, name in customers.items():
            conn.execute(
                """
                INSERT OR IGNORE INTO ws3_netsort_customers (customer_code, customer_name)
                VALUES (?, ?)
                """,
                (code, name),
            )

        cur = conn.execute(
            """
            INSERT INTO ws3_mail_runs (mail_date, mail_id, run_datetime, source_file_name)
            VALUES (?, ?, ?, ?)
            """,
            (mail_date, mail_id, run_dt, file_name),
        )
        run_id = int(cur.lastrowid)

        insert_detail: list[tuple[Any, ...]] = []
        for r in detail_rows:
            pid = _ensure_profile_id(conn, r["profile_name"])
            insert_detail.append(
                (
                    run_id,
                    pid,
                    r["customer_code"],
                    r["rate_type"],
                    r["postage_claimed"],
                    r["postage_applied"],
                    r["num_pieces"],
                    r["pcs_accepted"],
                    r["pcs_rejected"],
                    r["cost_per_piece"],
                    calc_usps_cost_per_piece(r["postage_claimed"], r["num_pieces"]),
                )
            )

        conn.executemany(
            """
            INSERT INTO ws3_mail_detail (
                run_id, profile_id, customer_code, rate_type,
                postage_claimed, postage_applied, num_pieces,
                pcs_accepted, pcs_rejected, cost_per_piece, usps_cost_per_piece
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            insert_detail,
        )

        conn.execute(
            """
            INSERT INTO ws3_imports (file_name, mail_date, run_id, row_count)
            VALUES (?, ?, ?, ?)
            """,
            (file_name, mail_date, run_id, len(detail_rows)),
        )

        db.recompute_ws3_parent_rejects_for_mail_dates(conn, [mail_date])
        conn.commit()

        write_mail_detail_export_csv(conn, csv_out_path)
    except Exception:
        conn.rollback()
        conn.close()
        raise

    conn.close()
    return {
        "skipped": False,
        "file_name": file_name,
        "mail_date": mail_date,
        "mail_id": mail_id,
        "run_id": run_id,
        "rows_imported": len(detail_rows),
        "csv_path": str(csv_out_path),
    }
