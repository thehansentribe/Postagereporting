"""Destination-state burst detector for the daily parcel upload check."""

from __future__ import annotations

import tempfile
from datetime import date, timedelta
from pathlib import Path

import pytest

import db as dbmod

pytest.importorskip("flask")

EVENT_DAY = "2026-05-12"
HOME_ACCT = 2256
HOME_NAME = "A2810--BCBS"
OTHER_ACCT = 3820
OTHER_NAME = "Novant Health"


def _ts(iso_day: str, hhmm: str) -> str:
    y, m, d = iso_day.split("-")
    return f"{int(m)}/{int(d)}/{y} {hhmm}"


def _weekday_history(end_iso: str, n: int = 9) -> list[str]:
    d = date.fromisoformat(end_iso)
    out: list[str] = []
    cur = d - timedelta(days=1)
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur -= timedelta(days=1)
    return list(reversed(out))


def _add_piece(conn, import_id: int, acct: int, name: str, ts: str, state: str) -> None:
    conn.execute(
        """
        INSERT INTO billing_records (
            billing_import_id, custom_account_code, account_name, time_stamp,
            weight_oz, usps_mail_class, billing_amount, unmatched_account, hr_state
        ) VALUES (?, ?, ?, ?, 13.7, 'USPS GROUND ADVANTAGE', 5.0, 0, ?)
        """,
        (import_id, acct, name, ts, state),
    )


def _add_run(
    conn,
    import_id: int,
    acct: int,
    name: str,
    iso_day: str,
    start_hhmm: str,
    count: int,
    state: str,
) -> None:
    hh, mm = (int(x) for x in start_hhmm.split(":"))
    for i in range(count):
        t = f"{hh:02d}:{mm + i:02d}"
        _add_piece(conn, import_id, acct, name, _ts(iso_day, t), state)


def _seed_accounts(conn) -> int:
    conn.execute(
        "INSERT INTO customers (customer_number, customer_name) VALUES (3901, 'BCBS')"
    )
    conn.execute(
        """
        INSERT INTO customers (customer_number, customer_name, parent_number, parent_name)
        VALUES (?, ?, 3901, 'BCBS')
        """,
        (HOME_ACCT, HOME_NAME),
    )
    conn.execute(
        "INSERT INTO customers (customer_number, customer_name) VALUES (?, ?)",
        (OTHER_ACCT, OTHER_NAME),
    )
    conn.execute(
        "INSERT INTO billing_imports (billing_id, file_name, row_count) VALUES ('b1', 'x.csv', 0)"
    )
    return int(conn.execute("SELECT id FROM billing_imports").fetchone()[0])


def _seed_history(conn, import_id: int) -> None:
    for day in _weekday_history(EVENT_DAY):
        _add_run(conn, import_id, HOME_ACCT, HOME_NAME, day, "18:00", 4, "KS")
        _add_run(conn, import_id, OTHER_ACCT, OTHER_NAME, day, "17:00", 4, "NC")


def _seed_ready_files(conn, mail_date: str) -> None:
    conn.execute(
        "INSERT INTO postage_imports (file_name, file_date, row_count) VALUES (?, ?, 1)",
        (f"bm_{mail_date}.csv", mail_date),
    )
    conn.execute(
        "INSERT INTO ws3_mail_runs (mail_date, mail_id) VALUES (?, '')",
        (mail_date,),
    )


def test_datetime_from_billing_timestamp_24h_and_ampm():
    dt = dbmod.datetime_from_billing_timestamp("9/1/2026 20:10")
    assert dt is not None
    assert dt.hour == 20 and dt.minute == 10
    dt2 = dbmod.datetime_from_billing_timestamp("9/1/2026 8:10 PM")
    assert dt2 is not None
    assert dt2.hour == 20 and dt2.minute == 10
    assert dbmod.iso_date_from_billing_timestamp("9/1/2026 8:10 PM") == "2026-09-01"


