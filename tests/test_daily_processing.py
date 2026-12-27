"""Transactions-by-Account import and leftover daily-processing checks."""

from __future__ import annotations

import importlib
import tempfile
from pathlib import Path

import pytest
from openpyxl import Workbook

import db as dbmod
import importer
import watcher as watchermod

pytest.importorskip("flask")


def _write_txn_xlsx(path: Path, mail_date_label: str, events: list[tuple]) -> None:
    """events: (account, workstation, operator, cls, start, pieces, cost)."""
    wb = Workbook()
    ws = wb.active
    ws.append(["Pitney Bowes"])
    ws.append(["Transactions by Account"])
    ws.append([mail_date_label, None, "to", mail_date_label])
    header = [None] * 27
    header[0] = "Date"
    header[2] = "Workstation"
    header[5] = "Operator"
    header[10] = "Class / Fee"
    header[13] = "Time"
    header[21] = "Pieces"
    header[25] = "Total Cost"
    ws.append(header)
    ws.append([None] * 15)
    current = None
    for acct, wsname, op, cls, start, pieces, cost in events:
        if acct != current:
            row = [None] * 27
            row[0] = f"{acct:04d}"
            ws.append(row)
            current = acct
        row = [None] * 27
        row[0] = mail_date_label
        row[2] = wsname
        row[5] = op
        row[10] = cls
        row[13] = start
        row[14] = start
        row[21] = pieces
        row[26] = cost
        ws.append(row)
    wb.save(path)
    wb.close()


def _seed_efd_customers(conn) -> None:
    conn.execute(
        "INSERT INTO customers (customer_number, customer_name) VALUES (3901, 'BCBS')"
    )
    for cn, name in [
        (2256, "A2810--BCBS"),
        (2171, "2280--BCBS"),
        (2211, "5600--BCBS"),
    ]:
        conn.execute(
            """
            INSERT INTO customers (customer_number, customer_name, parent_number, parent_name)
            VALUES (?, ?, 3901, 'BCBS')
            """,
            (cn, name),
        )


def _seed_postage(conn, file_date: str, account: int, mail_class: str, pieces: int, cost: float) -> None:
    conn.execute(
        "INSERT INTO postage_imports (file_name, file_date, row_count) VALUES (?, ?, 1)",
        (f"bm_{file_date}_{account}_{mail_class}.csv", file_date),
    )
    import_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        """
        INSERT INTO postage_data (
            import_id, file_date, account_code, mail_class, weight_oz, pieces, total_cost, unmatched_account
        ) VALUES (?, ?, ?, ?, 16.0, ?, ?, 0)
        """,
        (import_id, file_date, account, mail_class, pieces, cost),
    )


def test_watcher_detects_transactions_by_account():
    assert watchermod._is_transactions_by_account(
        "Transactions by Account 12022026 - 040227.2836538.xlsx"
    )
    assert not watchermod._is_transactions_by_account(
        "05.31.26_Pitney Detail Transactions.xlsx"
    )


def test_parse_and_import_transactions_by_account(monkeypatch, tmp_path):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "txn.db")
    dbmod.init_db()
    p = tmp_path / "Transactions by Account 12022026.xlsx"
    _write_txn_xlsx(
        p,
        "12/01/2026",
        [
            (2256, "MS1", "Dana", "1CA5DFlt", "15:01:12", 10, 20.0),
            (2256, "MS1", "Dana", "NOCLASS", "15:35:27", 1, 11.1),
        ],
    )
    mail_date, events = importer.parse_transactions_by_account_xlsx(str(p))
    assert mail_date == "2026-12-01"
    assert len(events) == 2
    assert events[0]["account_code"] == 2256
    assert events[0]["pieces"] == 10
    assert events[1]["mail_class"] == "NOCLASS"

    out = importer.import_transactions_by_account(str(p), dbmod.DB_PATH)
    assert out["mail_date"] == "2026-12-01"
    assert out["rows_imported"] == 2
    conn = dbmod.get_connection()
    try:
        n = conn.execute("SELECT COUNT(*) FROM account_txn_events").fetchone()[0]
        assert n == 2
    finally:
        conn.close()


def test_small_2280_five_digit_job_is_not_an_issue(monkeypatch, tmp_path):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "floor.db")
    dbmod.init_db()
    conn = dbmod.get_connection()
    try:
        _seed_efd_customers(conn)
        _seed_postage(conn, "2026-12-02", 2171, "1CA5DFlt", 13, 21.16)
        conn.commit()
        issues = dbmod.detect_daily_processing_issues(conn, "2026-12-02")
    finally:
        conn.close()
    assert issues == []


def test_noclass_on_a2810_is_issue_1clflat_with_5digit_is_not(monkeypatch, tmp_path):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "class.db")
    dbmod.init_db()
    conn = dbmod.get_connection()
    try:
        _seed_efd_customers(conn)
        _seed_postage(conn, "2026-12-02", 2256, "NOCLASS", 1, 11.1)
        _seed_postage(conn, "2026-12-02", 2211, "1CA5DFlt", 55, 150.0)
        _seed_postage(conn, "2026-12-02", 2211, "1ClFlat", 2, 4.54)
        conn.commit()
        issues = dbmod.detect_daily_processing_issues(conn, "2026-12-02")
    finally:
        conn.close()
    codes = {i["code"] for i in issues}
    assert "efd_leftover_class" in codes
    assert "efd_orphan_1clflat" not in codes
    assert any("NOCLASS" in i["message"] and "2256" in i["message"] for i in issues)


def test_transactions_required_from_dec_2(monkeypatch, tmp_path):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "req.db")
    dbmod.init_db()
    conn = dbmod.get_connection()
    try:
        r = dbmod.query_report_readiness(conn, "2026-12-02", "2026-12-02")
        before = dbmod.query_report_readiness(conn, "2026-11-25", "2026-11-25")
    finally:
        conn.close()
    assert "2026-12-02" in r["missing"]["transactions"]
    assert before["missing"]["transactions"] == []


def test_daily_generation_blocked_until_acknowledged(monkeypatch, tmp_path):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "block.db")
    dbmod.init_db()
    conn = dbmod.get_connection()
    try:
        _seed_efd_customers(conn)
        _seed_postage(conn, "2026-12-02", 2256, "NOCLASS", 1, 11.1)
        conn.commit()
        blocked, issues, _ = dbmod.daily_generation_blocked(conn, "2026-12-02")
        assert blocked is True
        assert issues
        dbmod.set_daily_review(conn, "2026-12-02", "acknowledged", issues)
        conn.commit()
        blocked2, _, _ = dbmod.daily_generation_blocked(conn, "2026-12-02")
        assert blocked2 is False
        dbmod.set_daily_review(conn, "2026-12-02", "cancelled", issues)
        conn.commit()
        blocked3, _, _ = dbmod.daily_generation_blocked(conn, "2026-12-02")
        assert blocked3 is True
    finally:
        conn.close()


def _flask_client(monkeypatch, db_path: Path):
    monkeypatch.setattr(dbmod, "DB_PATH", db_path)
    dbmod.init_db()
    monkeypatch.setattr(watchermod, "ensure_dirs", lambda: None)
    import app as appmod

    appmod = importlib.reload(appmod)
    monkeypatch.setattr(appmod, "_ensure_watcher", lambda: None)
    appmod.app.config.update(TESTING=True)
    return appmod.app.test_client()


def test_daily_review_acknowledge_creates_files(monkeypatch, tmp_path):
    import exports as exportsmod

    monkeypatch.setattr(exportsmod, "POSTAGE_REPORTS_DIR", tmp_path / "PostageReports")
    created: list[str] = []

    def _fake_save(report_date: str):
        created.append(report_date)
        return {
            "report_date": report_date,
            "saved": ["x.xlsx"],
            "failed": [],
            "skipped": [],
            "complete": True,
        }

    monkeypatch.setattr(exportsmod, "save_daily_report_set", _fake_save)
    monkeypatch.setattr(exportsmod, "daily_report_set_complete", lambda *_a, **_k: False)

    with tempfile.TemporaryDirectory() as td:
        client = _flask_client(monkeypatch, Path(td) / "api.db")
        conn = dbmod.get_connection()
        try:
            _seed_efd_customers(conn)
            _seed_postage(conn, "2026-12-02", 2256, "NOCLASS", 1, 11.1)
            conn.commit()
        finally:
            conn.close()

        r = client.post(
            "/api/reports/daily-review",
            json={"mail_date": "2026-12-02", "action": "acknowledge"},
        )
        assert r.status_code == 200
        j = r.get_json()
        assert j["action"] == "acknowledge"
        assert created == ["2026-12-02"]
        assert j["generated"]["complete"] is True


def test_daily_review_cancel_does_not_create(monkeypatch, tmp_path):
    import exports as exportsmod

    created: list[str] = []
    monkeypatch.setattr(
        exportsmod,
        "save_daily_report_set",
        lambda d: created.append(d) or {"complete": True},
    )
    with tempfile.TemporaryDirectory() as td:
        client = _flask_client(monkeypatch, Path(td) / "cancel.db")
        conn = dbmod.get_connection()
        try:
            _seed_efd_customers(conn)
            _seed_postage(conn, "2026-12-02", 2256, "NOCLASS", 1, 11.1)
            conn.commit()
        finally:
            conn.close()

        r = client.post(
            "/api/reports/daily-review",
            json={"mail_date": "2026-12-02", "action": "cancel"},
        )
        assert r.status_code == 200
        assert r.get_json()["action"] == "cancel"
        assert created == []