def test_ks_cluster_in_home_account_gap_is_flagged(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "gap.db"
        monkeypatch.setattr(dbmod, "DB_PATH", p)
        dbmod.init_db()
        conn = dbmod.get_connection()
        try:
            import_id = _seed_accounts(conn)
            _seed_history(conn, import_id)
            _add_run(conn, import_id, HOME_ACCT, HOME_NAME, EVENT_DAY, "18:00", 8, "KS")
            _add_run(conn, import_id, HOME_ACCT, HOME_NAME, EVENT_DAY, "20:00", 8, "KS")
            _add_run(conn, import_id, OTHER_ACCT, OTHER_NAME, EVENT_DAY, "17:00", 8, "NC")
            _add_run(conn, import_id, OTHER_ACCT, OTHER_NAME, EVENT_DAY, "19:00", 15, "KS")
            _seed_ready_files(conn, EVENT_DAY)
            conn.commit()
            r = dbmod.query_report_readiness(conn, EVENT_DAY, EVENT_DAY)
        finally:
            conn.close()

    assert r["ready"] is True
    assert len(r["parcel_anomalies"]) == 1
    a = r["parcel_anomalies"][0]
    assert a["from_account"] == OTHER_ACCT
    assert a["likely_account"] == HOME_ACCT
    assert a["destination_state"] == "KS"
    assert a["piece_count"] == 15
    assert a["in_time_gap"] is True
    assert "3820" in a["message"]
    assert "2256" in a["message"]


def test_normal_nc_day_is_not_flagged(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "nc.db"
        monkeypatch.setattr(dbmod, "DB_PATH", p)
        dbmod.init_db()
        conn = dbmod.get_connection()
        try:
            import_id = _seed_accounts(conn)
            _seed_history(conn, import_id)
            _add_run(conn, import_id, HOME_ACCT, HOME_NAME, EVENT_DAY, "18:00", 16, "KS")
            _add_run(conn, import_id, OTHER_ACCT, OTHER_NAME, EVENT_DAY, "17:00", 16, "NC")
            conn.commit()
            hits = dbmod.detect_parcel_account_anomalies(conn, EVENT_DAY, EVENT_DAY)
        finally:
            conn.close()

    assert hits == []


def test_infrequent_ks_mailer_in_gap_is_not_flagged(monkeypatch):
    """A first-time/rare KS job during a BCBS gap is not treated as a mix-up."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "rare.db"
        monkeypatch.setattr(dbmod, "DB_PATH", p)
        dbmod.init_db()
        conn = dbmod.get_connection()
        try:
            import_id = _seed_accounts(conn)
            _seed_history(conn, import_id)
            conn.execute(
                "INSERT INTO customers (customer_number, customer_name) VALUES (8023, 'Lawrence Public Schools')"
            )
            _add_run(conn, import_id, HOME_ACCT, HOME_NAME, EVENT_DAY, "18:00", 8, "KS")
            _add_run(conn, import_id, HOME_ACCT, HOME_NAME, EVENT_DAY, "20:00", 8, "KS")
            _add_run(
                conn, import_id, 8023, "Lawrence Public Schools", EVENT_DAY, "19:00", 20, "KS"
            )
            conn.commit()
            hits = dbmod.detect_parcel_account_anomalies(conn, EVENT_DAY, EVENT_DAY)
        finally:
            conn.close()

    assert hits == []


def test_concurrent_home_run_is_not_a_gap(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "overlap.db"
        monkeypatch.setattr(dbmod, "DB_PATH", p)
        dbmod.init_db()
        conn = dbmod.get_connection()
        try:
            import_id = _seed_accounts(conn)
            _seed_history(conn, import_id)
            _add_run(conn, import_id, HOME_ACCT, HOME_NAME, EVENT_DAY, "19:00", 16, "KS")
            _add_run(conn, import_id, OTHER_ACCT, OTHER_NAME, EVENT_DAY, "19:00", 15, "KS")
            conn.commit()
            hits = dbmod.detect_parcel_account_anomalies(conn, EVENT_DAY, EVENT_DAY)
        finally:
            conn.close()

    assert hits == []
