"""SQLite database: init, connection helpers, and reporting queries."""

from __future__ import annotations

import csv
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from allocations import allocate_integer_proportional

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "postage.db"
PARCEL_SUMMARY_RATES_CSV = ROOT / "parcel summary.csv"
HEAVY_PARCEL_RATES_CSV = ROOT / "heavy_parcel_rates.csv"

# Default 2026 flat retail (single piece) rates by weight tier (oz).
DEFAULT_FLATS_RETAIL_RATES: list[dict[str, float]] = [
    {"weight_not_over_oz": 1.0, "rate_retail": 1.63},
    {"weight_not_over_oz": 2.0, "rate_retail": 1.90},
    {"weight_not_over_oz": 3.0, "rate_retail": 2.17},
    {"weight_not_over_oz": 4.0, "rate_retail": 2.44},
    {"weight_not_over_oz": 5.0, "rate_retail": 2.72},
    {"weight_not_over_oz": 6.0, "rate_retail": 3.00},
    {"weight_not_over_oz": 7.0, "rate_retail": 3.28},
    {"weight_not_over_oz": 8.0, "rate_retail": 3.56},
    {"weight_not_over_oz": 9.0, "rate_retail": 3.84},
    {"weight_not_over_oz": 10.0, "rate_retail": 4.14},
    {"weight_not_over_oz": 11.0, "rate_retail": 4.44},
    {"weight_not_over_oz": 12.0, "rate_retail": 4.74},
    {"weight_not_over_oz": 13.0, "rate_retail": 5.04},
]

# Flats first-class mail classes (invoice + dashboard). Any postage_data row with weight > 13 oz
# (all mail classes, including BM imports) is excluded from query_postage totals and merged into
# parcel reporting at DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ.
POSTAGE_INVOICE_FLAT_MAIL_CLASSES: tuple[str, ...] = (
    "1CA5DFlt",
    "1ClFlat",
    "1CSPiece",
    "1CNAPres",
    "1CAAADCL",
    "1CMAADCL",
    "1stClNMLtr",
)

POSTAGE_INVOICE_FLAT_MAIL_SQL_IN = (
    "(" + ",".join(f"'{c}'" for c in POSTAGE_INVOICE_FLAT_MAIL_CLASSES) + ")"
)

# Only this flat class uses EFD (discounted) pricing on the postage invoice; all other
# POSTAGE_INVOICE_FLAT_MAIL_CLASSES are billed at full retail in the IMB-reject column (1–13 oz).
INVOICE_EFD_FLAT_MAIL_CLASS = "1CA5DFlt"

# KC presort spec: do not shift these "non-class" metered items into parcels, even if >13 oz.
KC_PRESORT_METERED_MAIL_CLASSES_UPPER: tuple[str, ...] = ("NOCLASS", "OTHERCLS")

# WS3 flats profit: rows with this rate_type use USPS cost as sell-to (pass-through, no margin).
WS3_FLATS_SINGLE_PIECE_RATE_TYPE = "Single Piece"

# WS3 flats have no per-piece weight; the sell price is anchored to this
# flat_rate_costs retail tier (1 oz) as of each run's mail date.
WS3_FLATS_RETAIL_WEIGHT_OZ = 1

# Profit report / API: max distinct customer numbers in ``profit_accounts`` (CSV or JSON array).
MAX_PROFIT_ACCOUNT_IDS = 2000

# Postage-derived parcel pricing uses this USPS zone when postage_data has no zone (BM / Pitney).
DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ = 2
# Back-compat alias (older name).
DEFAULT_PARCEL_ZONE_FOR_POSTAGE_FLAT_OVER_13 = DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ

# mtime -> rates map; invalidated when CSV changes on disk
_parcel_summary_rates_cache: tuple[float, dict[tuple[int, int], tuple[float, float]]] | None = None
_heavy_parcel_rates_cache: tuple[float, dict[tuple[int, int], tuple[float, float]]] | None = None

# Daily upload check: flag a destination-state burst on an account that
# historically almost never mails that state, especially when it sits in a
# timestamp hole of another account that does. Does not auto-move pieces.
PARCEL_ANOMALY_HISTORY_DAYS = 14
PARCEL_ANOMALY_MIN_HIST_TOTAL = 10
PARCEL_ANOMALY_MIN_CLUSTER = 15
PARCEL_ANOMALY_STRONG_CLUSTER = 20
PARCEL_ANOMALY_CLUSTER_GAP = timedelta(minutes=8)
PARCEL_ANOMALY_HOLE_MARGIN = timedelta(minutes=90)
PARCEL_ANOMALY_MAX_HIST_MEAN = 2.0
PARCEL_ANOMALY_MAX_HIST_SHARE = 0.10
PARCEL_ANOMALY_HOME_MIN_SHARE = 0.35
PARCEL_ANOMALY_HOME_MIN_MEAN = 5.0
PARCEL_ANOMALY_HOME_MIN_COUNT = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    customer_number  INTEGER PRIMARY KEY,
    customer_name    TEXT    NOT NULL,
    parent_number    INTEGER,
    parent_name      TEXT,
    FOREIGN KEY (parent_number) REFERENCES customers(customer_number)
);
CREATE INDEX IF NOT EXISTS idx_customers_parent ON customers(parent_number);

CREATE TABLE IF NOT EXISTS postage_imports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name    TEXT    NOT NULL UNIQUE,
    file_date    TEXT    NOT NULL,
    imported_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    row_count    INTEGER
);

CREATE TABLE IF NOT EXISTS postage_data (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id          INTEGER NOT NULL,
    file_date          TEXT    NOT NULL,
    account_code       INTEGER NOT NULL,
    mail_class         TEXT    NOT NULL,
    weight_oz          REAL    NOT NULL,
    pieces             INTEGER NOT NULL,
    total_cost         REAL    NOT NULL,
    unmatched_account  INTEGER DEFAULT 0,
    FOREIGN KEY (import_id) REFERENCES postage_imports(id) ON DELETE CASCADE,
    UNIQUE (import_id, account_code, mail_class, weight_oz)
);
CREATE INDEX IF NOT EXISTS idx_postage_date    ON postage_data(file_date);
CREATE INDEX IF NOT EXISTS idx_postage_account ON postage_data(account_code);
CREATE INDEX IF NOT EXISTS idx_postage_import  ON postage_data(import_id);
CREATE INDEX IF NOT EXISTS idx_postage_class   ON postage_data(mail_class);

-- Postage-side presort rejects (e.g. BM/DM uplift artifacts).
CREATE TABLE IF NOT EXISTS postage_presort_rejects (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    file_date    TEXT    NOT NULL,
    account_code INTEGER NOT NULL,
    reject_count INTEGER NOT NULL,
    source       TEXT    NOT NULL,
    import_id    INTEGER,
    FOREIGN KEY (import_id) REFERENCES postage_imports(id) ON DELETE SET NULL,
    UNIQUE (file_date, account_code, source)
);
CREATE INDEX IF NOT EXISTS idx_postage_presort_rejects_date ON postage_presort_rejects(file_date);
CREATE INDEX IF NOT EXISTS idx_postage_presort_rejects_account ON postage_presort_rejects(account_code);

CREATE TABLE IF NOT EXISTS postage_edits (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    file_date         TEXT    NOT NULL,
    from_account_code INTEGER NOT NULL,
    to_account_code   INTEGER NOT NULL,
    mail_class        TEXT    NOT NULL,
    reason            TEXT,
    merged_rows       INTEGER DEFAULT 0,
    updated_rows      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_postage_edits_date ON postage_edits(file_date);
CREATE INDEX IF NOT EXISTS idx_postage_edits_from ON postage_edits(from_account_code);
CREATE INDEX IF NOT EXISTS idx_postage_edits_to   ON postage_edits(to_account_code);

CREATE TABLE IF NOT EXISTS postage_edit_lines (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    edit_id           INTEGER NOT NULL,
    source_postage_id INTEGER NOT NULL,
    dest_postage_id   INTEGER,
    action            TEXT    NOT NULL, -- updated | merged
    weight_oz         REAL    NOT NULL,
    old_account_code  INTEGER NOT NULL,
    new_account_code  INTEGER NOT NULL,
    old_pieces        INTEGER NOT NULL,
    new_pieces        INTEGER NOT NULL,
    old_total_cost    REAL    NOT NULL,
    new_total_cost    REAL    NOT NULL,
    FOREIGN KEY (edit_id) REFERENCES postage_edits(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_postage_edit_lines_edit ON postage_edit_lines(edit_id);

CREATE TABLE IF NOT EXISTS billing_edits (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    bill_date         TEXT    NOT NULL,
    from_account_code INTEGER NOT NULL,
    to_account_code   INTEGER NOT NULL,
    mail_class        TEXT    NOT NULL,
    zone              TEXT    NOT NULL,
    reason            TEXT,
    updated_rows      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_billing_edits_date ON billing_edits(bill_date);
CREATE INDEX IF NOT EXISTS idx_billing_edits_from ON billing_edits(from_account_code);
CREATE INDEX IF NOT EXISTS idx_billing_edits_to   ON billing_edits(to_account_code);

CREATE TABLE IF NOT EXISTS billing_edit_lines (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    edit_id            INTEGER NOT NULL,
    source_billing_id  INTEGER NOT NULL,
    lb_bucket          INTEGER NOT NULL,
    weight_oz          REAL    NOT NULL,
    old_account_code   INTEGER NOT NULL,
    new_account_code   INTEGER NOT NULL,
    old_billing_amount REAL,
    new_billing_amount REAL,
    FOREIGN KEY (edit_id) REFERENCES billing_edits(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_billing_edit_lines_edit ON billing_edit_lines(edit_id);

CREATE TABLE IF NOT EXISTS flat_rate_costs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    weight_not_over_oz   REAL    NOT NULL,
    rate_5digit          REAL,
    rate_3digit          REAL,
    rate_aadc            REAL,
    rate_mixed_adc       REAL,
    rate_machinable_pres REAL,
    rate_retail          REAL,
    effective_date       TEXT,
    notes                TEXT,
    UNIQUE (weight_not_over_oz, effective_date)
);

CREATE TABLE IF NOT EXISTS parcel_costs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    service_type         TEXT    NOT NULL,
    weight_min_oz        REAL    NOT NULL,
    weight_max_oz        REAL    NOT NULL,
    zone                 TEXT,
    rate                 REAL,
    effective_date       TEXT,
    notes                TEXT,
    UNIQUE (service_type, weight_min_oz, weight_max_oz, zone)
);
CREATE INDEX IF NOT EXISTS idx_parcel_costs_lookup
    ON parcel_costs(service_type, weight_min_oz, weight_max_oz, zone);

CREATE TABLE IF NOT EXISTS app_settings (
    key         TEXT PRIMARY KEY NOT NULL,
    value_real  REAL
);

CREATE TABLE IF NOT EXISTS closed_dates (
    closed_date TEXT PRIMARY KEY NOT NULL,
    reason      TEXT
);

CREATE TABLE IF NOT EXISTS ws3_off_dates (
    mail_date TEXT PRIMARY KEY NOT NULL,
    reason    TEXT
);

CREATE TABLE IF NOT EXISTS account_txn_imports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name   TEXT    NOT NULL UNIQUE,
    mail_date   TEXT    NOT NULL,
    imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    row_count   INTEGER
);

CREATE TABLE IF NOT EXISTS account_txn_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id     INTEGER NOT NULL REFERENCES account_txn_imports(id) ON DELETE CASCADE,
    mail_date     TEXT    NOT NULL,
    account_code  INTEGER,
    workstation   TEXT,
    operator      TEXT,
    mail_class    TEXT,
    time_start    TEXT,
    time_end      TEXT,
    pieces        INTEGER NOT NULL,
    total_cost    REAL,
    source_row    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_account_txn_events_date ON account_txn_events(mail_date);
CREATE INDEX IF NOT EXISTS idx_account_txn_events_account ON account_txn_events(account_code);

CREATE TABLE IF NOT EXISTS daily_review (
    mail_date  TEXT PRIMARY KEY NOT NULL,
    status     TEXT NOT NULL,
    issues_json TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    note       TEXT
);

CREATE TABLE IF NOT EXISTS billing_imports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    billing_id  TEXT    NOT NULL UNIQUE,
    file_name   TEXT    NOT NULL,
    imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    row_count   INTEGER
);

CREATE TABLE IF NOT EXISTS billing_records (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    billing_import_id           INTEGER NOT NULL,
    custom_account_code         INTEGER,
    account_name                TEXT,
    piece_id                    TEXT,
    machine_serial              TEXT,
    time_stamp                  TEXT,
    weight_oz                   REAL,
    handling_type               TEXT,
    usps_mail_class             TEXT,
    usps_mail_prep_type         TEXT,
    routing_category            TEXT,
    routing_string              TEXT,
    bundle_qualification        TEXT,
    bundle_zip                  TEXT,
    account_id                  TEXT,
    customer_barcode_symbology  TEXT,
    customer_barcode            TEXT,
    department_id               TEXT,
    department_name             TEXT,
    manifest_id                 TEXT,
    piece_postage               REAL,
    lbs_postage                 REAL,
    final_postage               REAL,
    fully_paid_postage          REAL,
    billing_amount              REAL,
    imb_tracking_code           TEXT,
    sack_level                  TEXT,
    sack_zip                    TEXT,
    destination_entry_level     TEXT,
    zone                        TEXT,
    irregular                   TEXT,
    custom1                     TEXT,
    custom2                     TEXT,
    driver_route                TEXT,
    adc                         TEXT,
    schemed_3d                  TEXT,
    schemed_5d                  TEXT,
    manifest_date               TEXT,
    length_in                   REAL,
    width_in                    REAL,
    height_in                   REAL,
    girth_in                    REAL,
    is_flat_rate_conversion     TEXT,
    nonrectangular              TEXT,
    sub_type                    TEXT,
    ocr                         TEXT,
    bmc                         TEXT,
    asf                         TEXT,
    scf                         TEXT,
    master_mail_class           TEXT,
    ezconfirm_pic               TEXT,
    ezconfirm_processing_type   TEXT,
    ezconfirm_name              TEXT,
    ezconfirm_company           TEXT,
    ezconfirm_address1          TEXT,
    ezconfirm_address2          TEXT,
    ezconfirm_city              TEXT,
    ezconfirm_state             TEXT,
    ezconfirm_zip               TEXT,
    ezconfirm_zip4              TEXT,
    ezconfirm_record_case_number TEXT,
    ezconfirm_is_uploaded       TEXT,
    wabcr_symbology1            TEXT,
    wabcr_data1                 TEXT,
    wabcr_symbology2            TEXT,
    wabcr_data2                 TEXT,
    wabcr_symbology3            TEXT,
    wabcr_data3                 TEXT,
    wabcr_symbology4            TEXT,
    wabcr_data4                 TEXT,
    wabcr_symbology5            TEXT,
    wabcr_data5                 TEXT,
    job_name                    TEXT,
    billing_id_ref              TEXT,
    permit_origin               TEXT,
    permit_number               TEXT,
    permit_name                 TEXT,
    ezconfirm_special_services  TEXT,
    mail_piece_tag_data         TEXT,
    is_open_and_distribute      TEXT,
    payment_method              TEXT,
    premeter_qual_level         TEXT,
    key_line                    TEXT,
    impb                        TEXT,
    impb_normalized             TEXT,
    efn                         TEXT,
    surcharge_postage           REAL,
    fss                         TEXT,
    tub_number                  TEXT,
    postal_discounts            REAL,
    hr_address                  TEXT,
    hr_city                     TEXT,
    hr_state                    TEXT,
    hr_zip                      TEXT,
    label_list_installer_version TEXT,
    is_move                     TEXT,
    is_catalog                  TEXT,
    unmatched_account           INTEGER DEFAULT 0,
    FOREIGN KEY (billing_import_id) REFERENCES billing_imports(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_billing_import    ON billing_records(billing_import_id);
CREATE INDEX IF NOT EXISTS idx_billing_account   ON billing_records(custom_account_code);
CREATE INDEX IF NOT EXISTS idx_billing_timestamp ON billing_records(time_stamp);
CREATE INDEX IF NOT EXISTS idx_billing_zone      ON billing_records(zone);
CREATE INDEX IF NOT EXISTS idx_billing_class     ON billing_records(usps_mail_class);

CREATE TABLE IF NOT EXISTS ws3_netsort_customers (
    customer_code TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ws3_mail_runs (
    run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    mail_date    TEXT NOT NULL,
    mail_id      TEXT NOT NULL DEFAULT '',
    run_datetime TEXT,
    source_file_name TEXT,
    UNIQUE (mail_date, mail_id)
);

CREATE TABLE IF NOT EXISTS ws3_profiles (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_name            TEXT NOT NULL UNIQUE,
    parent_customer_number  INTEGER REFERENCES customers (customer_number),
    reject_fee              REAL
);

CREATE TABLE IF NOT EXISTS ws3_mail_detail (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id           INTEGER NOT NULL REFERENCES ws3_mail_runs (run_id) ON DELETE CASCADE,
    profile_id       INTEGER NOT NULL REFERENCES ws3_profiles (id),
    customer_code    TEXT NOT NULL REFERENCES ws3_netsort_customers (customer_code),
    rate_type        TEXT NOT NULL,
    postage_claimed  REAL,
    postage_applied  REAL,
    num_pieces       INTEGER,
    pcs_accepted     INTEGER,
    pcs_rejected     INTEGER,
    cost_per_piece   REAL,
    usps_cost_per_piece REAL
);
CREATE INDEX IF NOT EXISTS idx_ws3_detail_run ON ws3_mail_detail (run_id);
CREATE INDEX IF NOT EXISTS idx_ws3_detail_profile ON ws3_mail_detail (profile_id);

CREATE TABLE IF NOT EXISTS ws3_imports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name    TEXT NOT NULL,
    mail_date    TEXT NOT NULL,
    run_id       INTEGER NOT NULL REFERENCES ws3_mail_runs (run_id) ON DELETE CASCADE,
    row_count    INTEGER,
    imported_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_ws3_imports_file_name ON ws3_imports(file_name);

CREATE TABLE IF NOT EXISTS ws3_parent_daily_rejects (
    mail_date                TEXT    NOT NULL,
    parent_customer_number   INTEGER NOT NULL REFERENCES customers (customer_number),
    reject_count             INTEGER NOT NULL,
    updated_at               TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (mail_date, parent_customer_number)
);
CREATE INDEX IF NOT EXISTS idx_ws3_rejects_date ON ws3_parent_daily_rejects (mail_date);

-- Retail rate reference tables (full replace imports via watcher + importer).
CREATE TABLE IF NOT EXISTS priority_mail_retail (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    effective_date   TEXT,
    source_file_name TEXT,
    imported_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    row_type         TEXT    NOT NULL, -- matrix | flat_rate_item | fee | note
    label            TEXT,
    zone             INTEGER,
    weight_unit      TEXT, -- lb
    weight_max       REAL,
    price            REAL,
    sort_group       INTEGER,
    sort_order       INTEGER
);
CREATE INDEX IF NOT EXISTS idx_priority_mail_retail_lookup
    ON priority_mail_retail(row_type, zone, weight_unit, weight_max);
CREATE INDEX IF NOT EXISTS idx_priority_mail_retail_effective_date
    ON priority_mail_retail(effective_date);

CREATE TABLE IF NOT EXISTS ground_advantage_retail (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    effective_date   TEXT,
    source_file_name TEXT,
    imported_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    row_type         TEXT    NOT NULL, -- matrix | fee | note
    label            TEXT,
    zone             INTEGER,
    weight_unit      TEXT, -- oz | lb
    weight_max       REAL,
    price            REAL,
    sort_group       INTEGER,
    sort_order       INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ground_advantage_retail_lookup
    ON ground_advantage_retail(row_type, zone, weight_unit, weight_max);
CREATE INDEX IF NOT EXISTS idx_ground_advantage_retail_effective_date
    ON ground_advantage_retail(effective_date);

CREATE TABLE IF NOT EXISTS pitney_imports (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name      TEXT NOT NULL,
    imported_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    row_count      INTEGER,
    inserted_count INTEGER,
    skipped_count  INTEGER
);

CREATE TABLE IF NOT EXISTS pitney_transactions (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id            INTEGER REFERENCES pitney_imports(id) ON DELETE SET NULL,
    -- transactionId is shared by a print and its later refund/adjustment, and a
    -- refund is re-listed at each lifecycle stage (REQUESTED/ACCEPTED/DENIED),
    -- so the dedup identity is (id, type, datetime).
    transaction_id       TEXT NOT NULL,
    transaction_type     TEXT NOT NULL, -- Postage Print / Postage Refund / Postage Adjustment (...) / Postage Fund
    transaction_date     TEXT,          -- ISO date derived from transactionDateTime
    transaction_datetime TEXT NOT NULL DEFAULT '',
    amount               REAL,
    tracking_number      TEXT,          -- raw value minus leading backtick
    tracking_normalized  TEXT,          -- join key vs billing_records.impb_normalized
    service              TEXT,
    zone                 TEXT,
    weight_oz            REAL,
    status               TEXT,          -- refunds count only at status ACCEPTED
    postage_balance      REAL,
    UNIQUE (transaction_id, transaction_type, transaction_datetime)
);
CREATE INDEX IF NOT EXISTS idx_pitney_tx_date     ON pitney_transactions(transaction_date);
CREATE INDEX IF NOT EXISTS idx_pitney_tx_tracking ON pitney_transactions(tracking_normalized);
CREATE INDEX IF NOT EXISTS idx_pitney_tx_type     ON pitney_transactions(transaction_type);
"""

SCHEDULER_SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    name                        TEXT    NOT NULL,
    description                 TEXT,
    enabled                     INTEGER NOT NULL DEFAULT 1,
    schedule_type               TEXT    NOT NULL,
    scheduled_time              TEXT,
    days_of_week_csv            TEXT,
    day_of_month                INTEGER,
    one_time_at                 TEXT,
    effective_start_date        TEXT,
    effective_end_date          TEXT,
    subject_template            TEXT    NOT NULL,
    body_template               TEXT    NOT NULL,
    data_readiness_mode         TEXT    NOT NULL DEFAULT 'all_required',
    stale_file_threshold_minutes INTEGER,
    expiration_hours            INTEGER,
    send_failure_notification   INTEGER NOT NULL DEFAULT 0,
    retry_count                 INTEGER NOT NULL DEFAULT 0,
    retry_delay_seconds         INTEGER NOT NULL DEFAULT 60,
    attachment_folder           TEXT,
    post_send_action            TEXT    NOT NULL DEFAULT 'archive',
    archive_subdir              TEXT    NOT NULL DEFAULT 'Sent',
    archived                    INTEGER NOT NULL DEFAULT 0,
    created_at                  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at                  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_enabled ON scheduled_jobs(enabled);

CREATE TABLE IF NOT EXISTS job_required_files (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL,
    file_path_pattern TEXT   NOT NULL,
    sort_order       INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (job_id) REFERENCES scheduled_jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_job_required_files_job ON job_required_files(job_id);

CREATE TABLE IF NOT EXISTS job_attachments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL,
    file_path_pattern TEXT   NOT NULL,
    sort_order       INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (job_id) REFERENCES scheduled_jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_job_attachments_job ON job_attachments(job_id);

CREATE TABLE IF NOT EXISTS job_recipients (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER NOT NULL,
    email_address TEXT    NOT NULL,
    FOREIGN KEY (job_id) REFERENCES scheduled_jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_job_recipients_job ON job_recipients(job_id);

CREATE TABLE IF NOT EXISTS recipient_groups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_name TEXT    NOT NULL UNIQUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS recipient_group_members (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id      INTEGER NOT NULL,
    email_address TEXT    NOT NULL,
    FOREIGN KEY (group_id) REFERENCES recipient_groups(id) ON DELETE CASCADE,
    UNIQUE (group_id, email_address)
);
CREATE INDEX IF NOT EXISTS idx_recipient_group_members_group ON recipient_group_members(group_id);

CREATE TABLE IF NOT EXISTS job_recipient_groups (
    job_id   INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    PRIMARY KEY (job_id, group_id),
    FOREIGN KEY (job_id) REFERENCES scheduled_jobs(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES recipient_groups(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS execution_log (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    logged_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    job_id             INTEGER,
    job_name           TEXT,
    status             TEXT    NOT NULL,
    base_name          TEXT,
    recipient_count    INTEGER,
    resolved_recipients TEXT,
    resolved_files     TEXT,
    error_message      TEXT,
    details_json       TEXT,
    FOREIGN KEY (job_id) REFERENCES scheduled_jobs(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_execution_log_logged_at ON execution_log(logged_at);
CREATE INDEX IF NOT EXISTS idx_execution_log_job ON execution_log(job_id);
CREATE INDEX IF NOT EXISTS idx_execution_log_status ON execution_log(status);

CREATE TABLE IF NOT EXISTS job_fire_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     INTEGER NOT NULL,
    fire_date  TEXT    NOT NULL,
    base_name  TEXT,
    status     TEXT    NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (job_id) REFERENCES scheduled_jobs(id) ON DELETE CASCADE,
    UNIQUE (job_id, fire_date)
);
CREATE INDEX IF NOT EXISTS idx_job_fire_history_job ON job_fire_history(job_id);

CREATE TABLE IF NOT EXISTS scheduler_lock (
    lock_name  TEXT PRIMARY KEY NOT NULL,
    locked_at  TIMESTAMP,
    locked_by  TEXT
);
"""


# Sentinel mail_class for WS3 presort reject totals on the postage dashboard.
WS3_REJECT_MAIL_CLASS = "Presort rejects"
WS3_REJECT_ALLOCATED_MAIL_CLASS = "Rejects"

# Invoice / billing: per-piece charge for WS3 presort rejects (editable on System page).
PRESORT_REJECT_UNIT_COST_KEY = "presort_reject_unit_cost"
DEFAULT_PRESORT_REJECT_UNIT_COST = 0.66
FLAT_RATE_BASELINE_DATE = "1900-01-01"

# Two-layer pricing terms (supplier -> EFD -> end customer), stored with
# effective dates in `pricing_terms` and editable on the System page.
# These defaults seed the baseline revision and back missing tables.
DEFAULT_PRICING_TERMS: dict[str, float] = {
    "flats_customer_discount": 0.10,   # off retail, EFD -> end customer (flats)
    "flats_efd_discount": 0.23,        # off retail, supplier -> EFD (flats)
    "parcel_customer_discount": 0.25,  # off retail, EFD -> end customer (parcels)
    "parcel_fee_per_piece": 1.25,      # supplier per-package fee charged to EFD
}
PRICING_TERMS_FIELDS: tuple[str, ...] = tuple(DEFAULT_PRICING_TERMS)

# Scheduled report email system settings (Report Settings page).
SETTING_EMAIL_ROOT_PATH = "emailRootPath"
SETTING_REPORT_SOURCE_PATH = "reportSourcePath"
SETTING_POLLING_INTERVAL_SECONDS = "pollingIntervalSeconds"
SETTING_LOG_RETENTION_DAYS = "logRetentionDays"
SETTING_DEFAULT_EXPIRATION_HOURS = "defaultExpirationHours"
SETTING_ADMIN_NOTIFICATION_EMAIL = "adminNotificationEmail"
SETTING_TIMEZONE = "timezone"

DEFAULT_EMAIL_ROOT_PATH = "c:\\email\\"
DEFAULT_REPORT_SOURCE_PATH = ""
DEFAULT_POLLING_INTERVAL_SECONDS = 60
DEFAULT_LOG_RETENTION_DAYS = 90
DEFAULT_DEFAULT_EXPIRATION_HOURS = 4
DEFAULT_ADMIN_NOTIFICATION_EMAIL = ""
DEFAULT_TIMEZONE = "America/Chicago"

SCHEDULER_SETTING_DEFAULTS: dict[str, tuple[str, Any]] = {
    SETTING_EMAIL_ROOT_PATH: ("text", DEFAULT_EMAIL_ROOT_PATH),
    SETTING_REPORT_SOURCE_PATH: ("text", DEFAULT_REPORT_SOURCE_PATH),
    SETTING_POLLING_INTERVAL_SECONDS: ("int", DEFAULT_POLLING_INTERVAL_SECONDS),
    SETTING_LOG_RETENTION_DAYS: ("int", DEFAULT_LOG_RETENTION_DAYS),
    SETTING_DEFAULT_EXPIRATION_HOURS: ("int", DEFAULT_DEFAULT_EXPIRATION_HOURS),
    SETTING_ADMIN_NOTIFICATION_EMAIL: ("text", DEFAULT_ADMIN_NOTIFICATION_EMAIL),
    SETTING_TIMEZONE: ("text", DEFAULT_TIMEZONE),
}


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    _migrate_flat_rate_costs_effective_date(conn)
    _migrate_scheduled_jobs_folder_columns(conn)
    _migrate_ws3_imports_drop_filename_unique(conn)
    _migrate_billing_records_impb_normalized(conn)
    _migrate_pitney_transactions_dedup_key(conn)
    _ensure_app_settings(conn)
    _ensure_pricing_terms(conn)
    _ensure_closed_dates(conn)
    _ensure_ws3_off_dates(conn)
    _ensure_account_txn_tables(conn)
    return conn


def _flat_rate_costs_has_dated_unique(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='flat_rate_costs'"
    ).fetchone()
    if row is None or row[0] is None:
        return False
    ddl = str(row[0])
    return "UNIQUE (weight_not_over_oz, effective_date)" in ddl


def _migrate_flat_rate_costs_effective_date(conn: sqlite3.Connection) -> None:
    """Allow multiple dated flat-rate revisions (Notice 123 rate cases)."""
    if _flat_rate_costs_has_dated_unique(conn):
        return
    conn.execute(
        """
        CREATE TABLE flat_rate_costs_new (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            weight_not_over_oz   REAL    NOT NULL,
            rate_5digit          REAL,
            rate_3digit          REAL,
            rate_aadc            REAL,
            rate_mixed_adc       REAL,
            rate_machinable_pres REAL,
            rate_retail          REAL,
            effective_date       TEXT,
            notes                TEXT,
            UNIQUE (weight_not_over_oz, effective_date)
        )
        """
    )
    conn.execute(
        """
        INSERT INTO flat_rate_costs_new (
            id, weight_not_over_oz, rate_5digit, rate_3digit, rate_aadc,
            rate_mixed_adc, rate_machinable_pres, rate_retail, effective_date, notes
        )
        SELECT
            id, weight_not_over_oz, rate_5digit, rate_3digit, rate_aadc,
            rate_mixed_adc, rate_machinable_pres, rate_retail, effective_date, notes
        FROM flat_rate_costs
        """
    )
    conn.execute("DROP TABLE flat_rate_costs")
    conn.execute("ALTER TABLE flat_rate_costs_new RENAME TO flat_rate_costs")
    conn.execute(
        """
        UPDATE flat_rate_costs
        SET effective_date = ?
        WHERE effective_date IS NULL
        """,
        (FLAT_RATE_BASELINE_DATE,),
    )


def _migrate_ws3_profiles_reject_fee(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ALTER TABLE ws3_profiles ADD COLUMN reject_fee REAL")
    except sqlite3.OperationalError:
        pass


def _migrate_ws3_mail_detail_usps_cost_per_piece(conn: sqlite3.Connection) -> None:
    """
    One-time migration for WS3 profit report.

    Adds `ws3_mail_detail.usps_cost_per_piece` and backfills it from:
      postage_claimed / num_pieces
    """
    try:
        conn.execute(
            "ALTER TABLE ws3_mail_detail ADD COLUMN usps_cost_per_piece REAL"
        )
    except sqlite3.OperationalError:
        # Column already exists (or table missing during early init)
        return
    conn.execute(
        """
        UPDATE ws3_mail_detail
        SET usps_cost_per_piece = ROUND(CAST(postage_claimed AS REAL) / num_pieces, 4)
        WHERE num_pieces IS NOT NULL
          AND num_pieces > 0
          AND postage_claimed IS NOT NULL
        """
    )


_IMPB_FNC1_SEPARATOR = "<FNC1>"


def normalize_billing_impb(raw: Any) -> str | None:
    """
    Tracking number from a billing IMPB barcode string.

    Billing exports store IMPB as '<routing-zip><FNC1><tracking-number>'
    (e.g. '42094538<FNC1>9434640109627018251640'); carrier ledgers carry only
    the tracking number, so the join key is everything after the separator.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    idx = s.find(_IMPB_FNC1_SEPARATOR)
    if idx >= 0:
        s = s[idx + len(_IMPB_FNC1_SEPARATOR):].strip()
    return s or None


def normalize_pitney_tracking(raw: Any) -> str | None:
    """Pitney transaction exports prefix tracking numbers with a backtick."""
    if raw is None:
        return None
    s = str(raw).strip().lstrip("`").strip()
    return s or None


def _migrate_billing_records_impb_normalized(conn: sqlite3.Connection) -> None:
    """
    Adds `billing_records.impb_normalized` (tracking number without the
    routing-zip '<FNC1>' prefix) and backfills it, for joins against
    per-tracking carrier ledgers such as Pitney Detail Transactions.
    """
    try:
        conn.execute("ALTER TABLE billing_records ADD COLUMN impb_normalized TEXT")
        column_added = True
    except sqlite3.OperationalError:
        # Column already exists (or table missing during early init)
        column_added = False
    if column_added:
        conn.execute(
            """
            UPDATE billing_records
            SET impb_normalized = CASE
                WHEN instr(impb, '<FNC1>') > 0
                    THEN NULLIF(trim(substr(impb, instr(impb, '<FNC1>') + 6)), '')
                ELSE NULLIF(trim(impb), '')
            END
            WHERE impb IS NOT NULL
            """
        )
    # The index lives here (not in SCHEMA) so pre-column databases don't hit
    # "no such column" during init_db's executescript before this migration runs.
    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_billing_impb_norm ON billing_records(impb_normalized)"
        )
    except sqlite3.OperationalError:
        pass


def _migrate_pitney_transactions_dedup_key(conn: sqlite3.Connection) -> None:
    """
    Rebuild pitney_transactions with the (transaction_id, transaction_type,
    transaction_datetime) identity. The original single-column UNIQUE dropped
    prints/refunds that share a transactionId with their adjustment rows.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='pitney_transactions'"
    ).fetchone()
    if row is None or row[0] is None:
        return
    if "UNIQUE (transaction_id, transaction_type, transaction_datetime)" in str(row[0]):
        # Clean up a leftover rename target from an interrupted earlier run.
        conn.execute("DROP TABLE IF EXISTS pitney_transactions_old")
        conn.commit()
        return
    conn.execute("DROP TABLE IF EXISTS pitney_transactions_old")
    conn.execute("ALTER TABLE pitney_transactions RENAME TO pitney_transactions_old")
    conn.execute(
        """
        CREATE TABLE pitney_transactions (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            import_id            INTEGER REFERENCES pitney_imports(id) ON DELETE SET NULL,
            transaction_id       TEXT NOT NULL,
            transaction_type     TEXT NOT NULL,
            transaction_date     TEXT,
            transaction_datetime TEXT NOT NULL DEFAULT '',
            amount               REAL,
            tracking_number      TEXT,
            tracking_normalized  TEXT,
            service              TEXT,
            zone                 TEXT,
            weight_oz            REAL,
            status               TEXT,
            postage_balance      REAL,
            UNIQUE (transaction_id, transaction_type, transaction_datetime)
        )
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO pitney_transactions (
            id, import_id, transaction_id, transaction_type, transaction_date,
            transaction_datetime, amount, tracking_number, tracking_normalized,
            service, zone, weight_oz, status, postage_balance
        )
        SELECT id, import_id, transaction_id, transaction_type, transaction_date,
               COALESCE(transaction_datetime, ''), amount, tracking_number,
               tracking_normalized, service, zone, weight_oz, status, postage_balance
        FROM pitney_transactions_old
        """
    )
    conn.execute("DROP TABLE pitney_transactions_old")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pitney_tx_date ON pitney_transactions(transaction_date)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pitney_tx_tracking ON pitney_transactions(tracking_normalized)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pitney_tx_type ON pitney_transactions(transaction_type)"
    )
    # Commit here: python sqlite3 leaves the row copy in an open transaction,
    # and a caller closing without commit would roll it back mid-rebuild.
    conn.commit()


def _ws3_imports_has_filename_unique(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='ws3_imports'"
    ).fetchone()
    if row is None or row[0] is None:
        return False
    return "UNIQUE" in str(row[0]).upper()


def _migrate_ws3_imports_drop_filename_unique(conn: sqlite3.Connection) -> None:
    """
    Drop the legacy UNIQUE(file_name) constraint on ws3_imports.

    WS3 mailings are de-duplicated by content identity (mail_date, mail_id) via
    ws3_mail_runs. Browsers reuse download suffixes like "(15)", so the same filename
    can carry unrelated mailings; a unique filename wrongly skipped genuinely new data.
    """
    if not _ws3_imports_has_filename_unique(conn):
        return
    conn.execute(
        """
        CREATE TABLE ws3_imports_new (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            file_name    TEXT NOT NULL,
            mail_date    TEXT NOT NULL,
            run_id       INTEGER NOT NULL REFERENCES ws3_mail_runs (run_id) ON DELETE CASCADE,
            row_count    INTEGER,
            imported_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        INSERT INTO ws3_imports_new (id, file_name, mail_date, run_id, row_count, imported_at)
        SELECT id, file_name, mail_date, run_id, row_count, imported_at FROM ws3_imports
        """
    )
    conn.execute("DROP TABLE ws3_imports")
    conn.execute("ALTER TABLE ws3_imports_new RENAME TO ws3_imports")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ws3_imports_file_name ON ws3_imports(file_name)"
    )


def _migrate_scheduled_jobs_folder_columns(conn: sqlite3.Connection) -> None:
    """Add folder-watch report columns to scheduled_jobs for existing databases."""
    for col, typedef in (
        ("attachment_folder", "TEXT"),
        ("post_send_action", "TEXT NOT NULL DEFAULT 'archive'"),
        ("archive_subdir", "TEXT NOT NULL DEFAULT 'Sent'"),
        ("archived", "INTEGER NOT NULL DEFAULT 0"),
    ):
        try:
            conn.execute(f"ALTER TABLE scheduled_jobs ADD COLUMN {col} {typedef}")
        except sqlite3.OperationalError:
            pass


def _migrate_app_settings_columns(conn: sqlite3.Connection) -> None:
    for col, typedef in (
        ("value_text", "TEXT"),
        ("value_int", "INTEGER"),
    ):
        try:
            conn.execute(f"ALTER TABLE app_settings ADD COLUMN {col} {typedef}")
        except sqlite3.OperationalError:
            pass


def _ensure_app_settings(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            key         TEXT PRIMARY KEY NOT NULL,
            value_real  REAL
        )
        """
    )
    _migrate_app_settings_columns(conn)
    conn.execute(
        """
        INSERT OR IGNORE INTO app_settings (key, value_real)
        VALUES (?, ?)
        """,
        (PRESORT_REJECT_UNIT_COST_KEY, DEFAULT_PRESORT_REJECT_UNIT_COST),
    )
    _seed_scheduler_settings(conn)


_SEEDED_CLOSED_DATES: tuple[tuple[str, str], ...] = (
    ("2026-11-26", "Thanksgiving"),
)


def _ensure_closed_dates(conn: sqlite3.Connection) -> None:
    """Plant-closed dates are skipped by report readiness (not treated as missing files)."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS closed_dates (
            closed_date TEXT PRIMARY KEY NOT NULL,
            reason      TEXT
        )
        """
    )
    conn.executemany(
        "INSERT OR IGNORE INTO closed_dates (closed_date, reason) VALUES (?, ?)",
        _SEEDED_CLOSED_DATES,
    )


def closed_date_set(conn: sqlite3.Connection) -> set[str]:
    try:
        rows = conn.execute("SELECT closed_date FROM closed_dates").fetchall()
    except sqlite3.OperationalError:
        return set()
    return {str(r[0]) for r in rows if r[0]}


def list_closed_dates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT closed_date, reason FROM closed_dates ORDER BY closed_date"
    ).fetchall()
    return [
        {"closed_date": str(r["closed_date"]), "reason": r["reason"] or ""}
        for r in rows
    ]


def add_closed_date(conn: sqlite3.Connection, closed_date: str, reason: str | None = None) -> None:
    try:
        date.fromisoformat(closed_date)
    except ValueError as e:
        raise ValueError("closed_date must be YYYY-MM-DD") from e
    conn.execute(
        """
        INSERT INTO closed_dates (closed_date, reason) VALUES (?, ?)
        ON CONFLICT(closed_date) DO UPDATE SET reason = excluded.reason
        """,
        (closed_date, (reason or "").strip() or None),
    )


def delete_closed_date(conn: sqlite3.Connection, closed_date: str) -> bool:
    cur = conn.execute("DELETE FROM closed_dates WHERE closed_date = ?", (closed_date,))
    return cur.rowcount > 0


_SEEDED_WS3_OFF_DATES: tuple[tuple[str, str], ...] = (
    ("2026-11-27", "Flats not processed"),
)


def _ensure_ws3_off_dates(conn: sqlite3.Connection) -> None:
    """Days the flats sorter did not run. WS3 is not required for readiness."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ws3_off_dates (
            mail_date TEXT PRIMARY KEY NOT NULL,
            reason    TEXT
        )
        """
    )
    conn.executemany(
        "INSERT OR IGNORE INTO ws3_off_dates (mail_date, reason) VALUES (?, ?)",
        _SEEDED_WS3_OFF_DATES,
    )


def ws3_off_date_set(conn: sqlite3.Connection) -> set[str]:
    try:
        rows = conn.execute("SELECT mail_date FROM ws3_off_dates").fetchall()
    except sqlite3.OperationalError:
        return set()
    return {str(r[0]) for r in rows if r[0]}


def list_ws3_off_dates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT mail_date, reason FROM ws3_off_dates ORDER BY mail_date"
    ).fetchall()
    return [
        {"mail_date": str(r["mail_date"]), "reason": r["reason"] or ""}
        for r in rows
    ]


def add_ws3_off_date(conn: sqlite3.Connection, mail_date: str, reason: str | None = None) -> None:
    try:
        date.fromisoformat(mail_date)
    except ValueError as e:
        raise ValueError("mail_date must be YYYY-MM-DD") from e
    conn.execute(
        """
        INSERT INTO ws3_off_dates (mail_date, reason) VALUES (?, ?)
        ON CONFLICT(mail_date) DO UPDATE SET reason = excluded.reason
        """,
        (mail_date, (reason or "").strip() or None),
    )


def delete_ws3_off_date(conn: sqlite3.Connection, mail_date: str) -> bool:
    cur = conn.execute("DELETE FROM ws3_off_dates WHERE mail_date = ?", (mail_date,))
    return cur.rowcount > 0


def _ensure_account_txn_tables(conn: sqlite3.Connection) -> None:
    """Meter Transactions-by-Account imports, events, and daily-review decisions."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_txn_imports (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            file_name   TEXT    NOT NULL UNIQUE,
            mail_date   TEXT    NOT NULL,
            imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            row_count   INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_txn_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            import_id     INTEGER NOT NULL REFERENCES account_txn_imports(id) ON DELETE CASCADE,
            mail_date     TEXT    NOT NULL,
            account_code  INTEGER,
            workstation   TEXT,
            operator      TEXT,
            mail_class    TEXT,
            time_start    TEXT,
            time_end      TEXT,
            pieces        INTEGER NOT NULL,
            total_cost    REAL,
            source_row    INTEGER
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_account_txn_events_date ON account_txn_events(mail_date)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_account_txn_events_account ON account_txn_events(account_code)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS daily_review (
            mail_date   TEXT PRIMARY KEY NOT NULL,
            status      TEXT NOT NULL,
            issues_json TEXT,
            updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            note        TEXT
        )
        """
    )


# Transactions-by-Account is required for auto daily files on/after this date.
TRANSACTIONS_REQUIRED_FROM = "2026-12-02"

EFD_DAILY_CHECK_PARENTS: tuple[int, ...] = (3901, 3900, 3899)
FLOOR_JOB_LABELS: dict[int, str] = {
    2171: "2280",
    2179: "2580",
    2176: "2500",
}
EFD_LEFTOVER_POSTAGE_CLASSES: frozenset[str] = frozenset(
    {
        "NOCLASS",
        "OtherCls",
        "OTHERCLS",
        "PkgSRetG",
        "Priority",
        "1CNAPres",
        "1CSPiece",
        "LIBRARY MAIL",
        "LIBRARYMAIL",
    }
)


def get_daily_review(conn: sqlite3.Connection, mail_date: str) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            "SELECT mail_date, status, issues_json, updated_at, note FROM daily_review WHERE mail_date = ?",
            (mail_date,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    issues: list[Any] = []
    raw = row["issues_json"]
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                issues = parsed
        except ValueError:
            issues = []
    return {
        "mail_date": str(row["mail_date"]),
        "status": str(row["status"]),
        "issues": issues,
        "updated_at": row["updated_at"],
        "note": row["note"] or "",
    }


def set_daily_review(
    conn: sqlite3.Connection,
    mail_date: str,
    status: str,
    issues: list[dict[str, Any]] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    allowed = {"pending", "acknowledged", "cancelled"}
    if status not in allowed:
        raise ValueError(f"status must be one of {sorted(allowed)}")
    date.fromisoformat(mail_date)
    conn.execute(
        """
        INSERT INTO daily_review (mail_date, status, issues_json, note, updated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(mail_date) DO UPDATE SET
            status = excluded.status,
            issues_json = excluded.issues_json,
            note = excluded.note,
            updated_at = CURRENT_TIMESTAMP
        """,
        (
            mail_date,
            status,
            json.dumps(issues or []),
            (note or "").strip() or None,
        ),
    )
    out = get_daily_review(conn, mail_date)
    assert out is not None
    return out


def _account_label(conn: sqlite3.Connection, account_code: int | None) -> str:
    if account_code is None:
        return "unknown account"
    row = conn.execute(
        "SELECT customer_name FROM customers WHERE customer_number = ?",
        (int(account_code),),
    ).fetchone()
    name = str(row["customer_name"]).strip() if row and row["customer_name"] else ""
    floor = FLOOR_JOB_LABELS.get(int(account_code))
    if floor and name:
        return f"{account_code} {name} (floor job {floor})"
    if floor:
        return f"{account_code} floor job {floor}"
    if name:
        return f"{account_code} {name}"
    return str(account_code)


def detect_daily_processing_issues(
    conn: sqlite3.Connection,
    mail_date: str,
) -> list[dict[str, Any]]:
    """Explicit leftover / mix-up issues for one mail date.

    Flags leftover non-5-digit classes on EFD accounts, Library Mail parcels on
    EFD, and destination-state parcel mix-ups. Small five-digit jobs on 2280 /
    2580 / 2500 are valid BCBS volume. Same-job ``1ClFlat`` on an EFD account
    that also ran 5-digit that day is not flagged.
    """
    issues: list[dict[str, Any]] = []
    placeholders = ",".join("?" * len(EFD_DAILY_CHECK_PARENTS))

    leftover_ph = ",".join("?" * len(EFD_LEFTOVER_POSTAGE_CLASSES))
    for r in conn.execute(
        f"""
        SELECT p.account_code, c.customer_name, c.parent_number, p.mail_class,
               SUM(p.pieces) AS pieces, ROUND(SUM(p.total_cost), 2) AS cost
        FROM postage_data p
        JOIN customers c ON c.customer_number = p.account_code
        WHERE p.file_date = ?
          AND c.parent_number IN ({placeholders})
          AND p.mail_class IN ({leftover_ph})
          AND p.pieces > 0
        GROUP BY p.account_code, c.customer_name, c.parent_number, p.mail_class
        """,
        (
            mail_date,
            *EFD_DAILY_CHECK_PARENTS,
            *EFD_LEFTOVER_POSTAGE_CLASSES,
        ),
    ):
        acct = int(r["account_code"])
        cls = str(r["mail_class"] or "")
        pcs = int(r["pieces"] or 0)
        cost = r["cost"]
        issues.append(
            {
                "code": "efd_leftover_class",
                "mail_date": mail_date,
                "account_code": acct,
                "mail_class": cls,
                "pieces": pcs,
                "cost": cost,
                "message": (
                    f"{pcs} {cls} piece(s) on {_account_label(conn, acct)}"
                    f"{f' (${cost:.2f})' if cost is not None else ''}. "
                    "This class is not EFD 5-digit flats — leftover from another "
                    "job or a meter class left keyed after the run."
                ),
            }
        )

    for r in conn.execute(
        f"""
        SELECT p.account_code, c.customer_name, SUM(p.pieces) AS pieces,
               ROUND(SUM(p.total_cost), 2) AS cost
        FROM postage_data p
        JOIN customers c ON c.customer_number = p.account_code
        WHERE p.file_date = ?
          AND c.parent_number IN ({placeholders})
          AND p.mail_class = '1ClFlat'
          AND p.pieces > 0
        GROUP BY p.account_code, c.customer_name
        """,
        (mail_date, *EFD_DAILY_CHECK_PARENTS),
    ):
        acct = int(r["account_code"])
        five = conn.execute(
            """
            SELECT COALESCE(SUM(pieces), 0) FROM postage_data
            WHERE file_date = ? AND account_code = ? AND mail_class = '1CA5DFlt'
            """,
            (mail_date, acct),
        ).fetchone()
        if int(five[0] or 0) > 0:
            continue
        pcs = int(r["pieces"] or 0)
        cost = r["cost"]
        issues.append(
            {
                "code": "efd_orphan_1clflat",
                "mail_date": mail_date,
                "account_code": acct,
                "mail_class": "1ClFlat",
                "pieces": pcs,
                "cost": cost,
                "message": (
                    f"{pcs} 1ClFlat piece(s) on {_account_label(conn, acct)}"
                    f"{f' (${cost:.2f})' if cost is not None else ''} with no "
                    "5-digit flats on that account the same day. This is usually "
                    "leftover from another customer."
                ),
            }
        )

    ts_date = _billing_ts_date_sql("br.time_stamp")
    for r in conn.execute(
        f"""
        SELECT br.custom_account_code, c.customer_name, br.usps_mail_class,
               COUNT(*) AS n, ROUND(SUM(br.billing_amount), 2) AS cost
        FROM billing_records br
        JOIN customers c ON c.customer_number = br.custom_account_code
        WHERE {ts_date} = ?
          AND c.parent_number IN ({placeholders})
          AND UPPER(COALESCE(br.usps_mail_class, '')) LIKE '%LIBRARY%'
        GROUP BY br.custom_account_code, c.customer_name, br.usps_mail_class
        """,
        (mail_date, *EFD_DAILY_CHECK_PARENTS),
    ):
        acct = int(r["custom_account_code"])
        n = int(r["n"] or 0)
        cost = r["cost"]
        issues.append(
            {
                "code": "efd_library_mail",
                "mail_date": mail_date,
                "account_code": acct,
                "mail_class": str(r["usps_mail_class"] or "LIBRARY MAIL"),
                "pieces": n,
                "cost": cost,
                "message": (
                    f"{n} Library Mail parcel(s) on {_account_label(conn, acct)}"
                    f"{f' (${cost:.2f})' if cost is not None else ''}. "
                    "Library Mail is not an EFD product — leftover from another job."
                ),
            }
        )

    for anom in detect_parcel_account_anomalies(conn, mail_date, mail_date):
        msg = str(anom.get("message") or "").strip()
        if not msg:
            continue
        issues.append(
            {
                "code": "parcel_account_anomaly",
                "mail_date": mail_date,
                "account_code": anom.get("from_account"),
                "mail_class": "parcel",
                "pieces": anom.get("piece_count"),
                "cost": None,
                "message": msg,
            }
        )

    issues.sort(
        key=lambda i: (
            str(i.get("code") or ""),
            int(i.get("account_code") or 0),
            str(i.get("mail_class") or ""),
        )
    )
    return issues


def daily_generation_blocked(
    conn: sqlite3.Connection, mail_date: str
) -> tuple[bool, list[dict[str, Any]], dict[str, Any] | None]:
    """True when issues exist and the user has not acknowledged them.

    Cancelled days stay blocked while issues remain. Empty issues never block.
    """
    issues = detect_daily_processing_issues(conn, mail_date)
    review = get_daily_review(conn, mail_date)
    if not issues:
        return False, [], review
    status = (review or {}).get("status")
    if status == "acknowledged":
        return False, issues, review
    return True, issues, review


def _ensure_pricing_terms(conn: sqlite3.Connection) -> None:
    """Create `pricing_terms` and seed the baseline revision when empty."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pricing_terms (
            id                        INTEGER PRIMARY KEY AUTOINCREMENT,
            effective_date            TEXT NOT NULL UNIQUE,
            flats_customer_discount   REAL NOT NULL,
            flats_efd_discount        REAL NOT NULL,
            parcel_customer_discount  REAL NOT NULL,
            parcel_fee_per_piece      REAL NOT NULL,
            notes                     TEXT,
            updated_at                TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    if conn.execute("SELECT 1 FROM pricing_terms LIMIT 1").fetchone() is None:
        conn.execute(
            """
            INSERT INTO pricing_terms (
                effective_date, flats_customer_discount, flats_efd_discount,
                parcel_customer_discount, parcel_fee_per_piece, notes
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                FLAT_RATE_BASELINE_DATE,
                DEFAULT_PRICING_TERMS["flats_customer_discount"],
                DEFAULT_PRICING_TERMS["flats_efd_discount"],
                DEFAULT_PRICING_TERMS["parcel_customer_discount"],
                DEFAULT_PRICING_TERMS["parcel_fee_per_piece"],
                "Baseline terms",
            ),
        )


def _seed_scheduler_settings(conn: sqlite3.Connection) -> None:
    for key, (kind, default) in SCHEDULER_SETTING_DEFAULTS.items():
        row = conn.execute(
            "SELECT key FROM app_settings WHERE key = ?", (key,)
        ).fetchone()
        if row is not None:
            continue
        if kind == "text":
            conn.execute(
                "INSERT INTO app_settings (key, value_text) VALUES (?, ?)",
                (key, str(default)),
            )
        elif kind == "int":
            conn.execute(
                "INSERT INTO app_settings (key, value_int) VALUES (?, ?)",
                (key, int(default)),
            )


def get_setting(conn: sqlite3.Connection, key: str) -> Any:
    """Return setting value (text, int, or real) or None if missing."""
    row = conn.execute(
        "SELECT value_text, value_int, value_real FROM app_settings WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return None
    if row["value_text"] is not None:
        return row["value_text"]
    if row["value_int"] is not None:
        return int(row["value_int"])
    if row["value_real"] is not None:
        return float(row["value_real"])
    return None


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    """Upsert a setting; clears unused value columns for the stored type."""
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, int) and key != PRESORT_REJECT_UNIT_COST_KEY:
        conn.execute(
            """
            INSERT INTO app_settings (key, value_int, value_text, value_real)
            VALUES (?, ?, NULL, NULL)
            ON CONFLICT(key) DO UPDATE SET
                value_int = excluded.value_int,
                value_text = NULL,
                value_real = NULL
            """,
            (key, value),
        )
    elif isinstance(value, float):
        conn.execute(
            """
            INSERT INTO app_settings (key, value_real, value_text, value_int)
            VALUES (?, ?, NULL, NULL)
            ON CONFLICT(key) DO UPDATE SET
                value_real = excluded.value_real,
                value_text = NULL,
                value_int = NULL
            """,
            (key, float(value)),
        )
    else:
        conn.execute(
            """
            INSERT INTO app_settings (key, value_text, value_int, value_real)
            VALUES (?, ?, NULL, NULL)
            ON CONFLICT(key) DO UPDATE SET
                value_text = excluded.value_text,
                value_int = NULL,
                value_real = NULL
            """,
            (key, str(value) if value is not None else ""),
        )


def get_scheduler_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    """All scheduler/report/email global settings for the Report Settings UI."""
    out: dict[str, Any] = {}
    for key in SCHEDULER_SETTING_DEFAULTS:
        val = get_setting(conn, key)
        if val is None:
            _, default = SCHEDULER_SETTING_DEFAULTS[key]
            val = default
        out[key] = val
    return out


def set_scheduler_settings(conn: sqlite3.Connection, settings: dict[str, Any]) -> None:
    for key in SCHEDULER_SETTING_DEFAULTS:
        if key in settings:
            set_setting(conn, key, settings[key])


def clamp_negative_ws3_reject_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """
    Data repair: WS3 reject counts must never be negative.

    Older imports could produce negative values when pcs_accepted > num_pieces.
    """
    cur = conn.cursor()
    cur.execute("UPDATE ws3_mail_detail SET pcs_rejected = 0 WHERE pcs_rejected < 0")
    detail_updated = int(cur.rowcount or 0)
    cur.execute(
        "UPDATE ws3_parent_daily_rejects SET reject_count = 0 WHERE reject_count < 0"
    )
    parent_updated = int(cur.rowcount or 0)
    return {"ws3_mail_detail": detail_updated, "ws3_parent_daily_rejects": parent_updated}


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    conn.executescript(SCHEDULER_SCHEMA)
    _migrate_ws3_profiles_reject_fee(conn)
    _migrate_ws3_mail_detail_usps_cost_per_piece(conn)
    _migrate_ws3_imports_drop_filename_unique(conn)
    _migrate_flat_rate_costs_effective_date(conn)
    _migrate_scheduled_jobs_folder_columns(conn)
    _migrate_billing_records_impb_normalized(conn)
    _migrate_pitney_transactions_dedup_key(conn)
    _ensure_app_settings(conn)
    _ensure_pricing_terms(conn)
    _ensure_closed_dates(conn)
    _ensure_ws3_off_dates(conn)
    _ensure_account_txn_tables(conn)
    clamp_negative_ws3_reject_counts(conn)
    conn.commit()
    conn.close()


def _flat_rate_as_of_date_sql() -> str:
    """Calendar date expression for flat-rate tariff lookup (piece file_date)."""
    return "COALESCE(p.file_date, ?)"


def _flat_rate_tier_match_sql(alias: str, *, weight_sql: str, as_of_sql: str) -> str:
    return f"""
      {alias}.id = (
        SELECT f2.id FROM flat_rate_costs f2
        WHERE CAST(f2.weight_not_over_oz AS INTEGER) = {weight_sql}
          AND (f2.effective_date IS NULL OR f2.effective_date <= {as_of_sql})
        ORDER BY
          CASE WHEN f2.effective_date IS NULL THEN 1 ELSE 0 END,
          f2.effective_date DESC
        LIMIT 1
      )
    """


def _flat_rate_rows_as_of_sql() -> str:
    return """
        WITH ranked AS (
          SELECT
            weight_not_over_oz,
            rate_5digit,
            rate_3digit,
            rate_aadc,
            rate_mixed_adc,
            rate_machinable_pres,
            rate_retail,
            effective_date,
            ROW_NUMBER() OVER (
              PARTITION BY weight_not_over_oz
              ORDER BY
                CASE WHEN effective_date IS NULL THEN 1 ELSE 0 END,
                effective_date DESC
            ) AS rn
          FROM flat_rate_costs
          WHERE effective_date IS NULL OR effective_date <= ?
        )
        SELECT
          weight_not_over_oz,
          rate_5digit,
          rate_3digit,
          rate_aadc,
          rate_mixed_adc,
          rate_machinable_pres,
          rate_retail,
          effective_date
        FROM ranked
        WHERE rn = 1
        ORDER BY weight_not_over_oz ASC
    """


def get_flat_rate_costs(
    conn: sqlite3.Connection,
    *,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Latest flat-rate tiers (retail + presort) on or before as_of_date."""
    od = str(as_of_date) if as_of_date is not None else date.today().isoformat()
    cur = conn.execute(_flat_rate_rows_as_of_sql(), (od,))
    rows: list[dict[str, Any]] = []
    tariff_dates: list[str] = []
    for r in cur.fetchall():
        eff = r["effective_date"]
        if eff:
            tariff_dates.append(str(eff))
        rows.append(
            {
                "weight_not_over_oz": float(r["weight_not_over_oz"]),
                "rate_5digit": float(r["rate_5digit"]) if r["rate_5digit"] is not None else None,
                "rate_3digit": float(r["rate_3digit"]) if r["rate_3digit"] is not None else None,
                "rate_aadc": float(r["rate_aadc"]) if r["rate_aadc"] is not None else None,
                "rate_mixed_adc": float(r["rate_mixed_adc"]) if r["rate_mixed_adc"] is not None else None,
                "rate_machinable_pres": (
                    float(r["rate_machinable_pres"]) if r["rate_machinable_pres"] is not None else None
                ),
                "rate_retail": float(r["rate_retail"]) if r["rate_retail"] is not None else None,
                "effective_date": str(eff) if eff else None,
            }
        )
    tariff_effective_date: str | None = None
    if tariff_dates:
        tariff_effective_date = max(tariff_dates)
    return {
        "as_of_date": od,
        "tariff_effective_date": tariff_effective_date,
        "rows": rows,
    }


def _resolve_flat_rate_edit_effective_date(
    conn: sqlite3.Connection,
    *,
    as_of_date: str | None = None,
) -> str | None:
    """Effective-date slice used for manual retail edits (today's active tariff)."""
    od = str(as_of_date) if as_of_date is not None else date.today().isoformat()
    row = conn.execute(
        """
        SELECT effective_date
        FROM flat_rate_costs
        WHERE effective_date IS NULL OR effective_date <= ?
        ORDER BY
          CASE WHEN effective_date IS NULL THEN 1 ELSE 0 END,
          effective_date DESC
        LIMIT 1
        """,
        (od,),
    ).fetchone()
    if row is None:
        return None
    return str(row["effective_date"]) if row["effective_date"] is not None else None


def list_flat_retail_rates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    view = get_flat_rate_costs(conn)
    return [
        {
            "weight_not_over_oz": float(r["weight_not_over_oz"]),
            "rate_retail": r["rate_retail"],
        }
        for r in view["rows"]
    ]


def get_presort_reject_unit_cost(conn: sqlite3.Connection) -> float:
    """Per-piece presort reject charge used on the postage invoice (default $0.66)."""
    row = conn.execute(
        "SELECT value_real FROM app_settings WHERE key = ?",
        (PRESORT_REJECT_UNIT_COST_KEY,),
    ).fetchone()
    if row is None or row["value_real"] is None:
        return float(DEFAULT_PRESORT_REJECT_UNIT_COST)
    return float(row["value_real"])


def set_presort_reject_unit_cost(conn: sqlite3.Connection, cost_per_piece: float) -> None:
    if cost_per_piece < 0:
        raise ValueError("presort reject unit cost must be non-negative")
    conn.execute(
        """
        INSERT INTO app_settings (key, value_real) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value_real = excluded.value_real
        """,
        (PRESORT_REJECT_UNIT_COST_KEY, float(cost_per_piece)),
    )


def _pricing_terms_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out: dict[str, Any] = {"effective_date": row["effective_date"]}
    for field in PRICING_TERMS_FIELDS:
        out[field] = float(row[field])
    out["notes"] = row["notes"]
    return out


def get_pricing_terms(conn: sqlite3.Connection, as_of_date: str | None = None) -> dict[str, Any]:
    """
    Pricing terms in effect on ``as_of_date`` (latest revision on or before it).

    Falls back to the earliest stored revision when ``as_of_date`` predates all
    rows, and to ``DEFAULT_PRICING_TERMS`` when the table is empty.
    """
    if as_of_date:
        row = conn.execute(
            """
            SELECT * FROM pricing_terms
            WHERE effective_date <= ?
            ORDER BY effective_date DESC LIMIT 1
            """,
            (str(as_of_date),),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM pricing_terms ORDER BY effective_date ASC LIMIT 1"
            ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM pricing_terms ORDER BY effective_date DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return {**DEFAULT_PRICING_TERMS, "effective_date": None, "notes": None}
    return _pricing_terms_row_to_dict(row)


def list_pricing_terms(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """All pricing-terms revisions, newest first."""
    return [
        _pricing_terms_row_to_dict(r)
        for r in conn.execute(
            "SELECT * FROM pricing_terms ORDER BY effective_date DESC"
        )
    ]


def upsert_pricing_terms(
    conn: sqlite3.Connection,
    effective_date: str,
    *,
    flats_customer_discount: Any,
    flats_efd_discount: Any,
    parcel_customer_discount: Any,
    parcel_fee_per_piece: Any,
    notes: str | None = None,
) -> dict[str, Any]:
    """Insert or replace the pricing-terms revision at ``effective_date``."""
    try:
        eff = date.fromisoformat(str(effective_date or "").strip())
    except ValueError:
        raise ValueError("effective_date must be YYYY-MM-DD")
    raw = {
        "flats_customer_discount": flats_customer_discount,
        "flats_efd_discount": flats_efd_discount,
        "parcel_customer_discount": parcel_customer_discount,
        "parcel_fee_per_piece": parcel_fee_per_piece,
    }
    values: dict[str, float] = {}
    for field, v in raw.items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{field} must be a number")
        if f < 0:
            raise ValueError(f"{field} must be non-negative")
        values[field] = f
    conn.execute(
        """
        INSERT INTO pricing_terms (
            effective_date, flats_customer_discount, flats_efd_discount,
            parcel_customer_discount, parcel_fee_per_piece, notes
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(effective_date) DO UPDATE SET
            flats_customer_discount  = excluded.flats_customer_discount,
            flats_efd_discount       = excluded.flats_efd_discount,
            parcel_customer_discount = excluded.parcel_customer_discount,
            parcel_fee_per_piece     = excluded.parcel_fee_per_piece,
            notes                    = excluded.notes,
            updated_at               = CURRENT_TIMESTAMP
        """,
        (
            eff.isoformat(),
            values["flats_customer_discount"],
            values["flats_efd_discount"],
            values["parcel_customer_discount"],
            values["parcel_fee_per_piece"],
            notes,
        ),
    )
    return get_pricing_terms(conn, as_of_date=eff.isoformat())


def delete_pricing_terms(conn: sqlite3.Connection, effective_date: str) -> bool:
    """Delete one revision. The baseline revision cannot be deleted."""
    eff = str(effective_date or "").strip()
    if eff == FLAT_RATE_BASELINE_DATE:
        raise ValueError("The baseline pricing-terms revision cannot be deleted")
    cur = conn.execute("DELETE FROM pricing_terms WHERE effective_date = ?", (eff,))
    return cur.rowcount > 0


def query_ws3_presort_reject_count_for_invoice(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
) -> int:
    """
    Total WS3 presort reject pieces in range for the same scope as the postage invoice
    (parent / optional child, show_parents / show_main).
    """
    par = "par"
    conditions: list[str] = ["r.mail_date BETWEEN ? AND ?"]
    params: list[Any] = [start_date, end_date]

    conditions.append(f"({par}.parent_number = ? OR {par}.customer_number = ?)")
    params.extend([parent_number, parent_number])

    if customer_number is not None:
        ep = effective_parent_account_for_ws3(conn, customer_number)
        conditions.append("r.parent_customer_number = ?")
        params.append(ep)

    if not show_parents:
        conditions.append(
            f"""{par}.customer_number NOT IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )"""
        )
    if not show_main:
        conditions.append(
            f"NOT ({par}.parent_number IS NULL AND {par}.parent_name IS NULL)"
        )

    where_sql = " AND ".join(conditions)
    sql = f"""
        SELECT COALESCE(SUM(r.reject_count), 0) AS cnt
        FROM ws3_parent_daily_rejects r
        JOIN customers {par} ON {par}.customer_number = r.parent_customer_number
        WHERE {where_sql}
    """
    row = conn.execute(sql, params).fetchone()
    return int(row["cnt"] or 0)


def record_postage_presort_rejects(
    conn: sqlite3.Connection,
    *,
    file_date: str,
    account_code: int,
    reject_count: int,
    source: str,
    import_id: int | None = None,
) -> None:
    """Upsert and accumulate postage-derived presort reject counts."""
    rc = int(reject_count or 0)
    if rc <= 0:
        return
    conn.execute(
        """
        INSERT INTO postage_presort_rejects (file_date, account_code, reject_count, source, import_id)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(file_date, account_code, source) DO UPDATE SET
            reject_count = postage_presort_rejects.reject_count + excluded.reject_count,
            import_id = COALESCE(postage_presort_rejects.import_id, excluded.import_id)
        """,
        (str(file_date), int(account_code), rc, str(source), int(import_id) if import_id is not None else None),
    )


def query_postage_presort_reject_count_for_invoice(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
) -> int:
    """
    Total postage-derived presort rejects in range for the same scope as the postage invoice
    (parent / optional child, show_parents / show_main).

    These rejects are stored at the (file_date, account_code) level and rolled up to the
    effective parent account (COALESCE(parent_number, customer_number)).
    """
    par = "par"
    conditions: list[str] = ["r.file_date BETWEEN ? AND ?"]
    params: list[Any] = [start_date, end_date]

    conditions.append(f"({par}.parent_number = ? OR {par}.customer_number = ?)")
    params.extend([parent_number, parent_number])

    if customer_number is not None:
        ep = effective_parent_account_for_ws3(conn, int(customer_number))
        conditions.append("ep.customer_number = ?")
        params.append(ep)

    if not show_parents:
        conditions.append(
            f"""{par}.customer_number NOT IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )"""
        )
    if not show_main:
        conditions.append(f"NOT ({par}.parent_number IS NULL AND {par}.parent_name IS NULL)")

    where_sql = " AND ".join(conditions)
    row = conn.execute(
        f"""
        SELECT COALESCE(SUM(r.reject_count), 0) AS cnt
        FROM postage_presort_rejects r
        JOIN customers c ON c.customer_number = r.account_code
        JOIN customers ep
          ON ep.customer_number = COALESCE(c.parent_number, c.customer_number)
        JOIN customers {par}
          ON {par}.customer_number = ep.customer_number
        WHERE {where_sql}
        """,
        params,
    ).fetchone()
    return int((row["cnt"] if row else 0) or 0)


def query_total_presort_reject_count_for_invoice(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
) -> int:
    """Combined presort reject pieces (WS3 + postage-derived)."""
    ws3 = query_ws3_presort_reject_count_for_invoice(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
    )
    post = query_postage_presort_reject_count_for_invoice(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
    )
    return int(ws3) + int(post)


def query_total_presort_reject_counts_by_day_for_invoice(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
) -> dict[str, int]:
    """
    Combined presort reject pieces by day (WS3 + postage-derived) for the same scope as the
    postage invoice.

    Returns: { "YYYY-MM-DD": pieces_int } for dates with rejects (0-count days omitted).
    """
    par = "par"
    # --- WS3 by day
    ws3_conditions: list[str] = ["r.mail_date BETWEEN ? AND ?"]
    ws3_params: list[Any] = [start_date, end_date]
    ws3_conditions.append(f"({par}.parent_number = ? OR {par}.customer_number = ?)")
    ws3_params.extend([parent_number, parent_number])
    if customer_number is not None:
        ep = effective_parent_account_for_ws3(conn, int(customer_number))
        ws3_conditions.append("r.parent_customer_number = ?")
        ws3_params.append(ep)
    if not show_parents:
        ws3_conditions.append(
            f"""{par}.customer_number NOT IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )"""
        )
    if not show_main:
        ws3_conditions.append(f"NOT ({par}.parent_number IS NULL AND {par}.parent_name IS NULL)")
    ws3_where = " AND ".join(ws3_conditions)
    ws3_rows = conn.execute(
        f"""
        SELECT r.mail_date AS d, COALESCE(SUM(r.reject_count), 0) AS cnt
        FROM ws3_parent_daily_rejects r
        JOIN customers {par} ON {par}.customer_number = r.parent_customer_number
        WHERE {ws3_where}
        GROUP BY r.mail_date
        """,
        ws3_params,
    ).fetchall()
    out: dict[str, int] = {}
    for r in ws3_rows:
        d = str(r["d"])
        c = int(r["cnt"] or 0)
        if c:
            out[d] = out.get(d, 0) + c

    # --- Postage-derived by day
    post_conditions: list[str] = ["r.file_date BETWEEN ? AND ?"]
    post_params: list[Any] = [start_date, end_date]
    post_conditions.append(f"({par}.parent_number = ? OR {par}.customer_number = ?)")
    post_params.extend([parent_number, parent_number])
    if customer_number is not None:
        ep = effective_parent_account_for_ws3(conn, int(customer_number))
        post_conditions.append("ep.customer_number = ?")
        post_params.append(ep)
    if not show_parents:
        post_conditions.append(
            f"""{par}.customer_number NOT IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )"""
        )
    if not show_main:
        post_conditions.append(f"NOT ({par}.parent_number IS NULL AND {par}.parent_name IS NULL)")
    post_where = " AND ".join(post_conditions)
    post_rows = conn.execute(
        f"""
        SELECT r.file_date AS d, COALESCE(SUM(r.reject_count), 0) AS cnt
        FROM postage_presort_rejects r
        JOIN customers c ON c.customer_number = r.account_code
        JOIN customers ep ON ep.customer_number = COALESCE(c.parent_number, c.customer_number)
        JOIN customers {par} ON {par}.customer_number = ep.customer_number
        WHERE {post_where}
        GROUP BY r.file_date
        """,
        post_params,
    ).fetchall()
    for r in post_rows:
        d = str(r["d"])
        c = int(r["cnt"] or 0)
        if c:
            out[d] = out.get(d, 0) + c

    return out


def seed_flat_retail_rates_if_empty(
    conn: sqlite3.Connection, rows: list[dict[str, float]] | None = None
) -> dict[str, Any]:
    """Insert default flat retail tiers if `flat_rate_costs` is empty."""
    if rows is None:
        rows = DEFAULT_FLATS_RETAIL_RATES
    exists = conn.execute("SELECT 1 FROM flat_rate_costs LIMIT 1").fetchone()
    if exists:
        return {"seeded": False, "rows_inserted": 0}

    cur = conn.cursor()
    cur.executemany(
        """
        INSERT INTO flat_rate_costs (weight_not_over_oz, rate_retail, effective_date)
        VALUES (:weight_not_over_oz, :rate_retail, :effective_date)
        """,
        [
            {
                "weight_not_over_oz": r["weight_not_over_oz"],
                "rate_retail": r["rate_retail"],
                "effective_date": FLAT_RATE_BASELINE_DATE,
            }
            for r in rows
        ],
    )
    return {"seeded": True, "rows_inserted": cur.rowcount}


def upsert_flat_retail_rates(
    conn: sqlite3.Connection, rows: list[dict[str, Any]]
) -> dict[str, Any]:
    """
    Upsert retail rates by `weight_not_over_oz` without touching other rate columns.
    """
    cleaned: list[dict[str, float | None]] = []
    for r in rows:
        w = r.get("weight_not_over_oz")
        if w is None:
            continue
        try:
            wv = float(w)
        except (TypeError, ValueError):
            continue
        rv_raw = r.get("rate_retail")
        if rv_raw is None or rv_raw == "":
            rv = None
        else:
            try:
                rv = float(rv_raw)
            except (TypeError, ValueError):
                continue
        cleaned.append({"weight_not_over_oz": wv, "rate_retail": rv})

    if not cleaned:
        return {"rows_upserted": 0}

    eff = _resolve_flat_rate_edit_effective_date(conn)
    if eff is None:
        eff = FLAT_RATE_BASELINE_DATE
    for row in cleaned:
        row["effective_date"] = eff

    cur = conn.cursor()
    cur.executemany(
        """
        INSERT INTO flat_rate_costs (weight_not_over_oz, rate_retail, effective_date)
        VALUES (:weight_not_over_oz, :rate_retail, :effective_date)
        ON CONFLICT(weight_not_over_oz, effective_date) DO UPDATE SET
            rate_retail = excluded.rate_retail
        """,
        cleaned,
    )
    return {"rows_upserted": len(cleaned), "effective_date": eff}

def _billing_ts_date_sql(expr: str) -> str:
    """SQLite expression: M/D/YYYY HH:MM -> YYYY-MM-DD for range compare."""
    # Year is after the second '/'; do not use substr(..., -4, 4) (that reads the time suffix).
    return f"""date(
    substr({expr}, instr({expr}, '/') + instr(substr({expr}, instr({expr}, '/')+1), '/') + 1, 4) || '-' ||
    printf('%02d', CAST(substr({expr}, 1, instr({expr},'/')-1) AS INT)) || '-' ||
    printf('%02d', CAST(substr(substr({expr}, instr({expr},'/')+1), 1,
        instr(substr({expr}, instr({expr},'/')+1),'/')-1) AS INT))
)"""


def list_parent_customers(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = conn.execute(
        """
        SELECT c.customer_number,
               c.customer_name,
               (SELECT COUNT(*) FROM customers ch WHERE ch.parent_number = c.customer_number) AS child_count
        FROM customers c
        WHERE c.customer_number IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )
        ORDER BY c.customer_name COLLATE NOCASE
        """
    )
    return [
        {
            "customer_number": r["customer_number"],
            "customer_name": r["customer_name"],
            "child_count": r["child_count"],
        }
        for r in cur.fetchall()
    ]


def list_customers_dropdown(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """All customers with kind for account dropdown: parent | child | standalone.

    Each row includes ``parent_number`` when the customer is a child (else ``None``),
    so UIs can expand a parent selection to all child account numbers.
    """
    cur = conn.execute(
        "SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL"
    )
    parent_ids = {int(r[0]) for r in cur.fetchall() if r[0] is not None}
    cur = conn.execute(
        """
        SELECT customer_number, customer_name, parent_number, parent_name
        FROM customers
        ORDER BY customer_name COLLATE NOCASE
        """
    )
    out: list[dict[str, Any]] = []
    for r in cur.fetchall():
        cn = int(r["customer_number"])
        if cn in parent_ids:
            kind = "parent"
        elif r["parent_number"] is not None:
            kind = "child"
        else:
            kind = "standalone"
        pn_raw = r["parent_number"]
        out.append(
            {
                "customer_number": cn,
                "customer_name": r["customer_name"] or "",
                "kind": kind,
                "parent_number": int(pn_raw) if pn_raw is not None else None,
            }
        )
    return out


def query_customer_hierarchy(conn: sqlite3.Connection) -> dict[str, Any]:
    """Parents (referenced as parent_number) with children; standalone = no parent."""
    cur = conn.execute(
        """
        SELECT customer_number, customer_name, parent_number, parent_name
        FROM customers
        """
    )
    rows = [dict(r) for r in cur.fetchall()]
    parent_ids = {r["parent_number"] for r in rows if r["parent_number"] is not None}

    children_by_parent: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        pn = r["parent_number"]
        if pn is not None:
            children_by_parent.setdefault(int(pn), []).append(
                {
                    "customer_number": int(r["customer_number"]),
                    "customer_name": r["customer_name"] or "",
                }
            )
    for lst in children_by_parent.values():
        lst.sort(key=lambda x: (x["customer_name"] or "").casefold())

    parents_out: list[dict[str, Any]] = []
    for r in rows:
        cn = r["customer_number"]
        if cn not in parent_ids:
            continue
        cn = int(cn)
        kids = children_by_parent.get(cn, [])
        parents_out.append(
            {
                "customer_number": cn,
                "customer_name": r["customer_name"] or "",
                "child_count": len(kids),
                "children": kids,
            }
        )
    parents_out.sort(key=lambda x: (x["customer_name"] or "").casefold())

    # True standalone: no parent row, and not listed as a parent (avoid duplicate Hallmark-style rows).
    standalone = [
        {"customer_number": int(r["customer_number"]), "customer_name": r["customer_name"] or ""}
        for r in rows
        if r["parent_number"] is None
        and r["parent_name"] is None
        and r["customer_number"] not in parent_ids
    ]
    standalone.sort(key=lambda x: (x["customer_name"] or "").casefold())

    return {"parents": parents_out, "standalone": standalone}


def list_unmatched_accounts_all_time(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """
    List account numbers that appear in imported data but do not exist in `customers`.

    Sources:
    - Postage: `postage_data.account_code`
    - Parcels: `billing_records.custom_account_code` (non-null)

    Returns one row per account_code with basic usage totals so the System UI can prioritize.
    """
    # Postage-side unmatched
    cur = conn.execute(
        """
        SELECT p.account_code AS account_code,
               COALESCE(SUM(p.pieces), 0) AS postage_pieces,
               COALESCE(SUM(p.total_cost), 0) AS postage_cost
        FROM postage_data p
        WHERE NOT EXISTS (
            SELECT 1 FROM customers c WHERE c.customer_number = p.account_code
        )
        GROUP BY p.account_code
        """,
    )
    postage = {
        int(r["account_code"]): {
            "postage_pieces": int(r["postage_pieces"] or 0),
            "postage_cost": round(float(r["postage_cost"] or 0.0), 2),
        }
        for r in cur.fetchall()
        if r["account_code"] is not None
    }

    # Parcel-side unmatched
    cur = conn.execute(
        """
        SELECT br.custom_account_code AS account_code,
               COUNT(br.id) AS parcel_pieces,
               COALESCE(SUM(br.billing_amount), 0) AS parcel_cost
        FROM billing_records br
        WHERE br.custom_account_code IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM customers c WHERE c.customer_number = br.custom_account_code
          )
        GROUP BY br.custom_account_code
        """,
    )
    parcels = {
        int(r["account_code"]): {
            "parcel_pieces": int(r["parcel_pieces"] or 0),
            "parcel_cost": round(float(r["parcel_cost"] or 0.0), 2),
        }
        for r in cur.fetchall()
        if r["account_code"] is not None
    }

    all_codes = sorted(set(postage.keys()) | set(parcels.keys()))
    out: list[dict[str, Any]] = []
    for code in all_codes:
        p = postage.get(code) or {}
        pr = parcels.get(code) or {}
        has_postage = (p.get("postage_pieces") or 0) > 0 or (p.get("postage_cost") or 0.0) > 0.0
        has_parcel = (pr.get("parcel_pieces") or 0) > 0 or (pr.get("parcel_cost") or 0.0) > 0.0
        sources = "both" if (has_postage and has_parcel) else ("postage" if has_postage else "parcels")
        out.append(
            {
                "account_code": int(code),
                "sources": sources,
                "postage_pieces": int(p.get("postage_pieces") or 0),
                "postage_cost": round(float(p.get("postage_cost") or 0.0), 2),
                "parcel_pieces": int(pr.get("parcel_pieces") or 0),
                "parcel_cost": round(float(pr.get("parcel_cost") or 0.0), 2),
            }
        )
    return out


def upsert_customer(
    conn: sqlite3.Connection,
    customer_number: int,
    customer_name: str,
    parent_number: int | None = None,
) -> dict[str, Any]:
    """
    Create or update a customer row.

    - `customer_name` is required (non-empty after trim)
    - `parent_number` is optional; when present it must exist and cannot equal `customer_number`
    - `parent_name` is normalized from the selected parent row
    """
    try:
        cn = int(customer_number)
    except (TypeError, ValueError):
        raise ValueError("customer_number must be an integer")

    name = (customer_name or "").strip()
    if not name:
        raise ValueError("customer_name is required")

    pn: int | None
    if parent_number is None or parent_number == "":
        pn = None
    else:
        try:
            pn = int(parent_number)
        except (TypeError, ValueError):
            raise ValueError("parent_number must be an integer or null")

    if pn is not None and pn == cn:
        raise ValueError("parent_number cannot equal customer_number")

    pname: str | None = None
    if pn is not None:
        prow = conn.execute(
            "SELECT customer_name FROM customers WHERE customer_number = ?",
            (int(pn),),
        ).fetchone()
        if not prow:
            raise ValueError(f"Parent account {pn} does not exist")
        pname = (prow["customer_name"] or "").strip() or f"Account {pn}"

    conn.execute(
        """
        INSERT INTO customers (customer_number, customer_name, parent_number, parent_name)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(customer_number) DO UPDATE SET
            customer_name = excluded.customer_name,
            parent_number = excluded.parent_number,
            parent_name = excluded.parent_name
        """,
        (int(cn), name, pn, pname),
    )
    return {"ok": True, "customer_number": int(cn)}


def postage_scope_where_clause(
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    postage_alias: str = "p",
    customer_alias: str = "c",
) -> tuple[str, list[Any]]:
    """Shared `postage_data` + `customers` filter for dashboard and postage invoice export."""
    pa = postage_alias
    ca = customer_alias
    conditions: list[str] = [f"{pa}.file_date BETWEEN ? AND ?"]
    params: list[Any] = [start_date, end_date]

    if parent_number is not None:
        conditions.append(
            f"({ca}.parent_number = ? OR {ca}.customer_number = ?)"
        )
        params.extend([parent_number, parent_number])
    if customer_number is not None:
        conditions.append(f"{ca}.customer_number = ?")
        params.append(customer_number)

    if not show_parents:
        conditions.append(
            f"""{ca}.customer_number NOT IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )"""
        )
    if not show_main:
        conditions.append(
            f"NOT ({ca}.parent_number IS NULL AND {ca}.parent_name IS NULL)"
        )

    return " AND ".join(conditions), params


def effective_parent_account_for_ws3(conn: sqlite3.Connection, customer_number: int) -> int:
    """Parent account used for WS3 presort reject rollup when filtering by a child or parent."""
    r = conn.execute(
        "SELECT parent_number, customer_number FROM customers WHERE customer_number = ?",
        (int(customer_number),),
    ).fetchone()
    if not r:
        return int(customer_number)
    if r["parent_number"] is not None:
        return int(r["parent_number"])
    return int(r["customer_number"])


def normalize_profit_account_ids(
    conn: sqlite3.Connection,
    raw_ids: list[int],
    *,
    max_ids: int = MAX_PROFIT_ACCOUNT_IDS,
) -> list[int]:
    """
    Dedupe, sort, cap length; keep only IDs that exist in ``customers``.

    Returns the empty list if every input was unknown (caller may treat as error).
    """
    seen: set[int] = set()
    out: list[int] = []
    for x in raw_ids:
        i = int(x)
        if i in seen:
            continue
        seen.add(i)
        row = conn.execute(
            "SELECT 1 FROM customers WHERE customer_number = ?",
            (i,),
        ).fetchone()
        if row:
            out.append(i)
        if len(out) >= max_ids:
            break
    out.sort()
    return out


def parse_profit_account_ids_from_json_list(conn: sqlite3.Connection, items: list[Any]) -> list[int]:
    """
    Parse ``profit_account_ids`` from a JSON array of integers (POST body).

    Raises ``ValueError`` on invalid entries, empty list, unknown customers-only result,
    or more than ``MAX_PROFIT_ACCOUNT_IDS`` distinct values.
    """
    if not items:
        raise ValueError("profit_account_ids must be a non-empty array")
    ids_in: list[int] = []
    for x in items:
        try:
            ids_in.append(int(x))
        except (TypeError, ValueError) as e:
            raise ValueError(f"invalid profit_account_ids entry: {x!r}") from e
    if len(set(ids_in)) > MAX_PROFIT_ACCOUNT_IDS:
        raise ValueError(
            f"profit_account_ids may include at most {MAX_PROFIT_ACCOUNT_IDS} distinct customer numbers"
        )
    norm = normalize_profit_account_ids(conn, ids_in, max_ids=len(ids_in) + 1)
    if not norm:
        raise ValueError("profit_account_ids must include at least one valid customer_number")
    return norm


def parse_profit_accounts_csv(conn: sqlite3.Connection, raw: str | None) -> list[int] | None:
    """
    Parse ``profit_accounts`` query string (comma-separated ints) into normalized IDs.

    Returns ``None`` when ``raw`` is empty. Raises ``ValueError`` on invalid tokens or
    when no normalized IDs remain.
    """
    if raw is None or not str(raw).strip():
        return None
    parts = [p.strip() for p in str(raw).split(",") if p.strip()]
    ids_in: list[int] = []
    for p in parts:
        try:
            ids_in.append(int(p))
        except ValueError as e:
            raise ValueError(f"invalid profit_accounts value: {p!r}") from e
    if len(set(ids_in)) > MAX_PROFIT_ACCOUNT_IDS:
        raise ValueError(
            f"profit_accounts may include at most {MAX_PROFIT_ACCOUNT_IDS} distinct customer numbers"
        )
    norm = normalize_profit_account_ids(conn, ids_in, max_ids=len(ids_in) + 1)
    if not norm:
        raise ValueError("profit_accounts must include at least one valid customer_number")
    return norm


def _ws3_scope_where_clause(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    *,
    profit_account_ids: list[int] | None = None,
    run_alias: str = "r",
    profile_alias: str = "p",
    parent_customer_alias: str = "par",
) -> tuple[str, list[Any]]:
    """
    Shared WHERE clause for WS3 exports/reports (no leading WHERE).

    Scope rules match `query_ws3_presort_reject_count_for_invoice`:
    - Date range filters by `ws3_mail_runs.mail_date`
    - Account scope uses `ws3_profiles.parent_customer_number` joined to `customers` as `par`
    - When `customer_number` is provided, we constrain to the effective parent account.
    - When ``profit_account_ids`` is non-empty, scope is the union of WS3 parents for those accounts
      (via ``effective_parent_account_for_ws3``); single ``parent_number`` / ``customer_number`` are ignored.
    - `show_parents` / `show_main` filters apply to the `customers` row representing the parent account.
    """
    ra = run_alias
    pa = profile_alias
    par = parent_customer_alias

    conditions: list[str] = [f"{ra}.mail_date BETWEEN ? AND ?"]
    params: list[Any] = [start_date, end_date]

    if profit_account_ids:
        parents = sorted(
            {effective_parent_account_for_ws3(conn, int(i)) for i in profit_account_ids}
        )
        if parents:
            ph = ",".join("?" * len(parents))
            conditions.append(f"{pa}.parent_customer_number IN ({ph})")
            params.extend(parents)
    else:
        # Parent scope mirrors postage_scope_where_clause (on the parent account row).
        if parent_number is not None:
            conditions.append(f"({par}.parent_number = ? OR {par}.customer_number = ?)")
            params.extend([parent_number, parent_number])

        # Child scope: constrain to the effective WS3 parent account.
        if customer_number is not None:
            ep = effective_parent_account_for_ws3(conn, int(customer_number))
            conditions.append(f"{pa}.parent_customer_number = ?")
            params.append(ep)

    if not show_parents:
        conditions.append(
            f"""{par}.customer_number NOT IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )"""
        )
    if not show_main:
        conditions.append(f"NOT ({par}.parent_number IS NULL AND {par}.parent_name IS NULL)")

    return " AND ".join(conditions), params


def default_flats_retail_rate() -> float:
    """Fallback 1-oz flats retail when flat_rate_costs has no usable tier."""
    for row in DEFAULT_FLATS_RETAIL_RATES:
        if int(row["weight_not_over_oz"]) == WS3_FLATS_RETAIL_WEIGHT_OZ:
            return float(row["rate_retail"])
    return float(DEFAULT_FLATS_RETAIL_RATES[0]["rate_retail"])


def get_flats_retail_rate(
    conn: sqlite3.Connection, as_of_date: str | None = None
) -> dict[str, Any]:
    """
    First-Class flats retail (1-oz tier) from the dated tariff table.

    Returns {"rate", "tariff_effective_date"}; the latest tariff on or before
    ``as_of_date`` (default today) wins, falling back to the built-in default
    when the table has no usable tier.
    """
    as_of = str(as_of_date) if as_of_date else date.today().isoformat()
    row = conn.execute(
        """
        SELECT rate_retail, effective_date FROM flat_rate_costs
        WHERE CAST(weight_not_over_oz AS INTEGER) = ?
          AND rate_retail IS NOT NULL
          AND (effective_date IS NULL OR effective_date <= ?)
        ORDER BY
            CASE WHEN effective_date IS NULL THEN 1 ELSE 0 END,
            effective_date DESC
        LIMIT 1
        """,
        (WS3_FLATS_RETAIL_WEIGHT_OZ, as_of),
    ).fetchone()
    if row is None:
        return {"rate": default_flats_retail_rate(), "tariff_effective_date": None}
    return {
        "rate": float(row["rate_retail"]),
        "tariff_effective_date": row["effective_date"],
    }


def _ws3_flats_priced_rows_sql(
    where_sql: str,
    where_params: list[Any],
    *,
    customer_discount: float,
    efd_discount: float,
    retail_fallback: float | None,
) -> tuple[str, list[Any]]:
    """
    Relation of WS3 flats rows priced at both layers, for the profit queries.

    Each row carries `retail_rate` (dated 1-oz tariff as of the run's mail
    date), `price_to_customer` (retail - customer discount: what EFD bills the
    end customer) and `price_to_efd` (retail - EFD discount: what the supplier
    bills EFD). ``WS3_FLATS_SINGLE_PIECE_RATE_TYPE`` rows pass through at USPS
    cost on both layers (no margin).
    """
    fallback = (
        float(retail_fallback) if retail_fallback is not None else default_flats_retail_rate()
    )
    inner = f"""
        SELECT
            r.mail_date,
            r.mail_id,
            p.profile_name,
            p.parent_customer_number,
            COALESCE(par.parent_name, par.customer_name) AS parent_customer_name,
            d.id AS detail_id,
            d.customer_code,
            nc.customer_name,
            d.rate_type,
            d.num_pieces,
            d.pcs_rejected,
            d.postage_claimed,
            d.usps_cost_per_piece,
            COALESCE(
                (SELECT f.rate_retail FROM flat_rate_costs f
                 WHERE CAST(f.weight_not_over_oz AS INTEGER) = ?
                   AND f.rate_retail IS NOT NULL
                   AND (f.effective_date IS NULL OR f.effective_date <= r.mail_date)
                 ORDER BY
                     CASE WHEN f.effective_date IS NULL THEN 1 ELSE 0 END,
                     f.effective_date DESC
                 LIMIT 1),
                ?
            ) AS retail_rate
        FROM ws3_mail_detail d
        JOIN ws3_mail_runs r ON r.run_id = d.run_id
        JOIN ws3_profiles p ON p.id = d.profile_id
        JOIN customers par ON par.customer_number = p.parent_customer_number
        JOIN ws3_netsort_customers nc ON nc.customer_code = d.customer_code
        WHERE {where_sql}
          AND d.usps_cost_per_piece IS NOT NULL
          AND d.num_pieces IS NOT NULL
          AND d.num_pieces > 0
    """
    sql = f"""
        SELECT
            e.*,
            CASE WHEN e.rate_type = ? THEN e.usps_cost_per_piece
                 ELSE ROUND(e.retail_rate - ?, 4) END AS price_to_customer,
            CASE WHEN e.rate_type = ? THEN e.usps_cost_per_piece
                 ELSE ROUND(e.retail_rate - ?, 4) END AS price_to_efd
        FROM ({inner}) e
    """
    params: list[Any] = [
        WS3_FLATS_SINGLE_PIECE_RATE_TYPE,
        float(customer_discount),
        WS3_FLATS_SINGLE_PIECE_RATE_TYPE,
        float(efd_discount),
        WS3_FLATS_RETAIL_WEIGHT_OZ,
        fallback,
        *where_params,
    ]
    return sql, params


def query_ws3_flats_profit_detail(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    customer_discount: float,
    efd_discount: float,
    retail_fallback: float | None = None,
    profit_account_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """
    Detail-level WS3 flats profit rows over the date range and account scope.

    Two-layer profit per WS3 sort (rate_type) row, from the dated retail tariff:
      price_to_customer = retail - customer_discount   (EFD -> end customer)
      price_to_efd      = retail - efd_discount        (supplier -> EFD)
      supplier profit/pc = price_to_efd - usps_cost_per_piece
      EFD profit/pc      = price_to_customer - price_to_efd
    ``WS3_FLATS_SINGLE_PIECE_RATE_TYPE`` passes through at USPS cost (no margin).
    Legacy keys (`sell_to_rate`, `profit_per_piece`, `total_profit`) carry the
    combined customer-price margin.
    """
    where_sql, params = _ws3_scope_where_clause(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        profit_account_ids=profit_account_ids,
        run_alias="r",
        profile_alias="p",
        parent_customer_alias="par",
    )
    priced_sql, priced_params = _ws3_flats_priced_rows_sql(
        where_sql,
        params,
        customer_discount=customer_discount,
        efd_discount=efd_discount,
        retail_fallback=retail_fallback,
    )
    cur = conn.execute(
        f"""
        SELECT
            pr.*,
            ROUND(pr.price_to_customer - pr.usps_cost_per_piece, 4) AS profit_per_piece,
            ROUND((pr.price_to_customer - pr.usps_cost_per_piece) * pr.num_pieces, 2) AS total_profit,
            ROUND(pr.price_to_efd - pr.usps_cost_per_piece, 4) AS supplier_profit_per_piece,
            ROUND((pr.price_to_efd - pr.usps_cost_per_piece) * pr.num_pieces, 2) AS supplier_profit_total,
            ROUND(pr.price_to_customer - pr.price_to_efd, 4) AS efd_profit_per_piece,
            ROUND((pr.price_to_customer - pr.price_to_efd) * pr.num_pieces, 2) AS efd_profit_total
        FROM ({priced_sql}) pr
        ORDER BY pr.mail_date, pr.customer_name COLLATE NOCASE, pr.customer_code, pr.detail_id
        """,
        priced_params,
    )
    out: list[dict[str, Any]] = []
    for r in cur.fetchall():
        out.append(
            {
                "mail_date": str(r["mail_date"] or ""),
                "mail_id": str(r["mail_id"] or ""),
                "profile_name": str(r["profile_name"] or ""),
                "parent_customer_number": (
                    int(r["parent_customer_number"])
                    if r["parent_customer_number"] is not None
                    else None
                ),
                "parent_customer_name": str(r["parent_customer_name"] or ""),
                "customer_code": str(r["customer_code"] or ""),
                "customer_name": str(r["customer_name"] or ""),
                "rate_type": str(r["rate_type"] or ""),
                "num_pieces": int(r["num_pieces"] or 0),
                "pcs_rejected": int(r["pcs_rejected"] or 0),
                "postage_claimed": round(float(r["postage_claimed"] or 0.0), 2),
                "usps_cost_per_piece": round(float(r["usps_cost_per_piece"] or 0.0), 4),
                "retail_rate": round(float(r["retail_rate"] or 0.0), 4),
                "price_to_customer": round(float(r["price_to_customer"] or 0.0), 4),
                "price_to_efd": round(float(r["price_to_efd"] or 0.0), 4),
                "supplier_profit_per_piece": round(float(r["supplier_profit_per_piece"] or 0.0), 4),
                "supplier_profit_total": round(float(r["supplier_profit_total"] or 0.0), 2),
                "efd_profit_per_piece": round(float(r["efd_profit_per_piece"] or 0.0), 4),
                "efd_profit_total": round(float(r["efd_profit_total"] or 0.0), 2),
                # Legacy combined-margin keys (customer price vs USPS cost).
                "sell_to_rate": round(float(r["price_to_customer"] or 0.0), 4),
                "profit_per_piece": round(float(r["profit_per_piece"] or 0.0), 4),
                "total_profit": round(float(r["total_profit"] or 0.0), 2),
            }
        )
    return out


def query_ws3_flats_profit_rate_type_summary(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    customer_discount: float,
    efd_discount: float,
    retail_fallback: float | None = None,
    profit_account_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """
    WS3 flats profit summary grouped by `rate_type` and tariff retail rate.

    A date range spanning a rate case yields one row per (rate_type, retail),
    so per-row prices stay exact. Uses weighted average USPS cost per piece.
    ``WS3_FLATS_SINGLE_PIECE_RATE_TYPE`` passes through at USPS cost.
    """
    where_sql, params = _ws3_scope_where_clause(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        profit_account_ids=profit_account_ids,
        run_alias="r",
        profile_alias="p",
        parent_customer_alias="par",
    )
    priced_sql, priced_params = _ws3_flats_priced_rows_sql(
        where_sql,
        params,
        customer_discount=customer_discount,
        efd_discount=efd_discount,
        retail_fallback=retail_fallback,
    )
    cur = conn.execute(
        f"""
        SELECT
            pr.rate_type,
            pr.retail_rate,
            SUM(pr.num_pieces) AS total_pieces,
            ROUND(SUM(pr.usps_cost_per_piece * pr.num_pieces) / NULLIF(SUM(pr.num_pieces), 0), 4)
              AS avg_usps_cost_per_piece,
            ROUND(SUM(pr.price_to_customer * pr.num_pieces) / NULLIF(SUM(pr.num_pieces), 0), 4)
              AS sell_to_rate,
            ROUND(SUM(pr.price_to_efd * pr.num_pieces) / NULLIF(SUM(pr.num_pieces), 0), 4)
              AS avg_price_to_efd,
            ROUND(
                SUM(pr.price_to_customer * pr.num_pieces) / NULLIF(SUM(pr.num_pieces), 0)
                - SUM(pr.usps_cost_per_piece * pr.num_pieces) / NULLIF(SUM(pr.num_pieces), 0),
                4
            ) AS avg_profit_per_piece,
            ROUND(SUM((pr.price_to_customer - pr.usps_cost_per_piece) * pr.num_pieces), 2)
              AS total_profit,
            ROUND(SUM((pr.price_to_efd - pr.usps_cost_per_piece) * pr.num_pieces), 2)
              AS supplier_profit_total,
            ROUND(SUM((pr.price_to_customer - pr.price_to_efd) * pr.num_pieces), 2)
              AS efd_profit_total
        FROM ({priced_sql}) pr
        GROUP BY pr.rate_type, pr.retail_rate
        ORDER BY total_pieces DESC, pr.rate_type, pr.retail_rate
        """,
        priced_params,
    )
    out: list[dict[str, Any]] = []
    for r in cur.fetchall():
        out.append(
            {
                "rate_type": str(r["rate_type"] or ""),
                "retail_rate": round(float(r["retail_rate"] or 0.0), 4),
                "total_pieces": int(r["total_pieces"] or 0),
                "avg_usps_cost_per_piece": (
                    round(float(r["avg_usps_cost_per_piece"]), 4)
                    if r["avg_usps_cost_per_piece"] is not None
                    else None
                ),
                "sell_to_rate": round(float(r["sell_to_rate"] or 0.0), 4),
                "avg_price_to_efd": round(float(r["avg_price_to_efd"] or 0.0), 4),
                "avg_profit_per_piece": (
                    round(float(r["avg_profit_per_piece"]), 4)
                    if r["avg_profit_per_piece"] is not None
                    else None
                ),
                "total_profit": round(float(r["total_profit"] or 0.0), 2),
                "supplier_profit_total": round(float(r["supplier_profit_total"] or 0.0), 2),
                "efd_profit_total": round(float(r["efd_profit_total"] or 0.0), 2),
            }
        )
    return out


def query_ws3_flats_profit_totals(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    customer_discount: float,
    efd_discount: float,
    retail_fallback: float | None = None,
    profit_account_ids: list[int] | None = None,
) -> dict[str, Any]:
    """
    Overall totals for WS3 flats profit over the range/scope.

    ``total_profit`` is the legacy combined margin (customer price - USPS cost);
    ``total_supplier_profit`` / ``total_efd_profit`` split it by layer.
    """
    where_sql, params = _ws3_scope_where_clause(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        profit_account_ids=profit_account_ids,
        run_alias="r",
        profile_alias="p",
        parent_customer_alias="par",
    )
    priced_sql, priced_params = _ws3_flats_priced_rows_sql(
        where_sql,
        params,
        customer_discount=customer_discount,
        efd_discount=efd_discount,
        retail_fallback=retail_fallback,
    )
    row = conn.execute(
        f"""
        SELECT
            COUNT(DISTINCT pr.parent_customer_number) AS parent_accounts,
            COUNT(DISTINCT pr.mail_date) AS run_days,
            COALESCE(SUM(pr.num_pieces), 0) AS total_pieces,
            ROUND(SUM((pr.price_to_customer - pr.usps_cost_per_piece) * pr.num_pieces), 2)
              AS total_profit,
            ROUND(SUM((pr.price_to_efd - pr.usps_cost_per_piece) * pr.num_pieces), 2)
              AS total_supplier_profit,
            ROUND(SUM((pr.price_to_customer - pr.price_to_efd) * pr.num_pieces), 2)
              AS total_efd_profit
        FROM ({priced_sql}) pr
        """,
        priced_params,
    ).fetchone()
    if not row:
        return {
            "parent_accounts": 0,
            "run_days": 0,
            "total_pieces": 0,
            "total_profit": 0.0,
            "total_supplier_profit": 0.0,
            "total_efd_profit": 0.0,
        }
    return {
        "parent_accounts": int(row["parent_accounts"] or 0),
        "run_days": int(row["run_days"] or 0),
        "total_pieces": int(row["total_pieces"] or 0),
        "total_profit": round(float(row["total_profit"] or 0.0), 2),
        "total_supplier_profit": round(float(row["total_supplier_profit"] or 0.0), 2),
        "total_efd_profit": round(float(row["total_efd_profit"] or 0.0), 2),
    }


def query_parcel_profit_totals(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    profit_account_ids: list[int] | None = None,
) -> dict[str, Any]:
    """
    Totals for Parcel Profit block, based on billing_records within the selected date range + scope.

    Uses the same scope/date filters as parcel billing queries (_parcel_billing_filters).
    """
    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        profit_account_ids,
    )
    row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS parcel_count,
            COALESCE(SUM(br.final_postage), 0) AS total_final_postage,
            COALESCE(SUM(br.fully_paid_postage), 0) AS total_fully_paid_postage,
            COALESCE(SUM(br.billing_amount), 0) AS total_billing_amount
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        """,
        params,
    ).fetchone()
    if not row:
        return {
            "parcel_count": 0,
            "total_final_postage": 0.0,
            "total_fully_paid_postage": 0.0,
            "total_billing_amount": 0.0,
        }
    return {
        "parcel_count": int(row["parcel_count"] or 0),
        "total_final_postage": round(float(row["total_final_postage"] or 0.0), 2),
        "total_fully_paid_postage": round(float(row["total_fully_paid_postage"] or 0.0), 2),
        "total_billing_amount": round(float(row["total_billing_amount"] or 0.0), 2),
    }


def query_parcel_customer_price_totals(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    profit_account_ids: list[int] | None = None,
    parcel_customer_discount: float = 0.25,
) -> dict[str, Any]:
    """
    What EFD bills end customers for parcels in scope: per piece,
    max(0, retail - parcel_customer_discount), where retail is the dated
    Priority Mail matrix price (the customer-invoice basis) with
    ``fully_paid_postage`` as fallback when no matrix cell applies.
    """
    disc = max(0.0, float(parcel_customer_discount or 0.0))
    pm_by_day: dict[str, tuple[dict[tuple[int, int], float], dict[int, list[int]]]] = {}

    def _pm_for(ts_raw: Any) -> tuple[dict[tuple[int, int], float], dict[int, list[int]]]:
        d_iso = iso_date_from_billing_timestamp(ts_raw)
        od = d_iso if d_iso is not None else end_date
        if od not in pm_by_day:
            pm_by_day[od] = get_priority_mail_retail_rates(conn, as_of_date=od)
        return pm_by_day[od]

    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        profit_account_ids,
    )
    cur = conn.execute(
        f"""
        SELECT br.zone, br.weight_oz, br.fully_paid_postage, br.time_stamp
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        """,
        params,
    )
    total = 0.0
    priced_count = 0
    fallback_count = 0
    for row in cur:
        priced = compute_retail_cost_for_piece(
            conn,
            weight_oz=row["weight_oz"],
            zone_raw=row["zone"],
            fallback_retail=None,
            pm_rates=_pm_for(row["time_stamp"]),
        )
        retail = priced.get("retail")
        if retail is None:
            fallback_count += 1
            fp = row["fully_paid_postage"]
            if fp is None:
                continue
            retail = float(fp)
        else:
            priced_count += 1
        total += max(0.0, float(retail) - disc)
    return {
        "total_customer_price": round(total, 2),
        "priced_count": priced_count,
        "fallback_count": fallback_count,
        "parcel_customer_discount": disc,
    }


def query_ws3_flats_profit_by_day(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    customer_discount: float,
    efd_discount: float,
    retail_fallback: float | None = None,
    profit_account_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """WS3 flats volume and two-layer profit totals grouped by ``mail_date``."""
    where_sql, params = _ws3_scope_where_clause(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        profit_account_ids=profit_account_ids,
        run_alias="r",
        profile_alias="p",
        parent_customer_alias="par",
    )
    priced_sql, priced_params = _ws3_flats_priced_rows_sql(
        where_sql,
        params,
        customer_discount=customer_discount,
        efd_discount=efd_discount,
        retail_fallback=retail_fallback,
    )
    cur = conn.execute(
        f"""
        SELECT
            pr.mail_date AS d,
            COALESCE(SUM(pr.num_pieces), 0) AS flats_volume,
            ROUND(SUM((pr.price_to_efd - pr.usps_cost_per_piece) * pr.num_pieces), 2)
              AS flats_supplier_profit,
            ROUND(SUM((pr.price_to_customer - pr.price_to_efd) * pr.num_pieces), 2)
              AS flats_efd_profit
        FROM ({priced_sql}) pr
        GROUP BY pr.mail_date
        ORDER BY pr.mail_date
        """,
        priced_params,
    )
    out: list[dict[str, Any]] = []
    for r in cur.fetchall():
        out.append(
            {
                "date": str(r["d"] or ""),
                "flats_volume": int(r["flats_volume"] or 0),
                "flats_supplier_profit": round(float(r["flats_supplier_profit"] or 0.0), 2),
                "flats_efd_profit": round(float(r["flats_efd_profit"] or 0.0), 2),
            }
        )
    return out


def query_parcel_profit_by_day(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    profit_account_ids: list[int] | None = None,
    parcel_fee_per_piece: float = 1.25,
    parcel_customer_discount: float = 0.25,
) -> list[dict[str, Any]]:
    """
    Parcel volume and two-layer profit totals grouped by billing calendar day.

    Supplier/EFD margins use ``parcel_profit_from_raw`` per day (fee + billing − final;
    EFD = customer price − billing − fee), so period totals are the sum of daily rows.
    """
    disc = max(0.0, float(parcel_customer_discount or 0.0))
    fee_pp = max(0.0, float(parcel_fee_per_piece or 0.0))
    pm_by_day: dict[str, tuple[dict[tuple[int, int], float], dict[int, list[int]]]] = {}

    def _pm_for(ts_raw: Any) -> tuple[dict[tuple[int, int], float], dict[int, list[int]]]:
        d_iso = iso_date_from_billing_timestamp(ts_raw)
        od = d_iso if d_iso is not None else end_date
        if od not in pm_by_day:
            pm_by_day[od] = get_priority_mail_retail_rates(conn, as_of_date=od)
        return pm_by_day[od]

    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        profit_account_ids,
    )
    cur = conn.execute(
        f"""
        SELECT br.zone, br.weight_oz, br.fully_paid_postage, br.time_stamp,
               br.final_postage, br.billing_amount
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        """,
        params,
    )

    # Per-day accumulators: count, final, fully_paid, billing, customer_price
    buckets: dict[str, list[float]] = {}
    for row in cur:
        d_iso = iso_date_from_billing_timestamp(row["time_stamp"])
        day = d_iso if d_iso is not None else end_date
        if day not in buckets:
            buckets[day] = [0.0, 0.0, 0.0, 0.0, 0.0]  # count, final, fully, billing, cust_price
        b = buckets[day]
        b[0] += 1.0
        b[1] += float(row["final_postage"] or 0.0)
        b[2] += float(row["fully_paid_postage"] or 0.0)
        b[3] += float(row["billing_amount"] or 0.0)

        priced = compute_retail_cost_for_piece(
            conn,
            weight_oz=row["weight_oz"],
            zone_raw=row["zone"],
            fallback_retail=None,
            pm_rates=_pm_for(row["time_stamp"]),
        )
        retail = priced.get("retail")
        if retail is None:
            fp = row["fully_paid_postage"]
            if fp is None:
                continue
            retail = float(fp)
        b[4] += max(0.0, float(retail) - disc)

    out: list[dict[str, Any]] = []
    for day in sorted(buckets.keys()):
        count, final, fully, billing, cust_price = buckets[day]
        raw = {
            "parcel_count": int(count),
            "total_final_postage": round(final, 2),
            "total_fully_paid_postage": round(fully, 2),
            "total_billing_amount": round(billing, 2),
        }
        computed = parcel_profit_from_raw(
            raw,
            parcel_fee_per_piece=fee_pp,
            customer_price_total=round(cust_price, 2),
        )["computed"]
        out.append(
            {
                "date": day,
                "parcel_volume": int(count),
                "parcel_supplier_profit": round(float(computed["supplier_profit"] or 0.0), 2),
                "parcel_efd_profit": round(float(computed["efd_profit"] or 0.0), 2),
            }
        )
    return out


def query_profit_daily_breakdown(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    customer_discount: float,
    efd_discount: float,
    parcel_fee_per_piece: float = 1.25,
    parcel_customer_discount: float = 0.25,
    retail_fallback: float | None = None,
    profit_account_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """
    One row per calendar day with flats/parcel volumes and EFD/supplier profits.

    Period combined totals should be the sum of these daily rows (day-then-sum).
    Only days with any flats or parcel activity are returned.
    """
    flats = {
        r["date"]: r
        for r in query_ws3_flats_profit_by_day(
            conn,
            start_date,
            end_date,
            parent_number=parent_number,
            customer_number=customer_number,
            show_parents=show_parents,
            show_main=show_main,
            customer_discount=customer_discount,
            efd_discount=efd_discount,
            retail_fallback=retail_fallback,
            profit_account_ids=profit_account_ids,
        )
    }
    parcels = {
        r["date"]: r
        for r in query_parcel_profit_by_day(
            conn,
            start_date,
            end_date,
            parent_number=parent_number,
            customer_number=customer_number,
            show_parents=show_parents,
            show_main=show_main,
            profit_account_ids=profit_account_ids,
            parcel_fee_per_piece=parcel_fee_per_piece,
            parcel_customer_discount=parcel_customer_discount,
        )
    }
    days = sorted(set(flats.keys()) | set(parcels.keys()))
    out: list[dict[str, Any]] = []
    for d in days:
        f = flats.get(d) or {}
        p = parcels.get(d) or {}
        out.append(
            {
                "date": d,
                "flats_volume": int(f.get("flats_volume") or 0),
                "parcel_volume": int(p.get("parcel_volume") or 0),
                "flats_efd_profit": round(float(f.get("flats_efd_profit") or 0.0), 2),
                "parcel_efd_profit": round(float(p.get("parcel_efd_profit") or 0.0), 2),
                "flats_supplier_profit": round(float(f.get("flats_supplier_profit") or 0.0), 2),
                "parcel_supplier_profit": round(float(p.get("parcel_supplier_profit") or 0.0), 2),
            }
        )
    return out


def list_profit_report_parents(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    profit_account_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """
    Distinct parent accounts in the profit-report scope that have flats or parcel
    activity in the date range. Each item: ``parent_number``, ``parent_name``.
    """
    parent_ids: set[int] = set()

    if profit_account_ids:
        parent_ids = {effective_parent_account_for_ws3(conn, int(i)) for i in profit_account_ids}
    elif parent_number is not None:
        parent_ids = {int(parent_number)}
    elif customer_number is not None:
        parent_ids = {effective_parent_account_for_ws3(conn, int(customer_number))}
    else:
        # All parents with WS3 flats activity in range.
        where_sql, params = _ws3_scope_where_clause(
            conn,
            start_date,
            end_date,
            None,
            None,
            show_parents,
            show_main,
            profit_account_ids=None,
            run_alias="r",
            profile_alias="p",
            parent_customer_alias="par",
        )
        for r in conn.execute(
            f"""
            SELECT DISTINCT p.parent_customer_number AS pn
            FROM ws3_mail_detail d
            JOIN ws3_mail_runs r ON r.run_id = d.run_id
            JOIN ws3_profiles p ON p.id = d.profile_id
            JOIN customers par ON par.customer_number = p.parent_customer_number
            WHERE {where_sql}
              AND d.usps_cost_per_piece IS NOT NULL
              AND d.num_pieces IS NOT NULL
              AND d.num_pieces > 0
            """,
            params,
        ):
            if r["pn"] is not None:
                parent_ids.add(int(r["pn"]))

        # Parents with parcel billing activity in range.
        where_sql, params = _parcel_billing_filters(
            conn,
            start_date,
            end_date,
            None,
            None,
            show_parents,
            show_main,
            None,
        )
        for r in conn.execute(
            f"""
            SELECT DISTINCT
                CASE
                    WHEN c.parent_number IS NOT NULL THEN c.parent_number
                    ELSE c.customer_number
                END AS pn
            FROM billing_records br
            LEFT JOIN customers c ON br.custom_account_code = c.customer_number
            WHERE {where_sql}
              AND c.customer_number IS NOT NULL
            """,
            params,
        ):
            if r["pn"] is not None:
                parent_ids.add(int(r["pn"]))

    if not parent_ids:
        return []

    # When scope was explicit (chips / toolbar), keep only parents that still
    # have activity so empty parent sheets are omitted for unused chips.
    if profit_account_ids or parent_number is not None or customer_number is not None:
        active: set[int] = set()
        for pn in parent_ids:
            flats = query_ws3_flats_profit_totals(
                conn,
                start_date,
                end_date,
                parent_number=pn,
                customer_number=None,
                show_parents=show_parents,
                show_main=show_main,
                customer_discount=0.0,
                efd_discount=0.0,
            )
            parcels = query_parcel_profit_totals(
                conn,
                start_date,
                end_date,
                parent_number=pn,
                customer_number=None,
                show_parents=show_parents,
                show_main=show_main,
            )
            if int(flats.get("total_pieces") or 0) > 0 or int(parcels.get("parcel_count") or 0) > 0:
                active.add(pn)
        parent_ids = active

    out: list[dict[str, Any]] = []
    for pn in sorted(parent_ids):
        row = conn.execute(
            "SELECT customer_name FROM customers WHERE customer_number = ?",
            (pn,),
        ).fetchone()
        name = (row["customer_name"] if row else f"Account {pn}") or f"Account {pn}"
        out.append({"parent_number": pn, "parent_name": str(name).strip()})
    out.sort(key=lambda x: (str(x["parent_name"]).lower(), int(x["parent_number"])))
    return out


def parcel_profit_from_raw(
    raw: dict[str, Any],
    *,
    parcel_fee_per_piece: float = 1.25,
    customer_price_total: float | None = None,
    pitney_adjustments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Parcel Profit lines + computed fields from ``query_parcel_profit_totals`` output.

    Two-layer margins:
      supplier profit (Lineage) = billing - final postage + qty x fee
        (the supplier invoices EFD billing + fee and pays USPS final postage)
      EFD profit = customer price total - billing - qty x fee
        (customer price = retail - customer discount; pass ``customer_price_total``
        from ``query_parcel_customer_price_totals``. Falls back to the legacy
        fully-paid-based proxy when not provided.)

    Single-piece full-rate: one parcel with billing, final, and fully-paid totals aligned
    within $0.005 skips the per-piece fee and zeroes both margins.

    ``pitney_adjustments`` (from ``query_pitney_cost_adjustments``) trues up the
    supplier margin against the actual Pitney ledger:
      actual USPS cost = final postage + underpaid - overpaid - refunds
      supplier profit (actual) = billing + fee - actual USPS cost
    The true-up block is omitted when no Pitney data covers the range.
    """
    parcel_count = int(raw.get("parcel_count") or 0)
    total_final_postage = float(raw.get("total_final_postage") or 0.0)
    total_fully_paid_postage = float(raw.get("total_fully_paid_postage") or 0.0)
    total_billing_amount = float(raw.get("total_billing_amount") or 0.0)
    fee_pp = max(0.0, float(parcel_fee_per_piece or 0.0))

    _money_eps = 0.005
    single_full_rate = (
        parcel_count == 1
        and abs(total_billing_amount - total_final_postage) <= _money_eps
        and abs(total_fully_paid_postage - total_billing_amount) <= _money_eps
    )
    if single_full_rate:
        postage_fee = 0.0
        supplier_profit = 0.0
        efd_profit = 0.0
    else:
        postage_fee = round(float(parcel_count) * fee_pp, 2)
        supplier_profit = round(total_billing_amount - total_final_postage + postage_fee, 2)
        if customer_price_total is not None:
            efd_profit = round(float(customer_price_total) - total_billing_amount - postage_fee, 2)
        else:
            efd_profit = round(total_fully_paid_postage - total_billing_amount - postage_fee, 2)

    lines: list[dict[str, Any]] = [
        {"line_no": 1, "label": "Parcel count", "kind": "int", "value": parcel_count},
        {"line_no": 3, "label": "Final Postage total", "kind": "money", "value": round(total_final_postage, 2)},
        {
            "line_no": 4,
            "label": "Fully Paid Postage total",
            "kind": "money",
            "value": round(total_fully_paid_postage, 2),
        },
        {
            "line_no": 5,
            "label": "Billing Amount total",
            "kind": "money",
            "value": round(total_billing_amount, 2),
        },
        {
            "line_no": 6,
            "label": f"Postage fee (qty × ${fee_pp:.2f})",
            "kind": "money",
            "value": postage_fee,
        },
    ]
    if customer_price_total is not None:
        lines.append(
            {
                "line_no": 7,
                "label": "Price to customer total",
                "kind": "money",
                "value": round(float(customer_price_total), 2),
            }
        )
    lines.append(
        {
            "line_no": 8,
            "label": "Supplier (Lineage) Profit",
            "kind": "money",
            "value": supplier_profit,
        }
    )
    lines.append(
        {
            "line_no": 9,
            "label": "EFD Profit",
            "kind": "money",
            "value": efd_profit,
        }
    )

    actual_usps_cost: float | None = None
    supplier_profit_actual: float | None = None
    adj = pitney_adjustments if (pitney_adjustments or {}).get("has_data") else None
    if adj is not None and not single_full_rate:
        refunds = float(adj.get("refund_total") or 0.0)
        underpaid = float(adj.get("underpaid_total") or 0.0)
        overpaid = float(adj.get("overpaid_total") or 0.0)
        actual_usps_cost = round(total_final_postage + underpaid - overpaid - refunds, 2)
        supplier_profit_actual = round(
            total_billing_amount + postage_fee - actual_usps_cost, 2
        )
        lines.extend(
            [
                {
                    "line_no": 10,
                    "label": "Pitney refunds",
                    "kind": "money",
                    "value": round(refunds, 2),
                },
                {
                    "line_no": 11,
                    "label": "Pitney adjustments (underpaid − overpaid)",
                    "kind": "money",
                    "value": round(underpaid - overpaid, 2),
                },
                {
                    "line_no": 12,
                    "label": "Actual USPS cost (per Pitney ledger)",
                    "kind": "money",
                    "value": actual_usps_cost,
                },
                {
                    "line_no": 13,
                    "label": "Supplier (Lineage) Profit — trued-up",
                    "kind": "money",
                    "value": supplier_profit_actual,
                },
            ]
        )

    return {
        "computed": {
            "postage_fee": postage_fee,
            "supplier_profit": supplier_profit,
            # Deprecated alias (older name for the supplier margin).
            "lineage_revenue": supplier_profit,
            "efd_profit": efd_profit,
            "customer_price_total": (
                round(float(customer_price_total), 2) if customer_price_total is not None else None
            ),
            "actual_usps_cost": actual_usps_cost,
            "supplier_profit_actual": supplier_profit_actual,
            "single_full_rate_pass_through": single_full_rate,
        },
        "lines": lines,
    }


PITNEY_PRINT_TYPE = "Postage Print"
PITNEY_REFUND_TYPE = "Postage Refund"
PITNEY_UNDERPAID_TYPE = "Postage Adjustment (Underpaid)"
PITNEY_OVERPAID_TYPE = "Postage Adjustment (Overpaid)"
PITNEY_FUND_TYPE = "Postage Fund"


def query_pitney_reconciliation(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    mismatch_limit: int = 200,
    sample_limit: int = 25,
) -> dict[str, Any]:
    """
    Reconcile the Pitney Detail Transactions ledger against billing_records
    for transactions dated in [start_date, end_date].

    Postage Prints match billing pieces by tracking number
    (pitney tracking_normalized = billing impb_normalized); a matched print's
    amount should equal the piece's final_postage. Refunds and under/overpaid
    adjustments are listed with account attribution where their tracking
    matches a billing piece. Postage Fund deposits are informational only.
    """
    eps = 0.005
    prints = conn.execute(
        """
        WITH pr AS (
            SELECT transaction_id,
                   MIN(transaction_date) AS transaction_date,
                   MAX(amount) AS amount,
                   MAX(tracking_normalized) AS tracking_normalized,
                   MAX(service) AS service
            FROM pitney_transactions
            WHERE transaction_type = ?
              AND transaction_date BETWEEN ? AND ?
            GROUP BY transaction_id
        ),
        bill AS (
            SELECT impb_normalized,
                   COUNT(*) AS n,
                   MIN(final_postage) AS final_postage,
                   MIN(custom_account_code) AS account_code
            FROM billing_records
            WHERE impb_normalized IS NOT NULL
            GROUP BY impb_normalized
        )
        SELECT t.transaction_id, t.transaction_date, t.amount, t.tracking_normalized,
               t.service, b.impb_normalized AS matched_tracking,
               b.final_postage AS billing_final, b.account_code
        FROM pr t
        LEFT JOIN bill b ON b.impb_normalized = t.tracking_normalized
        """,
        (PITNEY_PRINT_TYPE, start_date, end_date),
    ).fetchall()

    print_count = len(prints)
    print_amount = 0.0
    matched = 0
    matched_amount = 0.0
    exact = 0
    mismatches: list[dict[str, Any]] = []
    unmatched_prints: list[dict[str, Any]] = []
    for r in prints:
        amt = float(r["amount"] or 0.0)
        print_amount += amt
        matched_row = r["matched_tracking"] is not None
        if matched_row:
            matched += 1
            matched_amount += amt
            if abs(amt - float(r["billing_final"] or 0.0)) <= eps:
                exact += 1
            elif len(mismatches) < mismatch_limit:
                mismatches.append(
                    {
                        "tracking": r["tracking_normalized"],
                        "transaction_date": r["transaction_date"],
                        "pitney_amount": round(amt, 2),
                        "billing_final_postage": round(float(r["billing_final"] or 0.0), 2),
                        "delta": round(amt - float(r["billing_final"] or 0.0), 2),
                        "account_code": r["account_code"],
                    }
                )
        elif len(unmatched_prints) < sample_limit:
            unmatched_prints.append(
                {
                    "tracking": r["tracking_normalized"],
                    "transaction_date": r["transaction_date"],
                    "amount": round(amt, 2),
                    "service": r["service"],
                }
            )

    prints_without_billing = print_count - matched

    # Billing parcels in the same window with no Pitney print.
    where_sql, params = _parcel_billing_filters(
        conn, start_date, end_date, None, None, True, True, None
    )
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS n
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
          AND (br.impb_normalized IS NULL OR NOT EXISTS (
                SELECT 1 FROM pitney_transactions t
                WHERE t.transaction_type = ?
                  AND t.tracking_normalized = br.impb_normalized))
        """,
        [*params, PITNEY_PRINT_TYPE],
    ).fetchone()
    billing_without_print = int(row["n"] or 0)
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS n
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        """,
        params,
    ).fetchone()
    billing_count = int(row["n"] or 0)

    # One row per adjustment transaction id. Refund lifecycle collapses to its
    # strongest status (ACCEPTED > DENIED > REQUESTED); only ACCEPTED refunds
    # count as money returned.
    adjustments = conn.execute(
        """
        WITH per_tx AS (
            SELECT transaction_id,
                   transaction_type,
                   MIN(transaction_date) AS transaction_date,
                   MAX(amount) AS amount,
                   MAX(tracking_normalized) AS tracking_normalized,
                   MAX(CASE WHEN status = 'ACCEPTED' THEN 1 ELSE 0 END) AS any_accepted,
                   MAX(CASE WHEN status = 'DENIED' THEN 1 ELSE 0 END) AS any_denied
            FROM pitney_transactions
            WHERE transaction_type IN (?, ?, ?)
              AND transaction_date BETWEEN ? AND ?
            GROUP BY transaction_id, transaction_type
        ),
        bill AS (
            SELECT impb_normalized, MIN(custom_account_code) AS account_code
            FROM billing_records
            WHERE impb_normalized IS NOT NULL
            GROUP BY impb_normalized
        )
        SELECT t.*, b.account_code
        FROM per_tx t
        LEFT JOIN bill b ON b.impb_normalized = t.tracking_normalized
        ORDER BY t.transaction_date, t.transaction_id
        """,
        (
            PITNEY_REFUND_TYPE,
            PITNEY_UNDERPAID_TYPE,
            PITNEY_OVERPAID_TYPE,
            start_date,
            end_date,
        ),
    ).fetchall()
    adj_rows: list[dict[str, Any]] = []
    refund_total = refund_pending_total = refund_denied_total = 0.0
    underpaid_total = overpaid_total = 0.0
    for r in adjustments:
        amt = float(r["amount"] or 0.0)
        status = None
        if r["transaction_type"] == PITNEY_REFUND_TYPE:
            if r["any_accepted"]:
                status = "ACCEPTED"
                refund_total += amt
            elif r["any_denied"]:
                status = "DENIED"
                refund_denied_total += amt
            else:
                status = "REQUESTED"
                refund_pending_total += amt
        elif r["transaction_type"] == PITNEY_UNDERPAID_TYPE:
            underpaid_total += amt
        elif r["transaction_type"] == PITNEY_OVERPAID_TYPE:
            overpaid_total += amt
        adj_rows.append(
            {
                "type": r["transaction_type"],
                "status": status,
                "transaction_date": r["transaction_date"],
                "amount": round(amt, 2),
                "tracking": r["tracking_normalized"],
                "account_code": r["account_code"],
                "matched": r["account_code"] is not None,
            }
        )

    funds = conn.execute(
        """
        SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total
        FROM pitney_transactions
        WHERE transaction_type = ? AND transaction_date BETWEEN ? AND ?
        """,
        (PITNEY_FUND_TYPE, start_date, end_date),
    ).fetchone()

    return {
        "start_date": start_date,
        "end_date": end_date,
        "has_data": print_count > 0 or bool(adj_rows) or int(funds["n"] or 0) > 0,
        "prints": {
            "count": print_count,
            "amount": round(print_amount, 2),
            "matched_count": matched,
            "matched_amount": round(matched_amount, 2),
            "exact_amount_matches": exact,
            "amount_mismatches": mismatches,
            "prints_without_billing": prints_without_billing,
            "prints_without_billing_sample": unmatched_prints,
        },
        "billing": {
            "count": billing_count,
            "without_print": billing_without_print,
        },
        "adjustments": {
            "refund_total": round(refund_total, 2),
            "refund_pending_total": round(refund_pending_total, 2),
            "refund_denied_total": round(refund_denied_total, 2),
            "underpaid_total": round(underpaid_total, 2),
            "overpaid_total": round(overpaid_total, 2),
            "rows": adj_rows,
        },
        "funds": {
            "count": int(funds["n"] or 0),
            "total": round(float(funds["total"] or 0.0), 2),
        },
    }


def query_pitney_cost_adjustments(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    *,
    parent_number: int | None = None,
    customer_number: int | None = None,
    show_parents: bool = True,
    show_main: bool = True,
    profit_account_ids: list[int] | None = None,
) -> dict[str, Any]:
    """
    Refund / under- / overpaid totals for the parcel-profit true-up.

    Unscoped requests sum directly by transaction date. Scoped requests count
    only adjustments whose tracking matches an in-scope billing piece (any
    date, since an adjustment can post after the mailing window) and report
    the unattributed remainder.

    Refunds count once per transaction id and only at status ACCEPTED (a
    refund is re-listed at REQUESTED/ACCEPTED/DENIED stages; only acceptance
    returns money). Under/overpaid adjustments count once per transaction id.
    """
    scoped = bool(profit_account_ids) or parent_number is not None or customer_number is not None

    has_row = conn.execute(
        "SELECT 1 FROM pitney_transactions WHERE transaction_date BETWEEN ? AND ? LIMIT 1",
        (start_date, end_date),
    ).fetchone()
    if has_row is None:
        return {
            "has_data": False,
            "refund_total": 0.0,
            "underpaid_total": 0.0,
            "overpaid_total": 0.0,
            "unattributed_count": 0,
            "scoped": scoped,
        }

    scope_join = ""
    scope_params: list[Any] = []
    if scoped:
        # Scope-only billing filter (all dates) for tracking attribution.
        where_sql, params = _parcel_billing_filters(
            conn,
            "0000-01-01",
            "9999-12-31",
            parent_number,
            customer_number,
            show_parents,
            show_main,
            profit_account_ids,
        )
        scope_join = f"""
          AND t.tracking_normalized IN (
              SELECT br.impb_normalized
              FROM billing_records br
              LEFT JOIN customers c ON br.custom_account_code = c.customer_number
              WHERE {where_sql} AND br.impb_normalized IS NOT NULL)
        """
        scope_params = params

    def _per_tx_total(tx_type: str, *, accepted_only: bool, with_scope: bool) -> tuple[float, int]:
        status_sql = "AND t.status = 'ACCEPTED'" if accepted_only else ""
        sq = scope_join if with_scope else ""
        sp = scope_params if with_scope else []
        row = conn.execute(
            f"""
            SELECT COALESCE(SUM(a), 0) AS total, COUNT(*) AS n FROM (
                SELECT MAX(t.amount) AS a
                FROM pitney_transactions t
                WHERE t.transaction_type = ?
                  {status_sql}
                  AND t.transaction_date BETWEEN ? AND ?
                  {sq}
                GROUP BY t.transaction_id
            )
            """,
            [tx_type, start_date, end_date, *sp],
        ).fetchone()
        return float(row["total"] or 0.0), int(row["n"] or 0)

    refunds, n_ref = _per_tx_total(PITNEY_REFUND_TYPE, accepted_only=True, with_scope=scoped)
    underpaid, n_under = _per_tx_total(PITNEY_UNDERPAID_TYPE, accepted_only=False, with_scope=scoped)
    overpaid, n_over = _per_tx_total(PITNEY_OVERPAID_TYPE, accepted_only=False, with_scope=scoped)

    unattributed = 0
    if scoped:
        _, all_ref = _per_tx_total(PITNEY_REFUND_TYPE, accepted_only=True, with_scope=False)
        _, all_under = _per_tx_total(PITNEY_UNDERPAID_TYPE, accepted_only=False, with_scope=False)
        _, all_over = _per_tx_total(PITNEY_OVERPAID_TYPE, accepted_only=False, with_scope=False)
        unattributed = (all_ref + all_under + all_over) - (n_ref + n_under + n_over)

    return {
        "has_data": True,
        "refund_total": round(refunds, 2),
        "underpaid_total": round(underpaid, 2),
        "overpaid_total": round(overpaid, 2),
        "unattributed_count": unattributed,
        "scoped": scoped,
    }


def recompute_ws3_parent_rejects_for_mail_dates(
    conn: sqlite3.Connection, mail_dates: list[str]
) -> None:
    """Rebuild ws3_parent_daily_rejects for each mail_date from detail + profile parent links."""
    for md in mail_dates:
        conn.execute("DELETE FROM ws3_parent_daily_rejects WHERE mail_date = ?", (md,))
        conn.execute(
            """
            INSERT INTO ws3_parent_daily_rejects (mail_date, parent_customer_number, reject_count)
            SELECT r.mail_date, pr.parent_customer_number, COALESCE(SUM(d.pcs_rejected), 0)
            FROM ws3_mail_detail d
            JOIN ws3_profiles pr ON d.profile_id = pr.id
            JOIN ws3_mail_runs r ON d.run_id = r.run_id
            WHERE r.mail_date = ? AND pr.parent_customer_number IS NOT NULL
            GROUP BY r.mail_date, pr.parent_customer_number
            """,
            (md,),
        )


def recompute_ws3_rejects_for_profile(conn: sqlite3.Connection, profile_id: int) -> None:
    cur = conn.execute(
        """
        SELECT DISTINCT r.mail_date
        FROM ws3_mail_detail d
        JOIN ws3_mail_runs r ON d.run_id = r.run_id
        WHERE d.profile_id = ?
        """,
        (int(profile_id),),
    )
    dates = [str(row[0]) for row in cur.fetchall() if row[0]]
    recompute_ws3_parent_rejects_for_mail_dates(conn, dates)


def list_ws3_profiles(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cur = conn.execute(
        """
        SELECT p.id, p.profile_name, p.parent_customer_number, p.reject_fee,
               par.customer_name AS parent_customer_name
        FROM ws3_profiles p
        LEFT JOIN customers par ON par.customer_number = p.parent_customer_number
        ORDER BY p.profile_name COLLATE NOCASE
        """
    )
    out: list[dict[str, Any]] = []
    for r in cur.fetchall():
        rf = r["reject_fee"]
        out.append(
            {
                "id": int(r["id"]),
                "profile_name": r["profile_name"] or "",
                "parent_customer_number": (
                    int(r["parent_customer_number"])
                    if r["parent_customer_number"] is not None
                    else None
                ),
                "parent_customer_name": (r["parent_customer_name"] or "").strip()
                if r["parent_customer_name"]
                else None,
                "reject_fee": round(float(rf), 4) if rf is not None else None,
            }
        )
    return out


def list_ws3_assignment_accounts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """
    All customers, labeled for the UI:

    - **parent** — at least one other account lists this number as `parent_number`.
    - **main** — no child accounts (nothing uses this `customer_number` as `parent_number`).

    Every account is exactly one of these two.
    """
    cur = conn.execute(
        """
        SELECT customer_number, customer_name FROM customers ORDER BY customer_name COLLATE NOCASE
        """
    )
    rows = [dict(r) for r in cur.fetchall()]
    cur = conn.execute(
        """
        SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        """
    )
    parents_of_someone = {int(r[0]) for r in cur.fetchall() if r[0] is not None}

    out: list[dict[str, Any]] = []
    for r in rows:
        cn = int(r["customer_number"])
        nm = (r["customer_name"] or "").strip() or f"Account {cn}"
        kind = "parent" if cn in parents_of_someone else "main"
        out.append(
            {
                "customer_number": cn,
                "customer_name": nm,
                "kind": kind,
            }
        )
    out.sort(
        key=lambda x: (
            0 if x["kind"] == "parent" else 1,
            (x["customer_name"] or "").casefold(),
            x["customer_number"],
        )
    )
    return out


def customer_allowed_for_ws3_assignment(conn: sqlite3.Connection, customer_number: int) -> bool:
    r = conn.execute(
        "SELECT 1 FROM customers WHERE customer_number = ? LIMIT 1",
        (int(customer_number),),
    ).fetchone()
    return r is not None


def update_ws3_profile(
    conn: sqlite3.Connection,
    profile_id: int,
    parent_customer_number: int | None,
    reject_fee: float | None,
) -> dict[str, Any]:
    if parent_customer_number is not None:
        if not customer_allowed_for_ws3_assignment(conn, parent_customer_number):
            raise ValueError(
                "Parent account must be a parent company or a standalone main account (not a child)"
            )
        ex = conn.execute(
            "SELECT 1 FROM customers WHERE customer_number = ?",
            (int(parent_customer_number),),
        ).fetchone()
        if not ex:
            raise ValueError(f"Customer {parent_customer_number} does not exist")
    if reject_fee is not None and reject_fee < 0:
        raise ValueError("reject_fee must be non-negative")
    conn.execute(
        """
        UPDATE ws3_profiles
        SET parent_customer_number = ?, reject_fee = ?
        WHERE id = ?
        """,
        (parent_customer_number, reject_fee, int(profile_id)),
    )
    recompute_ws3_rejects_for_profile(conn, profile_id)
    return {"ok": True, "profile_id": int(profile_id)}


def update_ws3_profile_parent(
    conn: sqlite3.Connection, profile_id: int, parent_customer_number: int | None
) -> dict[str, Any]:
    """Backward-compatible: preserves existing reject_fee."""
    row = conn.execute(
        "SELECT reject_fee FROM ws3_profiles WHERE id = ?", (int(profile_id),)
    ).fetchone()
    if not row:
        raise ValueError(f"Profile {profile_id} not found")
    fee = float(row["reject_fee"]) if row["reject_fee"] is not None else None
    return update_ws3_profile(conn, profile_id, parent_customer_number, fee)


def _ws3_reject_rows_for_postage(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    consolidate: bool,
    remove_zeros: bool,
    hide_costs: bool,
) -> list[dict[str, Any]]:
    """Synthetic postage-shaped rows from ws3_parent_daily_rejects."""
    par = "par"
    conditions_ws3: list[str] = [f"r.mail_date BETWEEN ? AND ?"]
    conditions_post: list[str] = [f"r.file_date BETWEEN ? AND ?"]
    params: list[Any] = [start_date, end_date]

    if parent_number is not None:
        conditions_ws3.append(f"({par}.parent_number = ? OR {par}.customer_number = ?)")
        conditions_post.append(f"({par}.parent_number = ? OR {par}.customer_number = ?)")
        params.extend([parent_number, parent_number])
    if customer_number is not None:
        ep = effective_parent_account_for_ws3(conn, customer_number)
        conditions_ws3.append("r.parent_customer_number = ?")
        conditions_post.append("ep.customer_number = ?")
        params.append(ep)

    if not show_parents:
        conditions_ws3.append(
            f"""{par}.customer_number NOT IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )"""
        )
        conditions_post.append(
            f"""{par}.customer_number NOT IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )"""
        )
    if not show_main:
        conditions_ws3.append(
            f"NOT ({par}.parent_number IS NULL AND {par}.parent_name IS NULL)"
        )
        conditions_post.append(
            f"NOT ({par}.parent_number IS NULL AND {par}.parent_name IS NULL)"
        )

    where_sql = " AND ".join(conditions_ws3)
    where_post_sql = " AND ".join(conditions_post)

    if consolidate:
        sql = f"""
        SELECT r.parent_customer_number,
               SUM(r.reject_count) AS reject_count,
               {par}.customer_name AS par_name,
               {par}.parent_number AS par_parent_number,
               {par}.parent_name AS par_parent_name
        FROM ws3_parent_daily_rejects r
        JOIN customers {par} ON {par}.customer_number = r.parent_customer_number
        WHERE {where_sql}
        GROUP BY r.parent_customer_number, {par}.customer_name, {par}.parent_number, {par}.parent_name
        """
    else:
        sql = f"""
        SELECT r.mail_date, r.parent_customer_number, r.reject_count,
               {par}.customer_name AS par_name,
               {par}.parent_number AS par_parent_number,
               {par}.parent_name AS par_parent_name
        FROM ws3_parent_daily_rejects r
        JOIN customers {par} ON {par}.customer_number = r.parent_customer_number
        WHERE {where_sql}
        """

    cur = conn.execute(sql, params)
    ws3_rows = cur.fetchall()

    # Also pull postage-side presort rejects and roll them up to effective parent account so we can
    # display a single synthetic "Presort rejects" row consistent with WS3.
    # Note: these are informational only and not included in postage totals.
    if consolidate:
        post_sql = f"""
        SELECT ep.customer_number AS parent_customer_number,
               SUM(r.reject_count) AS reject_count,
               ep.customer_name AS par_name,
               ep.parent_number AS par_parent_number,
               ep.parent_name AS par_parent_name
        FROM postage_presort_rejects r
        JOIN customers c ON c.customer_number = r.account_code
        JOIN customers ep ON ep.customer_number = COALESCE(c.parent_number, c.customer_number)
        JOIN customers {par} ON {par}.customer_number = ep.customer_number
        WHERE {where_post_sql}
        GROUP BY ep.customer_number, ep.customer_name, ep.parent_number, ep.parent_name
        """
    else:
        post_sql = f"""
        SELECT r.file_date AS mail_date,
               ep.customer_number AS parent_customer_number,
               SUM(r.reject_count) AS reject_count,
               ep.customer_name AS par_name,
               ep.parent_number AS par_parent_number,
               ep.parent_name AS par_parent_name
        FROM postage_presort_rejects r
        JOIN customers c ON c.customer_number = r.account_code
        JOIN customers ep ON ep.customer_number = COALESCE(c.parent_number, c.customer_number)
        JOIN customers {par} ON {par}.customer_number = ep.customer_number
        WHERE {where_post_sql}
        GROUP BY r.file_date, ep.customer_number, ep.customer_name, ep.parent_number, ep.parent_name
        """
    post_rows = conn.execute(post_sql, params).fetchall()

    # Merge WS3 + postage-derived rows by key.
    merged: dict[tuple[str, int], dict[str, Any]] = {}
    def _key(r: sqlite3.Row) -> tuple[str, int]:
        if consolidate:
            return ("Combined", int(r["parent_customer_number"]))
        return (str(r["mail_date"]), int(r["parent_customer_number"]))

    for r in ws3_rows:
        merged[_key(r)] = dict(r)
    for r in post_rows:
        k = _key(r)
        if k in merged:
            merged[k]["reject_count"] = int(merged[k].get("reject_count") or 0) + int(r["reject_count"] or 0)
        else:
            merged[k] = dict(r)

    raw_rows = list(merged.values())

    oz_keys = [f"oz_{i}" for i in range(14)] + ["oz_13plus"]
    out: list[dict[str, Any]] = []
    for r in raw_rows:
        if consolidate:
            rc = int(r["reject_count"] or 0)
            if remove_zeros and rc == 0:
                continue
            pn = int(r["parent_customer_number"])
            par_name = r["par_name"] or ""
            parent_disp = (r["par_parent_name"] or "").strip() or par_name
            parent_num = (
                int(r["par_parent_number"])
                if r["par_parent_number"] is not None
                else pn
            )
            item: dict[str, Any] = {
                "date": _dashboard_row_date_label(
                    None, consolidate=True, start_date=start_date, end_date=end_date
                ),
                "parent_name": parent_disp,
                "parent_number": parent_num,
                "child_name": par_name,
                "child_number": pn,
                "mail_class": WS3_REJECT_MAIL_CLASS,
                **{k: 0 for k in oz_keys},
                "total_qty": rc,
            }
        else:
            rc = int(r["reject_count"] or 0)
            if remove_zeros and rc == 0:
                continue
            pn = int(r["parent_customer_number"])
            par_name = r["par_name"] or ""
            parent_disp = (r["par_parent_name"] or "").strip() or par_name
            parent_num = (
                int(r["par_parent_number"])
                if r["par_parent_number"] is not None
                else pn
            )
            fd = r["mail_date"]
            date_str = str(fd) if fd is not None else ""
            item = {
                "date": date_str,
                "parent_name": parent_disp,
                "parent_number": parent_num,
                "child_name": par_name,
                "child_number": pn,
                "mail_class": WS3_REJECT_MAIL_CLASS,
                **{k: 0 for k in oz_keys},
                "total_qty": rc,
            }
        if not hide_costs:
            item["total_cost"] = 0.0
            item["metered_cost"] = 0.0
            item["retail_cost"] = 0.0
        out.append(item)

    out.sort(
        key=lambda x: (
            x["date"] == "Combined",
            str(x["date"]),
            (x["parent_name"] or "").casefold(),
            (x["child_name"] or "").casefold(),
            (x["mail_class"] or "").casefold(),
        )
    )
    return out


def backfill_postage_uplift_othercls_1120_as_presort_rejects(
    conn: sqlite3.Connection,
    *,
    start_date: str = "2026-04-20",
    end_date: str = "2026-04-25",
    source: str = "bm_uplift_1120_othercls_backfill",
) -> dict[str, int]:
    """
    Data repair:
    Move bogus BM/DM uplift rows (OtherCls @ 1120 oz) out of `postage_data` and into
    `postage_presort_rejects` for the specified date range.
    """
    cur = conn.cursor()
    hits = cur.execute(
        """
        SELECT file_date, account_code, SUM(pieces) AS pcs, COUNT(*) AS row_count
        FROM postage_data
        WHERE file_date BETWEEN ? AND ?
          AND UPPER(mail_class) = 'OTHERCLS'
          AND weight_oz = 1120.0
        GROUP BY file_date, account_code
        """,
        (start_date, end_date),
    ).fetchall()

    moved_rejects = 0
    deleted_rows = 0
    for r in hits:
        fd = str(r["file_date"])
        acct = int(r["account_code"])
        pcs = int(r["pcs"] or 0)
        if pcs > 0:
            record_postage_presort_rejects(
                conn,
                file_date=fd,
                account_code=acct,
                reject_count=pcs,
                source=source,
                import_id=None,
            )
            moved_rejects += pcs
        cur.execute(
            """
            DELETE FROM postage_data
            WHERE file_date = ?
              AND account_code = ?
              AND UPPER(mail_class) = 'OTHERCLS'
              AND weight_oz = 1120.0
            """,
            (fd, acct),
        )
        deleted_rows += int(cur.rowcount or 0)

    return {
        "groups_touched": int(len(hits)),
        "postage_rows_deleted": int(deleted_rows),
        "reject_pieces_moved": int(moved_rejects),
    }


def _allocate_presort_rejects_into_efd_rows(
    rows: list[dict[str, Any]],
    *,
    hide_costs: bool,
    remove_zeros: bool,
) -> list[dict[str, Any]]:
    """
    Transform postage dashboard rows in-memory:
    - Take daily presort rejects (mail_class == WS3_REJECT_MAIL_CLASS) per (date, parent_number)
    - Allocate them across that day's INVOICE_EFD_FLAT_MAIL_CLASS rows (child × oz) proportional
      to `1CA5DFlt` piece volume for that day.
    - Subtract allocated pieces from the `1CA5DFlt` row(s)
    - Add new synthetic rows mail_class == WS3_REJECT_ALLOCATED_MAIL_CLASS with allocated buckets
    - Remove the original single presort reject row when fully allocated; keep remainder (if any).
    """
    oz_keys = [f"oz_{i}" for i in range(14)] + ["oz_13plus"]
    efd_cls = INVOICE_EFD_FLAT_MAIL_CLASS

    # Index key info for quick lookup.
    rejects_by_key: dict[tuple[str, int], int] = {}
    for r in rows:
        if str(r.get("mail_class") or "") != WS3_REJECT_MAIL_CLASS:
            continue
        date = str(r.get("date") or "")
        if not date or date == "Combined":
            continue
        pn = int(r.get("parent_number") or 0)
        if pn <= 0:
            continue
        rejects_by_key[(date, pn)] = rejects_by_key.get((date, pn), 0) + int(
            r.get("total_qty") or 0
        )

    if not rejects_by_key:
        return rows

    # Build a mapping from (date, parent, child) -> row index for EFD class.
    efd_row_idx_by_key: dict[tuple[str, int, int], int] = {}
    for idx, r in enumerate(rows):
        if str(r.get("mail_class") or "") != efd_cls:
            continue
        date = str(r.get("date") or "")
        if not date or date == "Combined":
            continue
        pn = int(r.get("parent_number") or 0)
        cn = int(r.get("child_number") or 0)
        if pn <= 0 or cn <= 0:
            continue
        efd_row_idx_by_key[(date, pn, cn)] = idx

    allocated_rows: list[dict[str, Any]] = []
    updated_reject_rows: dict[tuple[str, int], int] = {}

    for (date, pn), rej_total in rejects_by_key.items():
        if rej_total <= 0:
            continue

        # Collect cell weights: one entry per (child, oz) with weight = existing efd pieces.
        cells: list[tuple[int, int, int]] = []  # (child, oz, existing_qty)
        for (d, p, child), idx in efd_row_idx_by_key.items():
            if d != date or p != pn:
                continue
            r = rows[idx]
            for oz in range(1, 14):
                q = int(r.get(f"oz_{oz}") or 0)
                if q > 0:
                    cells.append((child, oz, q))

        if not cells:
            # Nothing to allocate against: keep the original reject row as-is.
            continue

        max_alloc = sum(q for _, _, q in cells)
        alloc_total = min(int(rej_total), int(max_alloc))
        remainder = int(rej_total) - int(alloc_total)

        weights = [float(q) for _, _, q in cells]
        amounts = allocate_integer_proportional(int(alloc_total), weights)

        alloc_by_child: dict[int, dict[int, int]] = {}
        for (child, oz, _), amt in zip(cells, amounts):
            a = int(amt or 0)
            if a <= 0:
                continue
            alloc_by_child.setdefault(child, {})[oz] = alloc_by_child.setdefault(child, {}).get(
                oz, 0
            ) + a

        # Apply subtraction to EFD rows and build allocated synthetic rows.
        for child, by_oz in alloc_by_child.items():
            idx = efd_row_idx_by_key.get((date, pn, child))
            if idx is None:
                continue
            base = rows[idx]
            child_alloc_total = 0
            for oz, a in by_oz.items():
                child_alloc_total += int(a)
                k = f"oz_{int(oz)}"
                base[k] = int(base.get(k) or 0) - int(a)
            base["total_qty"] = int(base.get("total_qty") or 0) - int(child_alloc_total)

            # Construct allocated row with the same grouping keys.
            item: dict[str, Any] = {
                "date": date,
                "parent_name": base.get("parent_name"),
                "parent_number": pn,
                "child_name": base.get("child_name"),
                "child_number": child,
                "mail_class": WS3_REJECT_ALLOCATED_MAIL_CLASS,
                **{k: 0 for k in oz_keys},
                "total_qty": int(child_alloc_total),
            }
            for oz, a in by_oz.items():
                item[f"oz_{int(oz)}"] = int(a)
            if not hide_costs:
                item["total_cost"] = 0.0
                item["metered_cost"] = 0.0
                item["retail_cost"] = 0.0
            if not (remove_zeros and all(int(item.get(k) or 0) == 0 for k in oz_keys)):
                allocated_rows.append(item)

        # Record what happens to the original reject row.
        if remainder > 0:
            updated_reject_rows[(date, pn)] = remainder
        else:
            updated_reject_rows[(date, pn)] = 0

    # Rebuild row list:
    # - drop allocated-away reject rows
    # - keep remainder reject rows (adjusted)
    # - drop any EFD rows that went to all-zero when remove_zeros is set
    out: list[dict[str, Any]] = []
    for r in rows:
        mc = str(r.get("mail_class") or "")
        date = str(r.get("date") or "")
        pn = int(r.get("parent_number") or 0)
        if mc == WS3_REJECT_MAIL_CLASS and date and date != "Combined" and pn > 0:
            if (date, pn) in updated_reject_rows:
                rem = int(updated_reject_rows[(date, pn)] or 0)
                if rem <= 0:
                    continue
                # Keep the row, but update count.
                r2 = dict(r)
                r2["total_qty"] = rem
                out.append(r2)
                continue
        if remove_zeros and mc == efd_cls:
            if all(int(r.get(f"oz_{i}") or 0) == 0 for i in range(14)) and int(
                r.get("oz_13plus") or 0
            ) == 0:
                continue
        out.append(r)

    out.extend(allocated_rows)
    return out


def _dashboard_row_date_label(
    file_date: Any,
    *,
    consolidate: bool,
    start_date: str,
    end_date: str,
) -> str:
    """Label for a postage/parcel dashboard row date.

    A one-day range never uses Combined — there is nothing to collapse, and Combined
    blocks row edit (edit APIs need a real mail date).
    """
    if start_date and start_date == end_date:
        raw = str(file_date) if file_date is not None else ""
        if raw and raw not in ("Combined", "COMBINED"):
            return raw
        return start_date
    if consolidate or file_date is None or str(file_date) in ("Combined", "COMBINED"):
        return "Combined"
    return str(file_date)


def query_postage(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    consolidate: bool,
    remove_zeros: bool,
    hide_costs: bool,
    kc_presort: bool = False,
    efd: bool = False,
    allocate_presort_rejects: bool = False,
) -> dict[str, Any]:
    _ = efd  # reserved for future reporting checks
    date_sel = "p.file_date" if not consolidate else "NULL"
    date_group = "p.file_date, " if not consolidate else ""
    order_date = "p.file_date, " if not consolidate else ""

    where_sql, params = postage_scope_where_clause(
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
    )

    kc_in = "(" + ",".join(f"'{c}'" for c in KC_PRESORT_METERED_MAIL_CLASSES_UPPER) + ")"
    eligible_qty_cond = "(p.weight_oz IS NULL OR p.weight_oz <= 13)"
    if kc_presort:
        eligible_qty_cond = (
            f"({eligible_qty_cond} OR (p.weight_oz > 13 AND UPPER(p.mail_class) IN {kc_in}))"
        )
        oz_13plus_sel = f"SUM(CASE WHEN (p.weight_oz > 13 AND UPPER(p.mail_class) IN {kc_in}) THEN p.pieces ELSE 0 END) AS oz_13plus"
    else:
        oz_13plus_sel = "0 AS oz_13plus"

    flat_weight_sql = "CAST(ROUND(p.weight_oz) AS INTEGER)"
    flat_as_of_sql = "p.file_date"
    frc_match = _flat_rate_tier_match_sql(
        "frc", weight_sql=flat_weight_sql, as_of_sql=flat_as_of_sql
    )
    fret_match = _flat_rate_tier_match_sql(
        "fret", weight_sql=flat_weight_sql, as_of_sql=flat_as_of_sql
    )

    sql = f"""
    SELECT
        {date_sel} AS file_date,
        COALESCE(c.parent_name, c.customer_name) AS parent_name,
        COALESCE(c.parent_number, c.customer_number) AS parent_number,
        c.customer_name AS child_name,
        c.customer_number AS child_number,
        p.mail_class,
        SUM(CASE WHEN p.weight_oz = 0  THEN p.pieces ELSE 0 END) AS oz_0,
        SUM(CASE WHEN p.weight_oz = 1  THEN p.pieces ELSE 0 END) AS oz_1,
        SUM(CASE WHEN p.weight_oz = 2  THEN p.pieces ELSE 0 END) AS oz_2,
        SUM(CASE WHEN p.weight_oz = 3  THEN p.pieces ELSE 0 END) AS oz_3,
        SUM(CASE WHEN p.weight_oz = 4  THEN p.pieces ELSE 0 END) AS oz_4,
        SUM(CASE WHEN p.weight_oz = 5  THEN p.pieces ELSE 0 END) AS oz_5,
        SUM(CASE WHEN p.weight_oz = 6  THEN p.pieces ELSE 0 END) AS oz_6,
        SUM(CASE WHEN p.weight_oz = 7  THEN p.pieces ELSE 0 END) AS oz_7,
        SUM(CASE WHEN p.weight_oz = 8  THEN p.pieces ELSE 0 END) AS oz_8,
        SUM(CASE WHEN p.weight_oz = 9  THEN p.pieces ELSE 0 END) AS oz_9,
        SUM(CASE WHEN p.weight_oz = 10 THEN p.pieces ELSE 0 END) AS oz_10,
        SUM(CASE WHEN p.weight_oz = 11 THEN p.pieces ELSE 0 END) AS oz_11,
        SUM(CASE WHEN p.weight_oz = 12 THEN p.pieces ELSE 0 END) AS oz_12,
        SUM(CASE WHEN p.weight_oz = 13 THEN p.pieces ELSE 0 END) AS oz_13,
        {oz_13plus_sel},
        SUM(CASE WHEN {eligible_qty_cond} THEN p.pieces ELSE 0 END) AS total_qty,
        SUM(CASE WHEN {eligible_qty_cond} THEN
                 CASE
                   WHEN p.mail_class IN {POSTAGE_INVOICE_FLAT_MAIL_SQL_IN}
                        AND p.mail_class <> '{INVOICE_EFD_FLAT_MAIL_CLASS}'
                        AND CAST(ROUND(p.weight_oz) AS INTEGER) BETWEEN 1 AND 13
                        AND COALESCE(frc.rate_retail, 0) > 0
                   THEN p.pieces * frc.rate_retail
                   ELSE p.total_cost
                 END
            ELSE 0 END) AS total_cost,
        SUM(CASE WHEN {eligible_qty_cond}
                 AND p.mail_class IN {POSTAGE_INVOICE_FLAT_MAIL_SQL_IN}
                 AND CAST(ROUND(p.weight_oz) AS INTEGER) BETWEEN 1 AND 13
                 AND COALESCE(fret.rate_retail, 0) > 0
            THEN p.pieces * fret.rate_retail
            ELSE 0 END) AS retail_cost
    FROM postage_data p
    JOIN customers c ON p.account_code = c.customer_number
    LEFT JOIN flat_rate_costs frc
      ON p.mail_class IN {POSTAGE_INVOICE_FLAT_MAIL_SQL_IN}
     AND p.mail_class <> '{INVOICE_EFD_FLAT_MAIL_CLASS}'
     AND {flat_weight_sql} BETWEEN 1 AND 13
     AND {frc_match}
    LEFT JOIN flat_rate_costs fret
      ON p.mail_class IN {POSTAGE_INVOICE_FLAT_MAIL_SQL_IN}
     AND {flat_weight_sql} BETWEEN 1 AND 13
     AND {fret_match}
    WHERE {where_sql}
    GROUP BY {date_group}c.customer_number, p.mail_class
    ORDER BY {order_date}parent_name, c.customer_name, p.mail_class
    """

    cur = conn.execute(sql, params)
    rows_raw = [dict(r) for r in cur.fetchall()]

    rows: list[dict[str, Any]] = []

    for r in rows_raw:
        oz_keys = [f"oz_{i}" for i in range(14)] + ["oz_13plus"]
        oz_vals = {k: int(r[k] or 0) for k in oz_keys}
        tq = int(r["total_qty"] or 0)
        tc = float(r["total_cost"] or 0.0)
        trc = float(r.get("retail_cost") or 0.0)

        if remove_zeros and all(v == 0 for v in oz_vals.values()):
            continue

        fd = r["file_date"]
        date_str = _dashboard_row_date_label(
            fd, consolidate=consolidate, start_date=start_date, end_date=end_date
        )

        item: dict[str, Any] = {
            "date": date_str,
            "parent_name": r["parent_name"],
            "parent_number": r["parent_number"],
            "child_name": r["child_name"],
            "child_number": r["child_number"],
            "mail_class": r["mail_class"],
            **oz_vals,
            "total_qty": tq,
        }
        if not hide_costs:
            tc_r = round(tc, 2)
            tr_r = round(trc, 2)
            item["total_cost"] = tc_r
            item["metered_cost"] = tc_r
            item["retail_cost"] = tr_r
        rows.append(item)

    rej_rows = _ws3_reject_rows_for_postage(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        consolidate,
        remove_zeros,
        hide_costs,
    )
    for rj in rej_rows:
        rows.append(rj)
        # Presort rejects are informational only; do not add to total_pieces (already metered).

    if allocate_presort_rejects and not consolidate:
        rows = _allocate_presort_rejects_into_efd_rows(
            rows, hide_costs=hide_costs, remove_zeros=remove_zeros
        )

    rows.sort(
        key=lambda x: (
            x["date"] == "Combined",
            str(x["date"]),
            (x["parent_name"] or "").casefold(),
            (x["child_name"] or "").casefold(),
            (x["mail_class"] or "").casefold(),
        )
    )

    def _is_informational(r: dict[str, Any]) -> bool:
        return str(r.get("mail_class") or "") == WS3_REJECT_MAIL_CLASS

    total_pieces = sum(int(r.get("total_qty") or 0) for r in rows if not _is_informational(r))
    out: dict[str, Any] = {"total_records": len(rows), "total_pieces": total_pieces, "rows": rows}
    if not hide_costs:
        total_cost_sum = sum(
            float(r.get("total_cost") or 0.0) for r in rows if not _is_informational(r)
        )
        total_retail_sum = sum(
            float(r.get("retail_cost") or 0.0) for r in rows if not _is_informational(r)
        )
        out["total_cost"] = round(total_cost_sum, 2)
        out["total_metered_cost"] = round(total_cost_sum, 2)
        out["total_retail_cost"] = round(total_retail_sum, 2)
    return out


def get_postage_row_details(
    conn: sqlite3.Connection,
    file_date: str,
    account_code: int,
    mail_class: str,
) -> list[dict[str, Any]]:
    """
    Underlying `postage_data` records for one dashboard row: date × account × mail_class.
    Returned rows include ids for audit/merge operations.
    """
    cur = conn.execute(
        """
        SELECT id, import_id, file_date, account_code, mail_class, weight_oz, pieces, total_cost, unmatched_account
        FROM postage_data
        WHERE file_date = ?
          AND account_code = ?
          AND mail_class = ?
        ORDER BY weight_oz ASC
        """,
        (file_date, int(account_code), str(mail_class)),
    )
    out: list[dict[str, Any]] = []
    for r in cur.fetchall():
        out.append(
            {
                "id": int(r["id"]),
                "import_id": int(r["import_id"]),
                "file_date": str(r["file_date"]),
                "account_code": int(r["account_code"]),
                "mail_class": str(r["mail_class"]),
                "weight_oz": float(r["weight_oz"]),
                "pieces": int(r["pieces"] or 0),
                "total_cost": round(float(r["total_cost"] or 0.0), 2),
                "unmatched_account": int(r["unmatched_account"] or 0),
            }
        )
    return out


def _scale_total_cost(old_cost: float, old_pieces: int, new_pieces: int) -> float:
    if old_pieces > 0:
        return float(old_cost) * (float(new_pieces) / float(old_pieces))
    if new_pieces == 0:
        return 0.0
    return float(old_cost)


def _customer_exists(conn: sqlite3.Connection, customer_number: int) -> bool:
    r = conn.execute(
        "SELECT 1 FROM customers WHERE customer_number = ? LIMIT 1", (int(customer_number),)
    ).fetchone()
    return r is not None


def preview_postage_row_update(
    conn: sqlite3.Connection,
    file_date: str,
    from_account_code: int,
    mail_class: str,
    to_account_code: int,
    pieces_by_id: dict[str, Any] | None,
) -> dict[str, Any]:
    rows = get_postage_row_details(conn, file_date, from_account_code, mail_class)
    if not rows:
        return {"ok": True, "rows": [], "summary": {"source_rows": 0, "updated": 0, "merged": 0}}

    if pieces_by_id is None:
        pieces_by_id = {}

    # Validate pieces_by_id early
    normalized_pieces: dict[int, int] = {}
    for k, v in pieces_by_id.items():
        try:
            pid = int(k)
            pv = int(v)
        except (TypeError, ValueError):
            continue
        if pv < 0:
            raise ValueError("pieces cannot be negative")
        normalized_pieces[pid] = pv

    to_unmatched = 0 if _customer_exists(conn, to_account_code) else 1

    lines: list[dict[str, Any]] = []
    merged = 0
    updated = 0

    for r in rows:
        src_id = int(r["id"])
        old_p = int(r["pieces"])
        old_c = float(r["total_cost"] or 0.0)
        new_p = int(normalized_pieces.get(src_id, old_p))
        new_c = _scale_total_cost(old_c, old_p, new_p)

        dest = conn.execute(
            """
            SELECT id, pieces, total_cost
            FROM postage_data
            WHERE import_id = ?
              AND file_date = ?
              AND account_code = ?
              AND mail_class = ?
              AND weight_oz = ?
            LIMIT 1
            """,
            (
                int(r["import_id"]),
                file_date,
                int(to_account_code),
                mail_class,
                float(r["weight_oz"]),
            ),
        ).fetchone()
        if dest and int(dest["id"]) != src_id:
            merged += 1
            action = "merged"
            dest_id = int(dest["id"])
            dest_old_p = int(dest["pieces"] or 0)
            dest_old_c = float(dest["total_cost"] or 0.0)
            dest_new_p = dest_old_p + new_p
            dest_new_c = dest_old_c + new_c
        else:
            updated += 1
            action = "updated"
            dest_id = None
            dest_old_p = None
            dest_old_c = None
            dest_new_p = None
            dest_new_c = None

        lines.append(
            {
                "source_postage_id": src_id,
                "import_id": int(r["import_id"]),
                "weight_oz": float(r["weight_oz"]),
                "old_account_code": int(from_account_code),
                "new_account_code": int(to_account_code),
                "old_pieces": old_p,
                "new_pieces": new_p,
                "old_total_cost": round(old_c, 2),
                "new_total_cost": round(new_c, 2),
                "action": action,
                "dest_postage_id": dest_id,
                "dest_before": (
                    None
                    if dest_id is None
                    else {
                        "old_pieces": dest_old_p,
                        "old_total_cost": round(dest_old_c, 2),
                        "new_pieces": dest_new_p,
                        "new_total_cost": round(dest_new_c, 2),
                    }
                ),
            }
        )

    return {
        "ok": True,
        "to_unmatched_account": to_unmatched,
        "rows": lines,
        "summary": {
            "source_rows": len(rows),
            "updated": updated,
            "merged": merged,
        },
    }


def apply_postage_row_update(
    conn: sqlite3.Connection,
    file_date: str,
    from_account_code: int,
    mail_class: str,
    to_account_code: int,
    pieces_by_id: dict[str, Any] | None,
    reason: str | None = None,
) -> dict[str, Any]:
    preview = preview_postage_row_update(
        conn,
        file_date=file_date,
        from_account_code=from_account_code,
        mail_class=mail_class,
        to_account_code=to_account_code,
        pieces_by_id=pieces_by_id,
    )
    lines = preview.get("rows") or []
    to_unmatched = int(preview.get("to_unmatched_account") or 0)

    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO postage_edits (file_date, from_account_code, to_account_code, mail_class, reason, merged_rows, updated_rows)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            file_date,
            int(from_account_code),
            int(to_account_code),
            str(mail_class),
            (reason or "").strip() or None,
            int(preview["summary"]["merged"]),
            int(preview["summary"]["updated"]),
        ),
    )
    edit_id = int(cur.lastrowid)

    merged_count = 0
    updated_count = 0

    for ln in lines:
        src_id = int(ln["source_postage_id"])
        new_p = int(ln["new_pieces"])
        new_c = float(ln["new_total_cost"] or 0.0)
        dest_id = ln.get("dest_postage_id")

        # Grab current source snapshot for audit
        src = cur.execute(
            """
            SELECT account_code, weight_oz, pieces, total_cost, import_id
            FROM postage_data
            WHERE id = ?
            """,
            (src_id,),
        ).fetchone()
        if not src:
            continue

        old_acc = int(src["account_code"])
        woz = float(src["weight_oz"])
        old_p = int(src["pieces"] or 0)
        old_c = float(src["total_cost"] or 0.0)
        imp_id = int(src["import_id"])

        if dest_id is not None:
            dest_id_int = int(dest_id)
            dest = cur.execute(
                "SELECT pieces, total_cost FROM postage_data WHERE id = ?",
                (dest_id_int,),
            ).fetchone()
            if not dest:
                # Fallback: treat as non-merge
                cur.execute(
                    """
                    UPDATE postage_data
                    SET account_code = ?, pieces = ?, total_cost = ?, unmatched_account = ?
                    WHERE id = ?
                    """,
                    (int(to_account_code), new_p, float(new_c), to_unmatched, src_id),
                )
                updated_count += 1
                action = "updated"
                dest_id_int = None
                new_acc = int(to_account_code)
                final_p = new_p
                final_c = float(new_c)
            else:
                dest_old_p = int(dest["pieces"] or 0)
                dest_old_c = float(dest["total_cost"] or 0.0)
                dest_new_p = dest_old_p + new_p
                dest_new_c = dest_old_c + float(new_c)
                cur.execute(
                    """
                    UPDATE postage_data
                    SET pieces = ?, total_cost = ?, unmatched_account = ?
                    WHERE id = ?
                    """,
                    (dest_new_p, dest_new_c, to_unmatched, dest_id_int),
                )
                cur.execute("DELETE FROM postage_data WHERE id = ?", (src_id,))
                merged_count += 1
                action = "merged"
                new_acc = int(to_account_code)
                final_p = new_p
                final_c = float(new_c)
        else:
            # Guard uniqueness: if an identical dest row appeared between preview and apply, merge it now.
            dest = cur.execute(
                """
                SELECT id, pieces, total_cost
                FROM postage_data
                WHERE import_id = ?
                  AND file_date = ?
                  AND account_code = ?
                  AND mail_class = ?
                  AND weight_oz = ?
                LIMIT 1
                """,
                (imp_id, file_date, int(to_account_code), str(mail_class), woz),
            ).fetchone()
            if dest and int(dest["id"]) != src_id:
                dest_id_int = int(dest["id"])
                dest_old_p = int(dest["pieces"] or 0)
                dest_old_c = float(dest["total_cost"] or 0.0)
                dest_new_p = dest_old_p + new_p
                dest_new_c = dest_old_c + float(new_c)
                cur.execute(
                    """
                    UPDATE postage_data
                    SET pieces = ?, total_cost = ?, unmatched_account = ?
                    WHERE id = ?
                    """,
                    (dest_new_p, dest_new_c, to_unmatched, dest_id_int),
                )
                cur.execute("DELETE FROM postage_data WHERE id = ?", (src_id,))
                merged_count += 1
                action = "merged"
                dest_id_int = dest_id_int
            else:
                cur.execute(
                    """
                    UPDATE postage_data
                    SET account_code = ?, pieces = ?, total_cost = ?, unmatched_account = ?
                    WHERE id = ?
                    """,
                    (int(to_account_code), new_p, float(new_c), to_unmatched, src_id),
                )
                updated_count += 1
                action = "updated"
                dest_id_int = None

            new_acc = int(to_account_code)
            final_p = new_p
            final_c = float(new_c)

        cur.execute(
            """
            INSERT INTO postage_edit_lines (
                edit_id, source_postage_id, dest_postage_id, action, weight_oz,
                old_account_code, new_account_code, old_pieces, new_pieces, old_total_cost, new_total_cost
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                edit_id,
                src_id,
                int(dest_id_int) if dest_id_int is not None else None,
                action,
                woz,
                old_acc,
                new_acc,
                old_p,
                final_p,
                float(old_c),
                float(final_c),
            ),
        )

    return {
        "ok": True,
        "edit_id": edit_id,
        "summary": {"updated": updated_count, "merged": merged_count},
    }


def _parse_lb_bucket_editor_key(key: str) -> int | None:
    try:
        b = int(key)
    except (TypeError, ValueError):
        return None
    if 1 <= b <= 11:
        return b
    return None


def _fetch_billing_records_for_parcel_row(
    conn: sqlite3.Connection,
    bill_date: str,
    account_code: int,
    mail_class: str,
    zone: str | None,
) -> list[dict[str, Any]]:
    """Billing rows matching one parcels dashboard row (one piece per record)."""
    ts_date = _billing_ts_date_sql("br.time_stamp")
    zone_s = zone if zone is not None else ""
    cur = conn.execute(
        f"""
        SELECT br.id, br.weight_oz, br.billing_amount, br.custom_account_code
        FROM billing_records br
        WHERE {ts_date} = ?
          AND br.custom_account_code = ?
          AND br.usps_mail_class = ?
          AND COALESCE(br.zone, '') = ?
          AND br.weight_oz IS NOT NULL AND br.weight_oz > 0
        ORDER BY br.id
        """,
        (bill_date, int(account_code), str(mail_class), str(zone_s)),
    )
    out: list[dict[str, Any]] = []
    for r in cur.fetchall():
        woz = float(r["weight_oz"])
        lb = _parcel_lb_bucket(woz)
        if lb is None:
            continue
        out.append(
            {
                "id": int(r["id"]),
                "weight_oz": woz,
                "billing_amount": float(r["billing_amount"] or 0.0),
                "lb_bucket": int(lb),
                "custom_account_code": int(r["custom_account_code"] or 0),
            }
        )
    return out


def _postage_over_13_exists_for_parcel_edit(
    conn: sqlite3.Connection,
    bill_date: str,
    account_code: int,
    mail_class: str,
    zone: str | None,
) -> bool:
    """True when the parcels row is sourced from postage (over 13 oz), not billing."""
    if str(zone or "") != str(DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ):
        return False
    rows = _postage_over_13_parcel_scope_rows(
        conn,
        bill_date,
        bill_date,
        None,
        int(account_code),
        True,
        True,
        consolidate=False,
    )
    for r in rows:
        if int(r["child_number"] or 0) != int(account_code):
            continue
        if str(r["mail_class"] or "") != str(mail_class):
            continue
        bd = r["bill_date"]
        if bd is None:
            continue
        iso = iso_date_from_postage_file_date(bd)
        if iso == bill_date or str(bd) == bill_date:
            return True
    return False


def get_billing_row_details(
    conn: sqlite3.Connection,
    bill_date: str,
    account_code: int,
    mail_class: str,
    zone: str | None,
) -> list[dict[str, Any]]:
    """
    Underlying billing_records for one parcels table row, grouped by lb bucket (1–10, 11 = 10+).
    """
    records = _fetch_billing_records_for_parcel_row(
        conn, bill_date, account_code, mail_class, zone
    )
    if not records:
        if _postage_over_13_exists_for_parcel_edit(
            conn, bill_date, account_code, mail_class, zone
        ):
            raise ValueError(
                "This row is from flats postage (over 13 oz). Edit it on the Postage tab."
            )
        return []

    buckets: dict[int, dict[str, Any]] = {}
    for rec in records:
        lb = int(rec["lb_bucket"])
        if lb not in buckets:
            buckets[lb] = {
                "lb_bucket": lb,
                "pieces": 0,
                "sample_weight_oz": rec["weight_oz"],
                "billing_amount_sum": 0.0,
            }
        buckets[lb]["pieces"] += 1
        buckets[lb]["billing_amount_sum"] += float(rec["billing_amount"] or 0.0)

    out: list[dict[str, Any]] = []
    for lb in sorted(buckets.keys()):
        b = buckets[lb]
        out.append(
            {
                "lb_bucket": b["lb_bucket"],
                "pieces": int(b["pieces"]),
                "sample_weight_oz": float(b["sample_weight_oz"]),
                "billing_amount_sum": round(float(b["billing_amount_sum"]), 2),
            }
        )
    return out


def _billing_row_update_plan(
    conn: sqlite3.Connection,
    bill_date: str,
    from_account_code: int,
    mail_class: str,
    zone: str | None,
    to_account_code: int,
    pieces_by_bucket: dict[str, Any] | None,
) -> dict[str, Any]:
    records = _fetch_billing_records_for_parcel_row(
        conn, bill_date, from_account_code, mail_class, zone
    )
    if not records:
        if _postage_over_13_exists_for_parcel_edit(
            conn, bill_date, from_account_code, mail_class, zone
        ):
            raise ValueError(
                "This row is from flats postage (over 13 oz). Edit it on the Postage tab."
            )
        return {
            "ok": True,
            "to_unmatched_account": 0,
            "rows": [],
            "ids_to_update": [],
            "summary": {"source_rows": 0, "updated": 0},
        }

    by_bucket: dict[int, list[dict[str, Any]]] = {}
    for rec in records:
        lb = int(rec["lb_bucket"])
        by_bucket.setdefault(lb, []).append(rec)

    normalized: dict[int, int] = {}
    if pieces_by_bucket:
        for k, v in pieces_by_bucket.items():
            lb = _parse_lb_bucket_editor_key(str(k))
            if lb is None:
                continue
            try:
                pv = int(v)
            except (TypeError, ValueError):
                continue
            if pv < 0:
                raise ValueError("pieces cannot be negative")
            normalized[lb] = pv

    to_unmatched = 0 if _customer_exists(conn, to_account_code) else 1
    lines: list[dict[str, Any]] = []
    ids_to_update: list[int] = []
    updated = 0

    for lb in sorted(by_bucket.keys()):
        recs = by_bucket[lb]
        available = len(recs)
        move_n = int(normalized.get(lb, available))
        if move_n > available:
            raise ValueError(
                f"Cannot move {move_n} pieces for lb bucket {lb}; only {available} available"
            )
        if move_n <= 0:
            continue
        chosen = recs[:move_n]
        for rec in chosen:
            rid = int(rec["id"])
            ids_to_update.append(rid)
            updated += 1
            lines.append(
                {
                    "source_billing_id": rid,
                    "lb_bucket": lb,
                    "weight_oz": float(rec["weight_oz"]),
                    "old_account_code": int(from_account_code),
                    "new_account_code": int(to_account_code),
                    "old_billing_amount": round(float(rec["billing_amount"] or 0.0), 2),
                    "new_billing_amount": round(float(rec["billing_amount"] or 0.0), 2),
                }
            )

    return {
        "ok": True,
        "to_unmatched_account": to_unmatched,
        "rows": lines,
        "ids_to_update": ids_to_update,
        "summary": {
            "source_rows": len(records),
            "updated": updated,
        },
    }


def preview_billing_row_update(
    conn: sqlite3.Connection,
    bill_date: str,
    from_account_code: int,
    mail_class: str,
    zone: str | None,
    to_account_code: int,
    pieces_by_bucket: dict[str, Any] | None,
) -> dict[str, Any]:
    plan = _billing_row_update_plan(
        conn,
        bill_date=bill_date,
        from_account_code=from_account_code,
        mail_class=mail_class,
        zone=zone,
        to_account_code=to_account_code,
        pieces_by_bucket=pieces_by_bucket,
    )
    return {
        "ok": plan["ok"],
        "to_unmatched_account": plan.get("to_unmatched_account", 0),
        "rows": plan.get("rows") or [],
        "summary": plan.get("summary") or {"source_rows": 0, "updated": 0},
    }


def apply_billing_row_update(
    conn: sqlite3.Connection,
    bill_date: str,
    from_account_code: int,
    mail_class: str,
    zone: str | None,
    to_account_code: int,
    pieces_by_bucket: dict[str, Any] | None,
    reason: str | None = None,
) -> dict[str, Any]:
    plan = _billing_row_update_plan(
        conn,
        bill_date=bill_date,
        from_account_code=from_account_code,
        mail_class=mail_class,
        zone=zone,
        to_account_code=to_account_code,
        pieces_by_bucket=pieces_by_bucket,
    )
    lines = plan.get("rows") or []
    to_unmatched = int(plan.get("to_unmatched_account") or 0)

    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO billing_edits (
            bill_date, from_account_code, to_account_code, mail_class, zone, reason, updated_rows
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            bill_date,
            int(from_account_code),
            int(to_account_code),
            str(mail_class),
            str(zone if zone is not None else ""),
            (reason or "").strip() or None,
            int(plan["summary"]["updated"]),
        ),
    )
    edit_id = int(cur.lastrowid)

    updated_count = 0

    for ln in lines:
        rid = int(ln["source_billing_id"])
        cur.execute(
            """
            UPDATE billing_records
            SET custom_account_code = ?, unmatched_account = ?
            WHERE id = ?
            """,
            (int(to_account_code), to_unmatched, rid),
        )
        if cur.rowcount:
            updated_count += 1
        cur.execute(
            """
            INSERT INTO billing_edit_lines (
                edit_id, source_billing_id, lb_bucket, weight_oz,
                old_account_code, new_account_code, old_billing_amount, new_billing_amount
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                edit_id,
                rid,
                int(ln["lb_bucket"]),
                float(ln["weight_oz"]),
                int(ln["old_account_code"]),
                int(ln["new_account_code"]),
                float(ln["old_billing_amount"]),
                float(ln["new_billing_amount"]),
            ),
        )

    return {
        "ok": True,
        "edit_id": edit_id,
        "summary": {"updated": updated_count},
    }


def _parcel_lb_bucket(weight_oz: float | None) -> int | None:
    if weight_oz is None or weight_oz <= 0:
        return None
    b = math.ceil(weight_oz / 16.0)
    return min(int(b), 11)


def parcel_weight_lb_int(weight_oz: float | None) -> int | None:
    """Integer lb bucket (ceil oz/16), capped at 100, for heavy-parcel lookup."""
    if weight_oz is None or weight_oz <= 0:
        return None
    return min(int(math.ceil(weight_oz / 16.0)), 100)


def _parcel_billing_filters(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    profit_account_ids: list[int] | None = None,
) -> tuple[str, list[Any]]:
    """
    Shared WHERE clause (no leading WHERE) for parcel billing: date range, weight, account scope.

    Account scope:

    - ``profit_account_ids``: same family rollup as WS3/flats (``effective_parent_account_for_ws3``
      per id, then ``parent_number IN (parents) OR customer_number IN (parents)`` on ``customers``).
    - Toolbar ``customer_number`` without ``parent_number``: family rollup via
      ``effective_parent_account_for_ws3`` (same effective-parent window as WS3 child selection).
    - When both ``parent_number`` and ``customer_number`` are set, the legacy AND with
      ``br.custom_account_code`` is preserved.
    """
    ts_date = _billing_ts_date_sql("br.time_stamp")
    conditions = [
        f"{ts_date} BETWEEN ? AND ?",
        "(br.weight_oz IS NOT NULL AND br.weight_oz > 0)",
    ]
    params: list[Any] = [start_date, end_date]

    if profit_account_ids:
        parents = sorted(
            {effective_parent_account_for_ws3(conn, int(i)) for i in profit_account_ids}
        )
        if parents:
            ph = ",".join("?" * len(parents))
            conditions.append(
                "(c.customer_number IS NOT NULL AND "
                f"(c.parent_number IN ({ph}) OR c.customer_number IN ({ph})))"
            )
            params.extend(parents)
            params.extend(parents)
    else:
        if parent_number is not None:
            conditions.append(
                "(c.customer_number IS NOT NULL AND (c.parent_number = ? OR c.customer_number = ?))"
            )
            params.extend([parent_number, parent_number])
        if customer_number is not None:
            if parent_number is not None:
                conditions.append("br.custom_account_code = ?")
                params.append(customer_number)
            else:
                ep = effective_parent_account_for_ws3(conn, int(customer_number))
                conditions.append(
                    "(c.customer_number IS NOT NULL AND (c.parent_number = ? OR c.customer_number = ?))"
                )
                params.extend([ep, ep])

    matched_filters: list[str] = []
    if not show_parents:
        matched_filters.append(
            """c.customer_number NOT IN (
            SELECT DISTINCT parent_number FROM customers WHERE parent_number IS NOT NULL
        )"""
        )
    if not show_main:
        matched_filters.append("NOT (c.parent_number IS NULL AND c.parent_name IS NULL)")
    if matched_filters:
        inner = " AND ".join(matched_filters)
        conditions.append(f"(c.customer_number IS NULL OR ({inner}))")

    return " AND ".join(conditions), params


def _postage_over_13_per_piece_retail(
    conn: sqlite3.Connection,
    *,
    weight_oz: float,
    pieces: int,
    total_cost: float,
    pm_rates: tuple[dict[tuple[int, int], float], dict[int, list[int]]],
) -> float:
    """Matrix retail at default zone for postage BM row, with total_cost/pieces fallback."""
    fb = (float(total_cost) / pieces) if pieces else 0.0
    priced = compute_retail_cost_for_piece(
        conn,
        weight_oz=weight_oz,
        zone_raw=DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ,
        fallback_retail=fb,
        pm_rates=pm_rates,
    )
    return float(priced["retail"] or 0.0)


def query_parcel_report_rows(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
) -> list[dict[str, Any]]:
    """One row per billing piece for BC Priority parcel export, plus one row per postage piece over 13 oz."""
    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        None,
    )
    cur = conn.execute(
        f"""
        SELECT br.custom_account_code,
               COALESCE(NULLIF(TRIM(c.customer_name), ''), '(no name)') AS account_name,
               CASE WHEN c.customer_number IS NULL THEN NULL
                    ELSE COALESCE(c.parent_name, c.customer_name) END AS parent_name,
               br.piece_id, br.time_stamp, br.usps_mail_class, br.zone,
               br.weight_oz, br.department_name, br.handling_type, br.impb
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        ORDER BY br.time_stamp, br.custom_account_code, br.usps_mail_class, br.piece_id
        """,
        params,
    )
    out: list[dict[str, Any]] = [dict(r) for r in cur.fetchall()]

    for pr in _postage_over_13_parcel_scope_rows(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        consolidate=False,
    ):
        pieces = int(pr["pieces"] or 0)
        if pieces <= 0:
            continue
        woz = float(pr["weight_oz"] or 0.0)
        if _parcel_lb_bucket(woz) is None:
            continue
        acc = pr["child_number"]
        fd = pr["bill_date"]
        mail = pr["mail_class"]
        ts = f"{fd} 12:00:00" if fd is not None else ""
        zstr = str(DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ)
        for i in range(pieces):
            out.append(
                {
                    "custom_account_code": acc,
                    "account_name": (pr["child_name"] or "").strip() or "(no name)",
                    "parent_name": pr["parent_name"],
                    "piece_id": f"POSTAGE:{fd}:{acc}:{mail}:{woz}:{i + 1}",
                    "time_stamp": ts,
                    "usps_mail_class": mail,
                    "zone": zstr,
                    "weight_oz": woz,
                    "department_name": "",
                    "handling_type": "POSTAGE",
                    "impb": None,
                }
            )

    return out


def _first_nonblank(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def query_parcel_tracking_rows(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
) -> list[dict[str, Any]]:
    """Parcel-report pieces that have a USPS tracking number, one row per piece.

    Uses the same billing scope as the parcel report. Postage pieces over 13 oz
    are omitted because they have no IMPB. Tracking is the IMPB barcode with the
    routing-zip prefix removed.
    """
    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        None,
    )
    cur = conn.execute(
        f"""
        SELECT br.custom_account_code,
               COALESCE(NULLIF(TRIM(c.customer_name), ''), '(no name)') AS account_name,
               CASE WHEN c.customer_number IS NULL THEN NULL
                    ELSE COALESCE(c.parent_name, c.customer_name) END AS parent_name,
               br.piece_id, br.time_stamp, br.usps_mail_class, br.zone,
               br.weight_oz, br.department_name,
               br.ezconfirm_name, br.ezconfirm_company, br.ezconfirm_address1,
               br.ezconfirm_city, br.ezconfirm_state, br.ezconfirm_zip, br.ezconfirm_zip4,
               br.hr_address, br.hr_city, br.hr_state, br.hr_zip,
               br.impb, br.impb_normalized
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        ORDER BY br.time_stamp, br.custom_account_code, br.usps_mail_class, br.piece_id
        """,
        params,
    )
    out: list[dict[str, Any]] = []
    for row in cur.fetchall():
        tracking = _first_nonblank(row["impb_normalized"]) or normalize_billing_impb(row["impb"])
        if not tracking:
            continue
        zip_code = _first_nonblank(row["ezconfirm_zip"], row["hr_zip"])
        zip4 = _first_nonblank(row["ezconfirm_zip4"])
        if zip_code and zip4 and "-" not in zip_code:
            zip_code = f"{zip_code}-{zip4}"
        out.append(
            {
                "custom_account_code": row["custom_account_code"],
                "account_name": row["account_name"],
                "parent_name": row["parent_name"],
                "piece_id": row["piece_id"],
                "time_stamp": row["time_stamp"],
                "usps_mail_class": row["usps_mail_class"],
                "zone": row["zone"],
                "weight_oz": row["weight_oz"],
                "department_name": row["department_name"],
                "recipient": _first_nonblank(row["ezconfirm_name"]),
                "company": _first_nonblank(row["ezconfirm_company"]),
                "address": _first_nonblank(row["ezconfirm_address1"], row["hr_address"]),
                "city": _first_nonblank(row["ezconfirm_city"], row["hr_city"]),
                "state": _first_nonblank(row["ezconfirm_state"], row["hr_state"]),
                "zip": zip_code,
                "tracking_number": tracking,
            }
        )
    return out


def query_parcel_billing_rows_full(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    profit_account_ids: list[int] | None = None,
) -> list[sqlite3.Row]:
    """
    Full raw billing rows in scope, including all billing_records columns.

    This is intended for the consolidated parcel CSV export (raw payload).
    """
    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        profit_account_ids,
    )
    cur = conn.execute(
        f"""
        SELECT
            CASE WHEN c.customer_number IS NULL THEN NULL
                 ELSE COALESCE(c.parent_name, c.customer_name) END AS parent_name,
            CASE WHEN c.customer_number IS NULL THEN NULL
                 ELSE COALESCE(c.parent_number, c.customer_number) END AS parent_number,
            br.*
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        ORDER BY br.time_stamp, br.custom_account_code, br.usps_mail_class, br.piece_id
        """,
        params,
    )
    return cur.fetchall()


def _parse_money_csv(cell: Any) -> float | None:
    if cell is None:
        return None
    s = str(cell).strip().replace("$", "").replace(",", "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_lb_label_csv(cell: Any) -> int | None:
    m = re.match(r"^(\d+)\s*lb", str(cell).strip(), re.I)
    return int(m.group(1)) if m else None


def _parse_parcel_summary_csv(path: Path) -> dict[tuple[int, int], tuple[float, float]]:
    """Read (zone, lb 1–10) -> (retail / Priority, EFD / discounted) from parcel summary.csv."""
    out: dict[tuple[int, int], tuple[float, float]] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    i = 0
    while i < len(rows):
        row = rows[i]
        seen: list[int] = []
        for cell in row:
            m = re.search(r"Zone\s*(\d+)", str(cell), re.I)
            if m:
                z = int(m.group(1))
                if not seen or seen[-1] != z:
                    seen.append(z)
        if len(seen) >= 2:
            za, zb = seen[0], seen[1]
            i += 1
            for _ in range(10):
                if i >= len(rows):
                    break
                r = rows[i]
                lb = _parse_lb_label_csv(r[0] if r else "")
                if lb is not None and 1 <= lb <= 10 and len(r) > 5:
                    ra, ea = _parse_money_csv(r[1]), _parse_money_csv(r[2])
                    rb, eb = _parse_money_csv(r[4]), _parse_money_csv(r[5])
                    if ra is not None and ea is not None:
                        out[(za, lb)] = (ra, ea)
                    if rb is not None and eb is not None:
                        out[(zb, lb)] = (rb, eb)
                i += 1
            continue
        i += 1
    return out


def get_parcel_summary_rates() -> dict[tuple[int, int], tuple[float, float]]:
    """Retail (Priority) and EFD prices per USPS zone (1–8) and weight row (1–10 lb), from parcel summary.csv."""
    global _parcel_summary_rates_cache
    path = PARCEL_SUMMARY_RATES_CSV
    if not path.is_file():
        return {}
    mtime = path.stat().st_mtime
    if _parcel_summary_rates_cache is not None and _parcel_summary_rates_cache[0] == mtime:
        return _parcel_summary_rates_cache[1]
    parsed = _parse_parcel_summary_csv(path)
    _parcel_summary_rates_cache = (mtime, parsed)
    return parsed


def clear_parcel_summary_rates_cache() -> None:
    global _parcel_summary_rates_cache
    _parcel_summary_rates_cache = None


def _parse_heavy_parcel_rates_csv(path: Path) -> dict[tuple[int, int], tuple[float, float]]:
    """(zone, weight_lb) -> (base retail per unit, efd per unit) from heavy_parcel_rates.csv."""
    out: dict[tuple[int, int], tuple[float, float]] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                z = int(str(row.get("zone", "")).strip())
                lb = int(str(row.get("weight_lb", "")).strip())
                base = float(str(row.get("base", "")).strip())
                efd = float(str(row.get("efd_per_unit", "")).strip())
            except (TypeError, ValueError):
                continue
            if 1 <= z <= 8 and 1 <= lb <= 100:
                out[(z, lb)] = (base, efd)
    return out


def get_heavy_parcel_rates() -> dict[tuple[int, int], tuple[float, float]]:
    """Retail (Base) and EFD per unit for USPS zones 1–8 and weight 1–100 lb."""
    global _heavy_parcel_rates_cache
    path = HEAVY_PARCEL_RATES_CSV
    if not path.is_file():
        return {}
    mtime = path.stat().st_mtime
    if _heavy_parcel_rates_cache is not None and _heavy_parcel_rates_cache[0] == mtime:
        return _heavy_parcel_rates_cache[1]
    parsed = _parse_heavy_parcel_rates_csv(path)
    _heavy_parcel_rates_cache = (mtime, parsed)
    return parsed


def clear_heavy_parcel_rates_cache() -> None:
    global _heavy_parcel_rates_cache
    _heavy_parcel_rates_cache = None


def _normalize_parcel_zone(zone: Any) -> int | None:
    """USPS zones 1–9 from billing zone text (e.g. '5', 'Zone 3')."""
    if zone is None:
        return None
    s = str(zone).strip()
    if not s:
        return None
    m = re.search(r"(\d+)", s)
    if not m:
        return None
    z = int(m.group(1))
    if 1 <= z <= 9:
        return z
    return None


def _load_retail_matrix_rates(
    conn: sqlite3.Connection,
    *,
    table: str,
    weight_unit: str,
) -> tuple[dict[tuple[int, int], float], dict[int, list[int]]]:
    """
    Load retail matrix rates from `priority_mail_retail` or `ground_advantage_retail`.

    Returns:
    - rate_by_zone_lb: (zone, lb) -> price
    - weights_by_zone: zone -> sorted list of available lb values
    """
    cur = conn.execute(
        f"""
        SELECT zone, weight_max, price
        FROM {table}
        WHERE row_type = 'matrix'
          AND weight_unit = ?
          AND zone IS NOT NULL
          AND weight_max IS NOT NULL
          AND price IS NOT NULL
        """,
        (str(weight_unit),),
    )
    rate_by_zone_lb: dict[tuple[int, int], float] = {}
    weights_by_zone: dict[int, set[int]] = {}
    for r in cur.fetchall():
        try:
            z = int(r["zone"])
            lb = int(round(float(r["weight_max"])))
            price = float(r["price"])
        except (TypeError, ValueError):
            continue
        if z < 1 or z > 9 or lb <= 0:
            continue
        rate_by_zone_lb[(z, lb)] = price
        weights_by_zone.setdefault(z, set()).add(lb)

    weights_sorted: dict[int, list[int]] = {
        z: sorted(list(wset)) for z, wset in weights_by_zone.items()
    }
    return rate_by_zone_lb, weights_sorted


def datetime_from_billing_timestamp(ts_raw: Any) -> datetime | None:
    """Parse billing `time_stamp` to datetime (24-hour or AM/PM). None if unrecognized."""
    if ts_raw is None:
        return None
    s = " ".join(str(ts_raw).strip().replace("\\", "/").split())
    if not s:
        return None
    for fmt in (
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%y %I:%M:%S %p",
        "%m/%d/%y %I:%M %p",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%m/%d/%y %H:%M:%S",
        "%m/%d/%y %H:%M",
        "%m/%d/%Y",
        "%m/%d/%y",
    ):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def iso_date_from_billing_timestamp(ts_raw: Any) -> str | None:
    """Normalize billing `time_stamp` (e.g. M/D/YYYY HH:MM) to ISO date; None if unrecognized."""
    dt = datetime_from_billing_timestamp(ts_raw)
    if dt is not None:
        return dt.date().isoformat()
    if ts_raw is None:
        return None
    s = str(ts_raw).strip()
    if not s:
        return None
    cal = s.split()[0] if " " in s else s
    cal = cal.replace("\\", "/").replace("-", "/")
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(cal, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def iso_date_from_postage_file_date(raw: Any) -> str | None:
    """Best-effort ISO date string from `postage_data.file_date`."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date().isoformat()
    except ValueError:
        pass
    s2 = s.replace("\\", "/").replace("-", "/")
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s2.split()[0], fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _build_rate_maps_from_priority_rows(rows: list[sqlite3.Row]) -> tuple[
    dict[tuple[int, int], float], dict[int, list[int]]
]:
    rate_by_zone_lb: dict[tuple[int, int], float] = {}
    weights_by_zone: dict[int, set[int]] = {}
    for r in rows:
        try:
            z = int(r["zone"])
            lb = int(round(float(r["weight_max"])))
            price = float(r["price"])
        except (TypeError, ValueError):
            continue
        if z < 1 or z > 9 or lb <= 0:
            continue
        rate_by_zone_lb[(z, lb)] = price
        weights_by_zone.setdefault(z, set()).add(lb)
    weights_sorted: dict[int, list[int]] = {
        z: sorted(list(wset)) for z, wset in weights_by_zone.items()
    }
    return rate_by_zone_lb, weights_sorted


def _load_priority_mail_rates_as_of(
    conn: sqlite3.Connection,
    *,
    as_of_date: str,
) -> tuple[dict[tuple[int, int], float], dict[int, list[int]]]:
    """Latest matrix revision on or before as_of_date (per zone × weight_max)."""
    cur = conn.execute(
        """
        WITH ranked AS (
          SELECT zone, weight_max, price,
            ROW_NUMBER() OVER (
              PARTITION BY zone, weight_max
              ORDER BY
                CASE WHEN effective_date IS NULL THEN 1 ELSE 0 END,
                effective_date DESC
            ) AS rn
          FROM priority_mail_retail
          WHERE row_type = 'matrix'
            AND weight_unit = 'lb'
            AND zone IS NOT NULL AND weight_max IS NOT NULL AND price IS NOT NULL
            AND (effective_date IS NULL OR effective_date <= ?)
        )
        SELECT zone, weight_max, price FROM ranked WHERE rn = 1
        """,
        (str(as_of_date),),
    )
    return _build_rate_maps_from_priority_rows(list(cur.fetchall()))


def get_ground_advantage_retail_rates(
    conn: sqlite3.Connection,
) -> tuple[dict[tuple[int, int], float], dict[int, list[int]]]:
    """(zone, lb) -> GA retail price, and per-zone available weights."""
    return _load_retail_matrix_rates(conn, table="ground_advantage_retail", weight_unit="lb")


def get_priority_mail_retail_rates(
    conn: sqlite3.Connection,
    *,
    as_of_date: str | None = None,
) -> tuple[dict[tuple[int, int], float], dict[int, list[int]]]:
    """(zone, lb) -> Priority Mail retail price, and per-zone available weights.

    Uses the latest tariff with effective_date on or before as_of_date when given;
    otherwise uses today's calendar date."""
    od = str(as_of_date) if as_of_date is not None else date.today().isoformat()
    return _load_priority_mail_rates_as_of(conn, as_of_date=od)


def get_priority_mail_retail_tariff_view(
    conn: sqlite3.Connection,
    *,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Priority Mail retail matrix + flat-rate items for System page display."""
    od = str(as_of_date) if as_of_date is not None else date.today().isoformat()
    rate_by_zone_lb, weights_by_zone = _load_priority_mail_rates_as_of(conn, as_of_date=od)

    eff_row = conn.execute(
        """
        SELECT MAX(effective_date) AS eff
        FROM priority_mail_retail
        WHERE row_type = 'matrix'
          AND (effective_date IS NULL OR effective_date <= ?)
        """,
        (od,),
    ).fetchone()
    tariff_effective_date = (
        str(eff_row["eff"]) if eff_row and eff_row["eff"] is not None else None
    )

    all_lbs: set[int] = set()
    for wlist in weights_by_zone.values():
        all_lbs.update(wlist)
    matrix: list[dict[str, Any]] = []
    for lb in sorted(all_lbs):
        zones: dict[str, float] = {}
        for z in range(1, 10):
            price = rate_by_zone_lb.get((z, lb))
            if price is not None:
                zones[str(z)] = float(price)
        if zones:
            matrix.append({"lb": lb, "zones": zones})

    item_rows = conn.execute(
        """
        WITH ranked AS (
          SELECT label, price, effective_date,
            ROW_NUMBER() OVER (
              PARTITION BY label
              ORDER BY
                CASE WHEN effective_date IS NULL THEN 1 ELSE 0 END,
                effective_date DESC
            ) AS rn
          FROM priority_mail_retail
          WHERE row_type = 'flat_rate_item'
            AND label IS NOT NULL AND price IS NOT NULL
            AND (effective_date IS NULL OR effective_date <= ?)
        )
        SELECT label, price, effective_date FROM ranked WHERE rn = 1
        ORDER BY label COLLATE NOCASE
        """,
        (od,),
    ).fetchall()
    flat_rate_items = [
        {
            "label": str(r["label"]),
            "price": float(r["price"]),
            "effective_date": str(r["effective_date"]) if r["effective_date"] else None,
        }
        for r in item_rows
    ]
    if flat_rate_items:
        item_dates = [x["effective_date"] for x in flat_rate_items if x["effective_date"]]
        if item_dates and (tariff_effective_date is None or max(item_dates) > tariff_effective_date):
            tariff_effective_date = max(item_dates)

    return {
        "as_of_date": od,
        "tariff_effective_date": tariff_effective_date,
        "matrix": matrix,
        "flat_rate_items": flat_rate_items,
    }


def _retail_price_for_zone_lb(
    rate_by_zone_lb: dict[tuple[int, int], float],
    weights_by_zone: dict[int, list[int]],
    *,
    zone: int,
    lb: int,
) -> float | None:
    """Exact (zone,lb) if present; else nearest higher lb for that zone."""
    if zone < 1 or zone > 9 or lb <= 0:
        return None
    v = rate_by_zone_lb.get((zone, lb))
    if v is not None:
        return float(v)
    wlist = weights_by_zone.get(zone) or []
    for w in wlist:
        if w >= lb:
            vv = rate_by_zone_lb.get((zone, w))
            if vv is not None:
                return float(vv)
            break
    return None


def compute_retail_cost_for_piece(
    conn: sqlite3.Connection,
    *,
    weight_oz: float | None,
    zone_raw: Any,
    fallback_retail: float | None = None,
    ga_rates: tuple[dict[tuple[int, int], float], dict[int, list[int]]] | None = None,
    pm_rates: tuple[dict[tuple[int, int], float], dict[int, list[int]]] | None = None,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """
    Retail costing rule (parcels): Priority Mail retail matrix for all weights.
    Zone 1–9 required; otherwise uses fallback_retail.
    ga_rates is accepted for call-site compatibility but is not used.

    Returns dict with keys: service, zone, lb, retail.
    """
    z = _normalize_parcel_zone(zone_raw)
    lb = parcel_weight_lb_int(weight_oz)
    service: str | None = "PRIORITY_MAIL" if lb is not None else None

    retail: float | None = None
    if z is not None and lb is not None and service is not None:
        if pm_rates is None:
            pm_rates = get_priority_mail_retail_rates(conn, as_of_date=as_of_date)
        retail = _retail_price_for_zone_lb(
            pm_rates[0], pm_rates[1], zone=int(z), lb=int(lb)
        )
    if retail is None and fallback_retail is not None:
        try:
            retail = float(fallback_retail)
        except (TypeError, ValueError):
            retail = None

    return {"service": service, "zone": z, "lb": lb, "retail": retail}


def compute_parcel_report_af_hm_sections(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    *,
    parcel_discount: float = 0.25,
) -> dict[str, Any]:
    """
    Over-10lb block: aggregates for 11–100 lb by (customer, lb, zone) using retail from
    `priority_mail_retail` (fallback: billing `fully_paid_postage`).

    Per-customer **discount** totals are what the customer pays (retail − savings per piece, floored at 0);
    **savings** = ``parcel_discount`` × piece count. Heavy-parcel rows use the same savings rule.

    Customer **name** is ``customers.customer_name`` for ``custom_account_code``, not billing ``account_name``.
    """
    pm_by_day: dict[str, tuple[dict[tuple[int, int], float], dict[int, list[int]]]] = {}

    def _pm_rates_for_billing_piece(ts_raw: Any) -> tuple[
        dict[tuple[int, int], float], dict[int, list[int]]
    ]:
        d_iso = iso_date_from_billing_timestamp(ts_raw)
        od = d_iso if d_iso is not None else end_date
        if od not in pm_by_day:
            pm_by_day[od] = get_priority_mail_retail_rates(conn, as_of_date=od)
        return pm_by_day[od]

    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        None,
    )
    cur = conn.execute(
        f"""
        SELECT br.custom_account_code, c.customer_name AS db_customer_name,
               br.zone, br.weight_oz, br.fully_paid_postage, br.billing_amount,
               br.time_stamp
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        """,
        params,
    )

    grand_total_qty = 0
    heavy_groups: dict[tuple[Any, int, int], dict[str, Any]] = {}
    customers: dict[Any, dict[str, Any]] = {}

    parcel_discount = max(0.0, float(parcel_discount or 0.0))

    for row in cur:
        grand_total_qty += 1
        fp = float(row["fully_paid_postage"] or 0.0)
        acc = row["custom_account_code"]
        raw_nm = row["db_customer_name"]
        name = (raw_nm or "").strip() if raw_nm is not None else ""
        if not name:
            name = f"Account {acc}" if acc is not None else "(no name)"

        pm_piece = _pm_rates_for_billing_piece(row["time_stamp"])
        priced = compute_retail_cost_for_piece(
            conn,
            weight_oz=row["weight_oz"],
            zone_raw=row["zone"],
            fallback_retail=fp,
            pm_rates=pm_piece,
        )
        z = priced["zone"]
        lb = priced["lb"]
        retail = float(priced["retail"] or 0.0)
        savings_piece = (
            parcel_discount if retail >= parcel_discount else (retail if retail > 0 else 0.0)
        )
        discounted_piece = max(0.0, retail - savings_piece)

        ck = acc
        if ck not in customers:
            customers[ck] = {
                "customer_number": acc,
                "name": name if name else "(no name)",
                "qty": 0,
                "cost": 0.0,
                "discount": 0.0,
                "savings": 0.0,
            }
        customers[ck]["qty"] += 1
        customers[ck]["cost"] += retail
        customers[ck]["discount"] += discounted_piece
        customers[ck]["savings"] += parcel_discount if retail > 0 else 0.0

        if z is not None and lb is not None and 11 <= lb <= 100:
            gk = (acc, lb, z)
            if gk not in heavy_groups:
                heavy_groups[gk] = {
                    "count": 0,
                    "sum_retail": 0.0,
                    "sum_discount": 0.0,
                    "sum_savings": 0.0,
                    "customer_name": name,
                }
            g = heavy_groups[gk]
            g["count"] += 1
            g["sum_retail"] += retail
            g["sum_discount"] += discounted_piece
            g["sum_savings"] += savings_piece

    z_post = DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ
    for pr in _postage_over_13_parcel_scope_rows(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        consolidate=False,
    ):
        pieces = int(pr["pieces"] or 0)
        if pieces <= 0:
            continue
        woz = float(pr["weight_oz"] or 0.0)
        acc = pr["child_number"]
        raw_nm = pr["child_name"]
        name = (raw_nm or "").strip() if raw_nm is not None else ""
        if not name:
            name = f"Account {acc}" if acc is not None else "(no name)"
        fp = (float(pr["total_cost"] or 0.0) / pieces) if pieces else 0.0
        fd_iso = iso_date_from_postage_file_date(pr["bill_date"])
        od_pm = fd_iso if fd_iso is not None else end_date
        if od_pm not in pm_by_day:
            pm_by_day[od_pm] = get_priority_mail_retail_rates(conn, as_of_date=od_pm)
        pm_piece = pm_by_day[od_pm]
        priced = compute_retail_cost_for_piece(
            conn,
            weight_oz=woz,
            zone_raw=z_post,
            fallback_retail=fp,
            pm_rates=pm_piece,
        )
        z = priced["zone"]
        lb = priced["lb"]
        retail = float(priced["retail"] or 0.0)
        savings_piece = (
            parcel_discount if retail >= parcel_discount else (retail if retail > 0 else 0.0)
        )
        discounted_piece = max(0.0, retail - savings_piece)

        ck = acc
        if ck not in customers:
            customers[ck] = {
                "customer_number": acc,
                "name": name if name else "(no name)",
                "qty": 0,
                "cost": 0.0,
                "discount": 0.0,
                "savings": 0.0,
            }
        customers[ck]["qty"] += pieces
        customers[ck]["cost"] += retail * pieces
        customers[ck]["discount"] += discounted_piece * pieces
        customers[ck]["savings"] += (parcel_discount if retail > 0 else 0.0) * pieces
        grand_total_qty += pieces

        if z is not None and lb is not None and 11 <= lb <= 100:
            gk = (acc, lb, z)
            if gk not in heavy_groups:
                heavy_groups[gk] = {
                    "count": 0,
                    "sum_retail": 0.0,
                    "sum_discount": 0.0,
                    "sum_savings": 0.0,
                    "customer_name": name,
                }
            g = heavy_groups[gk]
            g["count"] += pieces
            g["sum_retail"] += retail * pieces
            g["sum_discount"] += discounted_piece * pieces
            g["sum_savings"] += (parcel_discount if retail > 0 else 0.0) * pieces

    def _heavy_row_sort_key(gk: tuple[Any, int, int]) -> tuple:
        acc, lb, z = gk
        g = heavy_groups[gk]
        nm = (g.get("customer_name") or "").lower()
        try:
            an = int(acc) if acc is not None else 0
        except (TypeError, ValueError):
            an = 0
        return (nm, an, lb, z)

    heavy_rows: list[dict[str, Any]] = []
    for gk in sorted(heavy_groups.keys(), key=_heavy_row_sort_key):
        acc, lb, z = gk
        g = heavy_groups[gk]
        cnt = g["count"]
        if cnt <= 0:
            continue
        base = float(g["sum_retail"] or 0.0) / float(cnt)
        efd = float(g["sum_discount"] or 0.0) / float(cnt)
        savings = float(parcel_discount) * float(cnt)
        heavy_rows.append(
            {
                "customer_name": g.get("customer_name") or "(no name)",
                "customer_number": acc,
                "count": cnt,
                "lbs": lb,
                "zone": z,
                "base": round(base, 2),
                "efd": round(efd, 2),
                "savings": round(savings, 2),
            }
        )

    def _cust_sort_key(k: Any) -> tuple:
        if k is None:
            return (1, 0)
        try:
            return (0, int(k))
        except (TypeError, ValueError):
            return (0, 0)

    cust_rows: list[dict[str, Any]] = []
    for ck in sorted(customers.keys(), key=_cust_sort_key):
        c = customers[ck]
        q = int(c["qty"] or 0)
        cust_rows.append(
            {
                "customer_number": c["customer_number"],
                "name": c["name"],
                "qty": q,
                "cost": round(c["cost"], 2),
                "discount": round(float(c.get("discount") or 0.0), 2),
                "savings": round(float(parcel_discount) * q, 2),
            }
        )

    return {
        "grand_total_qty": grand_total_qty,
        "heavy_rows": heavy_rows,
        "customers": cust_rows,
    }


def query_parcel_over_10lb_lines(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
) -> list[dict[str, Any]]:
    """One row per billing piece with integer lb > 10 (11–100); base = Priority retail (fallback: fully_paid_postage)."""
    pm_by_day: dict[str, tuple[dict[tuple[int, int], float], dict[int, list[int]]]] = {}

    def _rates_for_piece(ts_raw: Any) -> tuple[dict[tuple[int, int], float], dict[int, list[int]]]:
        od = iso_date_from_billing_timestamp(ts_raw)
        od = od if od is not None else end_date
        if od not in pm_by_day:
            pm_by_day[od] = get_priority_mail_retail_rates(conn, as_of_date=od)
        return pm_by_day[od]

    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        None,
    )
    cur = conn.execute(
        f"""
        SELECT br.custom_account_code, br.zone, br.weight_oz, br.fully_paid_postage,
               br.time_stamp, br.piece_id,
               COALESCE(NULLIF(TRIM(c.customer_name), ''), NULLIF(TRIM(br.account_name), ''), '(no name)')
                 AS child_name
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        ORDER BY br.zone,
                 LOWER(COALESCE(NULLIF(TRIM(c.customer_name), ''), NULLIF(TRIM(br.account_name), ''), '(no name)')),
                 br.weight_oz, br.time_stamp, br.custom_account_code, br.piece_id
        """,
        params,
    )
    out: list[dict[str, Any]] = []
    for row in cur:
        lbs = parcel_weight_lb_int(row["weight_oz"])
        if lbs is None or lbs <= 10:
            continue
        fp = float(row["fully_paid_postage"] or 0.0)
        pm_piece = _rates_for_piece(row["time_stamp"])
        priced = compute_retail_cost_for_piece(
            conn,
            weight_oz=row["weight_oz"],
            zone_raw=row["zone"],
            fallback_retail=fp,
            pm_rates=pm_piece,
        )
        z = priced["zone"]
        if z is None:
            continue
        base = round(float(priced["retail"] or fp or 0.0), 2)
        acc = row["custom_account_code"]
        nm = (row["child_name"] or "").strip() or "(no name)"
        out.append(
            {
                "customer_number": int(acc) if acc is not None else None,
                "child_name": nm,
                "lbs": lbs,
                "zone": z,
                "base": base,
            }
        )

    z_post = DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ
    for pr in _postage_over_13_parcel_scope_rows(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        consolidate=False,
    ):
        pieces = int(pr["pieces"] or 0)
        if pieces <= 0:
            continue
        woz = float(pr["weight_oz"] or 0.0)
        lbs = parcel_weight_lb_int(woz)
        if lbs is None or lbs <= 10:
            continue
        fp = (float(pr["total_cost"] or 0.0) / pieces) if pieces else 0.0
        fd_iso = iso_date_from_postage_file_date(pr["bill_date"])
        od_pm = fd_iso if fd_iso is not None else end_date
        if od_pm not in pm_by_day:
            pm_by_day[od_pm] = get_priority_mail_retail_rates(conn, as_of_date=od_pm)
        pm_piece = pm_by_day[od_pm]
        priced = compute_retail_cost_for_piece(
            conn,
            weight_oz=woz,
            zone_raw=z_post,
            fallback_retail=fp,
            pm_rates=pm_piece,
        )
        z = priced["zone"]
        if z is None:
            continue
        base = round(float(priced["retail"] or fp or 0.0), 2)
        acc = pr["child_number"]
        nm = (pr["child_name"] or "").strip() or "(no name)"
        for _ in range(pieces):
            out.append(
                {
                    "customer_number": int(acc) if acc is not None else None,
                    "child_name": nm,
                    "lbs": lbs,
                    "zone": z,
                    "base": base,
                }
            )
    return out


def parcel_summary_title_name(
    conn: sqlite3.Connection,
    parent_number: int | None,
    customer_number: int | None,
) -> str:
    if parent_number is not None:
        r = conn.execute(
            "SELECT customer_name FROM customers WHERE customer_number = ?",
            (parent_number,),
        ).fetchone()
        if r is not None:
            return (r["customer_name"] or "").strip() or f"Account {parent_number}"
        return f"Account {parent_number}"
    if customer_number is not None:
        r = conn.execute(
            "SELECT customer_name FROM customers WHERE customer_number = ?",
            (customer_number,),
        ).fetchone()
        if r is not None:
            return (r["customer_name"] or "").strip() or f"Account {customer_number}"
        return f"Account {customer_number}"
    return "All Accounts"


def _postage_over_13_parcel_scope_rows(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    *,
    consolidate: bool,
    kc_presort: bool = False,
    efd: bool = False,
) -> list[sqlite3.Row]:
    """Postage rows (BM / any import): weight over 13 oz, merged into parcel reporting."""
    _ = efd  # reserved for future reporting checks
    date_sel = "p.file_date" if not consolidate else "NULL"
    where_sql, params = postage_scope_where_clause(
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
    )
    kc_in = "(" + ",".join(f"'{c}'" for c in KC_PRESORT_METERED_MAIL_CLASSES_UPPER) + ")"
    kc_exclude_sql = (
        f" AND UPPER(p.mail_class) NOT IN {kc_in} " if kc_presort else ""
    )
    sql = f"""
    SELECT
        {date_sel} AS bill_date,
        COALESCE(c.parent_name, c.customer_name) AS parent_name,
        COALESCE(c.parent_number, c.customer_number) AS parent_number,
        c.customer_name AS child_name,
        c.customer_number AS child_number,
        p.mail_class,
        p.weight_oz,
        p.pieces,
        p.total_cost
    FROM postage_data p
    JOIN customers c ON p.account_code = c.customer_number
    WHERE {where_sql}
      AND p.weight_oz > 13
      {kc_exclude_sql}
    """
    cur = conn.execute(sql, params)
    return cur.fetchall()


def query_parcel_zone_summary(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    hide_costs: bool,
    kc_presort: bool = False,
    efd: bool = False,
    *,
    parcel_discount: float = 0.25,
) -> dict[str, Any]:
    """
    Zone × weight (1–10 lb) matrix. **Counts** come from billing_records (same scope as
    query_parcels) plus all postage_data rows over 13 oz at default zone 2. Unit prices come from
    `priority_mail_retail` (retail) for all weights in the matrix.

    **Costs** (customer spend) = Σ ((retail − parcel_discount) × quantity), floored at 0 per piece.
    **Savings** = parcel_discount × piece count (same scope as costs).
    """
    parcel_discount = max(0.0, float(parcel_discount or 0.0))
    pm_by_day: dict[str, tuple[dict[tuple[int, int], float], dict[int, list[int]]]] = {}

    def _pm_for(od: str) -> tuple[dict[tuple[int, int], float], dict[int, list[int]]]:
        if od not in pm_by_day:
            pm_by_day[od] = get_priority_mail_retail_rates(conn, as_of_date=od)
        return pm_by_day[od]

    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        None,
    )
    cur = conn.execute(
        f"""
        SELECT br.zone, br.weight_oz, br.fully_paid_postage, br.time_stamp
        FROM billing_records br
        LEFT JOIN customers c ON br.custom_account_code = c.customer_number
        WHERE {where_sql}
        """,
        params,
    )

    agg: dict[tuple[int, int], int] = {}
    sum_pri: dict[tuple[int, int], float] = {}
    sum_efd: dict[tuple[int, int], float] = {}
    total_pieces = 0
    total_cost = 0.0
    total_savings = 0.0

    for row in cur:
        z = _normalize_parcel_zone(row["zone"])
        b = _parcel_lb_bucket(row["weight_oz"])
        if z is None or b is None:
            continue
        lb_int = int(b)
        d_iso = iso_date_from_billing_timestamp(row["time_stamp"])
        pm_r = _pm_for(d_iso if d_iso is not None else end_date)
        if lb_int > 10:
            # Heavy parcels are excluded from the 1–10 lb zone matrix (they appear in the heavy block),
            # but they still contribute to footer totals so totals match invoice roll-ups.
            total_pieces += 1
            rt = _retail_price_for_zone_lb(pm_r[0], pm_r[1], zone=int(z), lb=int(lb_int))
            if rt is None:
                rt = float(row["fully_paid_postage"] or 0.0)
            rtf = float(rt)
            total_cost += max(0.0, rtf - parcel_discount)
            total_savings += parcel_discount
            continue
        total_pieces += 1
        lb_row = lb_int
        key = (int(z), lb_row)
        agg[key] = agg.get(key, 0) + 1
        rt = _retail_price_for_zone_lb(pm_r[0], pm_r[1], zone=int(z), lb=int(lb_row))
        if rt is None:
            # Fallback so totals don't silently drop pieces with missing rate cells.
            rt = float(row["fully_paid_postage"] or 0.0)
        rtf = float(rt)
        total_cost += max(0.0, rtf - parcel_discount)
        total_savings += parcel_discount
        sum_pri[key] = sum_pri.get(key, 0.0) + rtf
        sum_efd[key] = sum_efd.get(key, 0.0) + max(0.0, rtf - parcel_discount)

    z_conv = DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ
    for pr in _postage_over_13_parcel_scope_rows(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        consolidate=False,
        kc_presort=kc_presort,
        efd=efd,
    ):
        pieces = int(pr["pieces"] or 0)
        if pieces <= 0:
            continue
        woz = float(pr["weight_oz"] or 0.0)
        b = _parcel_lb_bucket(woz)
        if b is None:
            continue
        lb_int = int(b)
        fd_iso = iso_date_from_postage_file_date(pr["bill_date"])
        pm_r = _pm_for(fd_iso if fd_iso is not None else end_date)
        if lb_int > 10:
            # Heavy parcels are excluded from the 1–10 lb zone matrix (they appear in the heavy block),
            # but they still contribute to footer totals so totals match invoice roll-ups.
            total_pieces += pieces
            rt = _retail_price_for_zone_lb(pm_r[0], pm_r[1], zone=int(z_conv), lb=int(lb_int))
            if rt is None:
                rt = (float(pr["total_cost"] or 0.0) / pieces) if pieces else 0.0
            rtf = float(rt)
            total_cost += max(0.0, rtf - parcel_discount) * pieces
            total_savings += parcel_discount * pieces
            continue
        lb_row = lb_int
        total_pieces += pieces
        rt = _retail_price_for_zone_lb(
            pm_r[0], pm_r[1], zone=int(z_conv), lb=int(lb_row)
        )
        if rt is None:
            rt = (float(pr["total_cost"] or 0.0) / pieces) if pieces else 0.0
        rtf = float(rt)
        total_cost += max(0.0, rtf - parcel_discount) * pieces
        total_savings += parcel_discount * pieces
        key = (int(z_conv), lb_row)
        agg[key] = agg.get(key, 0) + pieces
        piece_efd = max(0.0, rtf - parcel_discount)
        sum_pri[key] = sum_pri.get(key, 0.0) + rtf * pieces
        sum_efd[key] = sum_efd.get(key, 0.0) + piece_efd * pieces

    # Tariff printed on invoice/grid for rows with zero count (export + UI reference pricing).
    pm_rates_invoice = _pm_for(end_date)

    def cell(zone: int, lb: int) -> dict[str, Any]:
        c = agg.get((zone, lb), 0)
        if hide_costs:
            return {"count": c, "priority": None, "efd": None}
        if c > 0:
            spr = sum_pri.get((zone, lb), 0.0)
            sef = sum_efd.get((zone, lb), 0.0)
            pri = round(spr / float(c), 2)
            ef = round(sef / float(c), 2)
            return {"count": c, "priority": pri, "efd": ef}
        rt = _retail_price_for_zone_lb(
            pm_rates_invoice[0], pm_rates_invoice[1], zone=int(zone), lb=int(lb)
        )
        if rt is None:
            return {"count": 0, "priority": None, "efd": None}
        pri = round(float(rt), 2)
        ef = round(max(0.0, float(rt) - parcel_discount), 2)
        return {"count": 0, "priority": pri, "efd": ef}

    blocks_spec = [
        {"zone_a": 1, "zone_b": 3},
        {"zone_a": 2, "zone_b": 4},
        {"zone_a": 5, "zone_b": 6},
        {"zone_a": 7, "zone_b": 8},
        {"zone_a": 9, "zone_b": 9},
    ]
    blocks: list[dict[str, Any]] = []
    for spec in blocks_spec:
        za, zb = spec["zone_a"], spec["zone_b"]
        brow: list[dict[str, Any]] = []
        for lb in range(1, 11):
            ca = cell(za, lb)
            cb = cell(zb, lb)
            if hide_costs:
                row_costs = None
                row_savings = None
            elif ca["count"] == 0 and cb["count"] == 0:
                row_costs = None
                row_savings = None
            else:
                rc = 0.0
                piece_cnt = int(ca["count"] or 0) + int(cb["count"] or 0)
                for cnt, zcell in ((ca["count"], ca), (cb["count"], cb)):
                    if not cnt:
                        continue
                    efd = zcell.get("efd")
                    if efd is not None:
                        rc += float(efd) * int(cnt)
                row_costs = round(rc, 2)
                row_savings = round(float(parcel_discount) * piece_cnt, 2)
            brow.append(
                {
                    "weight_label": f"{lb} lb",
                    "zone_a": ca,
                    "zone_b": cb,
                    "costs": row_costs,
                    "savings": row_savings,
                }
            )
        blocks.append({"zone_a": za, "zone_b": zb, "rows": brow})

    title = parcel_summary_title_name(conn, parent_number, customer_number)
    try:
        report_date = datetime.strptime(end_date, "%Y-%m-%d").strftime("%d-%b-%Y")
    except ValueError:
        report_date = end_date

    out: dict[str, Any] = {
        "report_date": report_date,
        "title_name": title,
        "blocks": blocks,
        "total_pieces": total_pieces,
        "total_cost": round(total_cost, 2),
        "total_savings": round(total_savings, 2),
        "hide_costs": hide_costs,
    }
    if hide_costs:
        out["total_cost"] = None
        out["total_savings"] = None
    return out


def query_parcels(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None,
    customer_number: int | None,
    show_parents: bool,
    show_main: bool,
    consolidate: bool,
    remove_zeros: bool,
    hide_costs: bool,
    kc_presort: bool = False,
    efd: bool = False,
) -> dict[str, Any]:
    ts_date = _billing_ts_date_sql("br.time_stamp")
    where_sql, params = _parcel_billing_filters(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        None,
    )

    date_sel = f"{ts_date}" if not consolidate else "NULL"

    sql = f"""
    SELECT
        {date_sel} AS bill_date,
        CASE WHEN c.customer_number IS NULL THEN 'Unmatched'
             ELSE COALESCE(c.parent_name, c.customer_name) END AS parent_name,
        CASE WHEN c.customer_number IS NULL THEN NULL
             ELSE COALESCE(c.parent_number, c.customer_number) END AS parent_number,
        CASE WHEN c.customer_number IS NULL THEN COALESCE(NULLIF(TRIM(br.account_name), ''), '(no name)')
             ELSE c.customer_name END AS child_name,
        CASE WHEN c.customer_number IS NULL THEN br.custom_account_code
             ELSE c.customer_number END AS child_number,
        br.usps_mail_class AS mail_class,
        br.zone,
        br.weight_oz,
        br.billing_amount,
        br.fully_paid_postage,
        br.time_stamp
    FROM billing_records br
    LEFT JOIN customers c ON br.custom_account_code = c.customer_number
    WHERE {where_sql}
    """

    cur = conn.execute(sql, params)
    raw = cur.fetchall()

    pm_by_day: dict[str, tuple[dict[tuple[int, int], float], dict[int, list[int]]]] = {}

    def _parcel_pm_rates_for_billing_row(r: sqlite3.Row) -> tuple[
        dict[tuple[int, int], float], dict[int, list[int]]
    ]:
        if consolidate:
            od = end_date
        else:
            ts_d = iso_date_from_billing_timestamp(r["time_stamp"])
            od = ts_d if ts_d is not None else end_date
        if od not in pm_by_day:
            pm_by_day[od] = get_priority_mail_retail_rates(conn, as_of_date=od)
        return pm_by_day[od]

    agg: dict[tuple[Any, ...], dict[str, Any]] = {}

    for r in raw:
        bucket = _parcel_lb_bucket(r["weight_oz"])
        if bucket is None:
            continue
        bd = r["bill_date"]
        key = (
            bd if not consolidate else "COMBINED",
            r["parent_name"],
            r["parent_number"],
            r["child_name"],
            r["child_number"],
            r["mail_class"],
            r["zone"] or "",
        )
        if key not in agg:
            agg[key] = {
                "date_key": bd,
                "parent_name": r["parent_name"],
                "parent_number": r["parent_number"],
                "child_name": r["child_name"],
                "child_number": r["child_number"],
                "mail_class": r["mail_class"],
                "zone": r["zone"] or "",
                "lb": {i: 0 for i in range(1, 11)},
                "lb_10plus": 0,
                "total_qty": 0,
                "total_billed": 0.0,
                "total_retail": 0.0,
            }
        a = agg[key]
        pm_piece = _parcel_pm_rates_for_billing_row(r)
        priced = compute_retail_cost_for_piece(
            conn,
            weight_oz=r["weight_oz"],
            zone_raw=r["zone"],
            fallback_retail=float(r["fully_paid_postage"] or 0.0),
            pm_rates=pm_piece,
        )
        retail = float(priced["retail"] or 0.0)
        a["total_qty"] += 1
        # Retail-only: treat computed retail as both billed + retail summary values
        # (keeps existing response shape stable for UI/exports).
        a["total_billed"] += retail
        a["total_retail"] += retail
        if bucket <= 10:
            a["lb"][bucket] += 1
        else:
            a["lb_10plus"] += 1

    zone_for_conv = DEFAULT_PARCEL_ZONE_FOR_POSTAGE_OVER_13_OZ
    for pr in _postage_over_13_parcel_scope_rows(
        conn,
        start_date,
        end_date,
        parent_number,
        customer_number,
        show_parents,
        show_main,
        consolidate=consolidate,
        kc_presort=kc_presort,
        efd=efd,
    ):
        pieces = int(pr["pieces"] or 0)
        if pieces <= 0:
            continue
        woz = float(pr["weight_oz"] or 0.0)
        bucket = _parcel_lb_bucket(woz)
        if bucket is None:
            continue
        bd = pr["bill_date"]
        mc = pr["mail_class"]
        mail_key = (mc if mc is not None else "") or ""
        key = (
            bd if not consolidate else "COMBINED",
            pr["parent_name"],
            pr["parent_number"],
            pr["child_name"],
            pr["child_number"],
            mail_key,
            str(zone_for_conv),
        )
        if key not in agg:
            agg[key] = {
                "date_key": bd,
                "parent_name": pr["parent_name"],
                "parent_number": pr["parent_number"],
                "child_name": pr["child_name"],
                "child_number": pr["child_number"],
                "mail_class": mail_key,
                "zone": str(zone_for_conv),
                "lb": {i: 0 for i in range(1, 11)},
                "lb_10plus": 0,
                "total_qty": 0,
                "total_billed": 0.0,
                "total_retail": 0.0,
            }
        a = agg[key]
        if consolidate:
            od_pm = end_date
        else:
            fd_iso = iso_date_from_postage_file_date(pr["bill_date"])
            od_pm = fd_iso if fd_iso is not None else end_date
        if od_pm not in pm_by_day:
            pm_by_day[od_pm] = get_priority_mail_retail_rates(conn, as_of_date=od_pm)
        retail_one = _postage_over_13_per_piece_retail(
            conn,
            weight_oz=woz,
            pieces=pieces,
            total_cost=float(pr["total_cost"] or 0.0),
            pm_rates=pm_by_day[od_pm],
        )
        a["total_qty"] += pieces
        a["total_billed"] += retail_one * pieces
        a["total_retail"] += retail_one * pieces
        if bucket <= 10:
            a["lb"][bucket] += pieces
        else:
            a["lb_10plus"] += pieces

    rows: list[dict[str, Any]] = []
    total_pieces = 0
    total_billed = 0.0
    total_retail = 0.0

    for a in agg.values():
        lb_vals = {f"lb_{i}": a["lb"][i] for i in range(1, 11)}
        lb_vals["lb_10plus"] = a["lb_10plus"]

        if remove_zeros and a["total_qty"] == 0:
            continue
        if remove_zeros and all(lb_vals[k] == 0 for k in lb_vals):
            continue

        dk = a["date_key"]
        date_str = _dashboard_row_date_label(
            dk, consolidate=consolidate, start_date=start_date, end_date=end_date
        )

        item: dict[str, Any] = {
            "date": date_str,
            "parent_name": a["parent_name"],
            "parent_number": a["parent_number"],
            "child_name": a["child_name"],
            "child_number": a["child_number"],
            "mail_class": a["mail_class"],
            "zone": a["zone"],
            **lb_vals,
            "total_qty": a["total_qty"],
        }
        if not hide_costs:
            item["total_billed"] = round(a["total_billed"], 2)
            item["total_retail"] = round(a["total_retail"], 2)
        rows.append(item)
        total_pieces += a["total_qty"]
        total_billed += a["total_billed"]
        total_retail += a["total_retail"]

    rows.sort(key=lambda x: (x["date"], x["parent_name"] or "", x["child_name"] or "", x["mail_class"] or ""))

    out: dict[str, Any] = {
        "total_records": len(rows),
        "total_pieces": total_pieces,
        "total_billed": round(total_billed, 2),
        "total_retail": round(total_retail, 2),
        "rows": rows,
    }
    if hide_costs:
        out.pop("total_billed", None)
        out.pop("total_retail", None)
    return out


def _business_days_in_range(
    start_date: str,
    end_date: str,
    closed_dates: set[str] | frozenset[str] | None = None,
) -> list[str]:
    """ISO dates (YYYY-MM-DD) for Mon–Fri inclusive between start and end.

    ``closed_dates`` are plant holidays and are omitted (same as weekends).
    """
    skip = closed_dates or set()
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    days: list[str] = []
    d = start
    while d <= end:
        iso = d.isoformat()
        if d.weekday() < 5 and iso not in skip:
            days.append(iso)
        d += timedelta(days=1)
    return days


def _parcel_dest_state(hr_state: Any, ezconfirm_state: Any) -> str | None:
    """Two-letter destination state from billing address fields."""
    for raw in (hr_state, ezconfirm_state):
        if raw is None:
            continue
        s = str(raw).strip().upper()
        if not s:
            continue
        token = re.split(r"[^A-Z]+", s, maxsplit=1)[0]
        if len(token) == 2:
            return token
    return None


def _format_parcel_clock(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def _parcel_state_clusters(
    pieces: list[dict[str, Any]],
    state: str,
    *,
    max_gap: timedelta,
    min_size: int,
) -> list[list[dict[str, Any]]]:
    state_pcs = [
        p for p in pieces if p.get("state") == state and p.get("dt") is not None
    ]
    state_pcs.sort(key=lambda p: p["dt"])
    if not state_pcs:
        return []
    clusters: list[list[dict[str, Any]]] = []
    current = [state_pcs[0]]
    for p in state_pcs[1:]:
        if p["dt"] - current[-1]["dt"] <= max_gap:
            current.append(p)
        else:
            if len(current) >= min_size:
                clusters.append(current)
            current = [p]
    if len(current) >= min_size:
        clusters.append(current)
    return clusters


def _parcel_hist_unusual_for_state(hist: dict[str, Any] | None, state: str) -> bool:
    """True when this account mails, but almost never to ``state``.

    Infrequent or first-time mailers are not flagged: a KS school district
    that only runs a few times a month is not a mix-up just because it
    overlaps a BCBS timestamp gap.
    """
    if not hist or int(hist.get("total") or 0) < PARCEL_ANOMALY_MIN_HIST_TOTAL:
        return False
    s_count = int(hist["by_state"].get(state, 0))
    share = s_count / float(hist["total"])
    mean = s_count / float(PARCEL_ANOMALY_HISTORY_DAYS)
    return mean < PARCEL_ANOMALY_MAX_HIST_MEAN and share < PARCEL_ANOMALY_MAX_HIST_SHARE


def _parcel_hist_home_for_state(hist: dict[str, Any] | None, state: str) -> bool:
    if not hist or int(hist.get("total") or 0) <= 0:
        return False
    s_count = int(hist["by_state"].get(state, 0))
    if s_count < PARCEL_ANOMALY_HOME_MIN_COUNT:
        return False
    share = s_count / float(hist["total"])
    mean = s_count / float(PARCEL_ANOMALY_HISTORY_DAYS)
    return share >= PARCEL_ANOMALY_HOME_MIN_SHARE or mean >= PARCEL_ANOMALY_HOME_MIN_MEAN


def _parcel_cluster_in_account_gap(
    home_pieces: list[dict[str, Any]],
    cluster_start: datetime,
    cluster_end: datetime,
) -> bool:
    times = sorted(p["dt"] for p in home_pieces if p.get("dt") is not None)
    if not times:
        return False
    if any(cluster_start <= t <= cluster_end for t in times):
        return False
    before = [t for t in times if t < cluster_start]
    after = [t for t in times if t > cluster_end]
    if not before or not after:
        return False
    return (
        cluster_start - before[-1] <= PARCEL_ANOMALY_HOLE_MARGIN
        and after[0] - cluster_end <= PARCEL_ANOMALY_HOLE_MARGIN
    )


def detect_parcel_account_anomalies(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
) -> list[dict[str, Any]]:
    """
    Find destination-state bursts that likely landed on the wrong custom account.

    Typical pattern: an operator switches accounts mid-run, so Kansas (or another
    state) parcels dump onto an account that almost never mails there, in a
    timestamp hole of the account that usually does. Does not change `ready`
    and does not move pieces.
    """
    try:
        range_start = date.fromisoformat(start_date)
        range_end = date.fromisoformat(end_date)
    except ValueError:
        return []
    if range_end < range_start:
        return []

    hist_from = (range_start - timedelta(days=PARCEL_ANOMALY_HISTORY_DAYS)).isoformat()
    ts_date = _billing_ts_date_sql("br.time_stamp")
    cur = conn.execute(
        f"""
        SELECT br.id, br.custom_account_code, br.account_name, br.time_stamp,
               br.hr_state, br.ezconfirm_state,
               c.customer_name
        FROM billing_records br
        LEFT JOIN customers c ON c.customer_number = br.custom_account_code
        WHERE {ts_date} BETWEEN ? AND ?
        """,
        (hist_from, end_date),
    )

    pieces: list[dict[str, Any]] = []
    for r in cur.fetchall():
        acct_raw = r["custom_account_code"]
        if acct_raw is None:
            continue
        try:
            acct = int(acct_raw)
        except (TypeError, ValueError):
            continue
        dt = datetime_from_billing_timestamp(r["time_stamp"])
        if dt is None:
            continue
        name = str(r["customer_name"] or r["account_name"] or "").strip()
        pieces.append(
            {
                "id": int(r["id"]),
                "acct": acct,
                "name": name,
                "dt": dt,
                "date": dt.date().isoformat(),
                "state": _parcel_dest_state(r["hr_state"], r["ezconfirm_state"]),
            }
        )

    if not pieces:
        return []

    by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in pieces:
        by_date[p["date"]].append(p)

    anomalies: list[dict[str, Any]] = []
    mail_d = range_start
    while mail_d <= range_end:
        mail_date = mail_d.isoformat()
        day_pieces = by_date.get(mail_date) or []
        mail_d += timedelta(days=1)
        if not day_pieces:
            continue

        hist_cut = date.fromisoformat(mail_date) - timedelta(
            days=PARCEL_ANOMALY_HISTORY_DAYS
        )
        hist: dict[int, dict[str, Any]] = {}
        for p in pieces:
            pd = date.fromisoformat(p["date"])
            if pd < hist_cut or pd >= date.fromisoformat(mail_date):
                continue
            h = hist.setdefault(
                p["acct"], {"total": 0, "by_state": Counter(), "name": ""}
            )
            h["total"] += 1
            if p["state"]:
                h["by_state"][p["state"]] += 1
            if p["name"]:
                h["name"] = p["name"]

        by_acct: dict[int, list[dict[str, Any]]] = defaultdict(list)
        names: dict[int, str] = {}
        for p in day_pieces:
            by_acct[p["acct"]].append(p)
            if p["name"]:
                names[p["acct"]] = p["name"]

        for acct, acct_pieces in by_acct.items():
            states = {p["state"] for p in acct_pieces if p.get("state")}
            for state in states:
                if not _parcel_hist_unusual_for_state(hist.get(acct), state):
                    continue
                homes = [
                    other
                    for other, other_hist in hist.items()
                    if other != acct and _parcel_hist_home_for_state(other_hist, state)
                ]
                if not homes:
                    continue
                clusters = _parcel_state_clusters(
                    acct_pieces,
                    state,
                    max_gap=PARCEL_ANOMALY_CLUSTER_GAP,
                    min_size=PARCEL_ANOMALY_MIN_CLUSTER,
                )
                for cluster in clusters:
                    cluster_start = cluster[0]["dt"]
                    cluster_end = cluster[-1]["dt"]
                    hole_homes = [
                        h
                        for h in homes
                        if _parcel_cluster_in_account_gap(
                            by_acct.get(h, []), cluster_start, cluster_end
                        )
                    ]
                    same_day_homes = [h for h in homes if h in by_acct]
                    if hole_homes:
                        likely = max(
                            hole_homes,
                            key=lambda h: int(hist[h]["by_state"].get(state, 0)),
                        )
                        in_gap = True
                    elif not same_day_homes and len(cluster) >= PARCEL_ANOMALY_STRONG_CLUSTER:
                        likely = max(
                            homes,
                            key=lambda h: int(hist[h]["by_state"].get(state, 0)),
                        )
                        in_gap = False
                    else:
                        continue

                    from_name = names.get(acct) or (hist.get(acct) or {}).get("name") or ""
                    likely_name = (
                        names.get(likely) or (hist.get(likely) or {}).get("name") or ""
                    )
                    from_label = f"{acct} {from_name}".strip()
                    likely_label = f"{likely} {likely_name}".strip()
                    t0 = _format_parcel_clock(cluster_start)
                    t1 = _format_parcel_clock(cluster_end)
                    time_range = t0 if t0 == t1 else f"{t0}–{t1}"
                    message = (
                        f"{len(cluster)} {state} parcels on {from_label} ({time_range}) "
                        f"look like they belong on {likely_label}"
                    )
                    anomalies.append(
                        {
                            "mail_date": mail_date,
                            "from_account": acct,
                            "from_account_name": from_name,
                            "likely_account": likely,
                            "likely_account_name": likely_name,
                            "piece_count": len(cluster),
                            "destination_state": state,
                            "time_start": t0,
                            "time_end": t1,
                            "in_time_gap": in_gap,
                            "message": message,
                        }
                    )

    anomalies.sort(
        key=lambda a: (a["mail_date"], a["from_account"], a["time_start"])
    )
    return anomalies


def query_report_readiness(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    """
    For each business day in [start_date, end_date], check postage (BM import),
    parcel billing (mailing date on billing_records), and WS3 presort (mail_date).

    Dates in ``ws3_off_dates`` skip the WS3 requirement (sorter down / flats
    not processed) but still need postage and parcels.

    Dates on/after ``TRANSACTIONS_REQUIRED_FROM`` also require a
    Transactions-by-Account import.

    ``parcel_anomalies`` is a data-quality warning only: it does not flip
    ``ready`` to false when source files are present. Processing leftover
    issues also leave ``ready`` true so the user can acknowledge and still
    create daily files, or cancel.
    """
    expected = _business_days_in_range(
        start_date, end_date, closed_date_set(conn)
    )
    expected_set = set(expected)

    postage_days = {
        r[0]
        for r in conn.execute(
            """
            SELECT DISTINCT file_date FROM postage_imports
            WHERE file_date BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchall()
    }

    ts_date = _billing_ts_date_sql("time_stamp")
    parcel_days = {
        r[0]
        for r in conn.execute(
            f"""
            SELECT DISTINCT {ts_date} AS d
            FROM billing_records
            WHERE {ts_date} BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchall()
        if r[0]
    }

    ws3_days = {
        r[0]
        for r in conn.execute(
            """
            SELECT DISTINCT mail_date FROM ws3_mail_runs
            WHERE mail_date BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchall()
    }

    txn_days = {
        r[0]
        for r in conn.execute(
            """
            SELECT DISTINCT mail_date FROM account_txn_imports
            WHERE mail_date BETWEEN ? AND ?
            """,
            (start_date, end_date),
        ).fetchall()
        if r[0]
    }
    txn_required = {d for d in expected if d >= TRANSACTIONS_REQUIRED_FROM}

    missing_postage = sorted(expected_set - postage_days)
    missing_parcel = sorted(expected_set - parcel_days)
    missing_ws3 = sorted(expected_set - ws3_days - ws3_off_date_set(conn))
    missing_txn = sorted(txn_required - txn_days)

    ready = (
        len(expected) > 0
        and not missing_postage
        and not missing_parcel
        and not missing_ws3
        and not missing_txn
    )

    day_ready = {
        d: (
            d not in missing_postage
            and d not in missing_parcel
            and d not in missing_ws3
            and d not in missing_txn
        )
        for d in expected
    }

    import exports

    daily_reports: list[dict[str, Any]] = []
    for d in expected:
        status = exports.daily_report_set_status(d) or {}
        skipped = status.get("skipped") or []
        failed = status.get("failed") or []
        blocked, issues, review = daily_generation_blocked(conn, d) if day_ready[d] else (
            False,
            [],
            get_daily_review(conn, d),
        )
        review_status = (review or {}).get("status")
        if not day_ready[d]:
            daily_reports.append(
                {
                    "date": d,
                    "complete": False,
                    "folder_relative": None,
                    "skipped": skipped,
                    "failed": failed,
                    "issues": issues,
                    "review_status": review_status,
                    "blocked": False,
                }
            )
            continue
        complete = exports.daily_report_set_complete(d, conn=conn)
        daily_reports.append(
            {
                "date": d,
                "complete": complete,
                "folder_relative": (
                    f"PostageReports/DailyReports/{exports.daily_report_folder_name(d)}"
                    if complete
                    else None
                ),
                "skipped": skipped,
                "failed": failed,
                "issues": issues,
                "review_status": review_status,
                "blocked": bool(blocked) and not complete,
            }
        )

    reports_created = ready and all(item["complete"] for item in daily_reports)
    parcel_anomalies = detect_parcel_account_anomalies(conn, start_date, end_date)
    processing_issues = [
        issue
        for item in daily_reports
        for issue in (item.get("issues") or [])
    ]

    return {
        "ready": ready,
        "start_date": start_date,
        "end_date": end_date,
        "business_day_count": len(expected),
        "missing": {
            "postage": missing_postage,
            "parcel": missing_parcel,
            "ws3_presort": missing_ws3,
            "transactions": missing_txn,
        },
        "reports_created": reports_created,
        "daily_reports": daily_reports,
        "parcel_anomalies": parcel_anomalies,
        "processing_issues": processing_issues,
    }


def query_noclass_records(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
    parent_number: int | None = None,
    customer_number: int | None = None,
) -> list[dict[str, Any]]:
    """
    Postage rows in [start_date, end_date] whose mail_class is a "non-class" presort
    code (NOCLASS / OTHERCLS), scoped to the selected account.

    Scope follows the dashboard account filter: a specific child uses its own account,
    a parent includes all of its children (plus the parent's own account). Returns an
    empty list when neither parent_number nor customer_number is provided.
    """
    if customer_number is not None:
        account_filter = "c.customer_number = ?"
        account_params: list[Any] = [int(customer_number)]
    elif parent_number is not None:
        account_filter = "(c.parent_number = ? OR c.customer_number = ?)"
        account_params = [int(parent_number), int(parent_number)]
    else:
        return []

    sql = f"""
        SELECT p.file_date,
               p.account_code,
               c.customer_name,
               UPPER(p.mail_class) AS mail_class,
               SUM(p.pieces) AS pieces
        FROM postage_data p
        JOIN customers c ON p.account_code = c.customer_number
        WHERE p.file_date BETWEEN ? AND ?
          AND UPPER(p.mail_class) IN ('NOCLASS', 'OTHERCLS')
          AND {account_filter}
        GROUP BY p.file_date, p.account_code, UPPER(p.mail_class)
        ORDER BY p.file_date, c.customer_name, mail_class
    """
    cur = conn.execute(sql, [start_date, end_date, *account_params])
    out: list[dict[str, Any]] = []
    for r in cur.fetchall():
        out.append(
            {
                "file_date": str(r["file_date"]),
                "account_code": int(r["account_code"]),
                "customer_name": r["customer_name"],
                "mail_class": str(r["mail_class"]),
                "pieces": int(r["pieces"] or 0),
            }
        )
    return out


def query_summary(
    conn: sqlite3.Connection,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    postage_customers: list[dict[str, Any]] = []
    cur = conn.execute(
        """
        SELECT c.customer_number, c.customer_name,
               COALESCE(SUM(p.pieces), 0) AS pieces,
               COALESCE(SUM(p.total_cost), 0) AS cost
        FROM customers c
        LEFT JOIN postage_data p ON p.account_code = c.customer_number
            AND p.file_date BETWEEN ? AND ?
            AND (p.weight_oz IS NULL OR p.weight_oz <= 13)
        GROUP BY c.customer_number, c.customer_name
        ORDER BY c.customer_name COLLATE NOCASE
        """,
        (start_date, end_date),
    )
    for r in cur.fetchall():
        postage_customers.append(
            {
                "customer_number": r["customer_number"],
                "customer_name": r["customer_name"],
                "pieces": int(r["pieces"] or 0),
                "cost": round(float(r["cost"] or 0), 2),
                "unmatched": False,
            }
        )

    cur = conn.execute(
        """
        SELECT p.account_code AS account_code,
               COALESCE(SUM(p.pieces), 0) AS pieces,
               COALESCE(SUM(p.total_cost), 0) AS cost
        FROM postage_data p
        WHERE p.file_date BETWEEN ? AND ?
          AND (p.weight_oz IS NULL OR p.weight_oz <= 13)
          AND NOT EXISTS (
              SELECT 1 FROM customers c WHERE c.customer_number = p.account_code
          )
        GROUP BY p.account_code
        ORDER BY p.account_code
        """,
        (start_date, end_date),
    )
    for r in cur.fetchall():
        pieces = int(r["pieces"] or 0)
        cost = round(float(r["cost"] or 0), 2)
        if pieces == 0 and cost == 0.0:
            continue
        postage_customers.append(
            {
                "customer_number": int(r["account_code"]),
                "customer_name": "Unmatched",
                "pieces": pieces,
                "cost": cost,
                "unmatched": True,
            }
        )

    postage_classes: list[dict[str, Any]] = []
    cur = conn.execute(
        """
        SELECT mail_class,
               SUM(pieces) AS pieces,
               SUM(total_cost) AS cost
        FROM postage_data
        WHERE file_date BETWEEN ? AND ?
          AND (weight_oz IS NULL OR weight_oz <= 13)
        GROUP BY mail_class
        ORDER BY pieces DESC
        """,
        (start_date, end_date),
    )
    for r in cur.fetchall():
        postage_classes.append(
            {
                "mail_class": r["mail_class"],
                "pieces": int(r["pieces"] or 0),
                "cost": round(float(r["cost"] or 0), 2),
            }
        )

    ts_date = _billing_ts_date_sql("br.time_stamp")
    parcel_customers: list[dict[str, Any]] = []
    cur = conn.execute(
        f"""
        SELECT c.customer_number, c.customer_name,
               COUNT(br.id) AS pieces,
               COALESCE(SUM(br.billing_amount), 0) AS billed
        FROM customers c
        LEFT JOIN billing_records br ON br.custom_account_code = c.customer_number
            AND {ts_date} BETWEEN ? AND ?
            AND br.weight_oz IS NOT NULL AND br.weight_oz > 0
        GROUP BY c.customer_number, c.customer_name
        ORDER BY c.customer_name COLLATE NOCASE
        """,
        (start_date, end_date),
    )
    for r in cur.fetchall():
        parcel_customers.append(
            {
                "customer_number": r["customer_number"],
                "customer_name": r["customer_name"],
                "pieces": int(r["pieces"] or 0),
                "cost": round(float(r["billed"] or 0), 2),
                "unmatched": False,
            }
        )

    cur = conn.execute(
        f"""
        SELECT br.custom_account_code AS account_code,
               COUNT(br.id) AS pieces,
               COALESCE(SUM(br.billing_amount), 0) AS billed
        FROM billing_records br
        WHERE {ts_date} BETWEEN ? AND ?
          AND br.weight_oz IS NOT NULL AND br.weight_oz > 0
          AND br.custom_account_code IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM customers c WHERE c.customer_number = br.custom_account_code
          )
        GROUP BY br.custom_account_code
        ORDER BY br.custom_account_code
        """,
        (start_date, end_date),
    )
    for r in cur.fetchall():
        pieces = int(r["pieces"] or 0)
        cost = round(float(r["billed"] or 0), 2)
        if pieces == 0 and cost == 0.0:
            continue
        parcel_customers.append(
            {
                "customer_number": int(r["account_code"]),
                "customer_name": "Unmatched",
                "pieces": pieces,
                "cost": cost,
                "unmatched": True,
            }
        )

    cur = conn.execute(
        f"""
        SELECT COUNT(br.id) AS pieces,
               COALESCE(SUM(br.billing_amount), 0) AS billed
        FROM billing_records br
        WHERE {ts_date} BETWEEN ? AND ?
          AND br.weight_oz IS NOT NULL AND br.weight_oz > 0
          AND br.custom_account_code IS NULL
        """,
        (start_date, end_date),
    )
    r_null = cur.fetchone()
    if r_null and int(r_null["pieces"] or 0) > 0:
        parcel_customers.append(
            {
                "customer_number": None,
                "customer_name": "Unmatched",
                "pieces": int(r_null["pieces"] or 0),
                "cost": round(float(r_null["billed"] or 0), 2),
                "unmatched": True,
            }
        )

    parcel_classes: list[dict[str, Any]] = []
    cur = conn.execute(
        f"""
        SELECT br.usps_mail_class AS mail_class,
               COUNT(*) AS pieces,
               COALESCE(SUM(br.billing_amount), 0) AS cost
        FROM billing_records br
        WHERE {ts_date} BETWEEN ? AND ?
          AND br.weight_oz IS NOT NULL AND br.weight_oz > 0
        GROUP BY br.usps_mail_class
        ORDER BY pieces DESC
        """,
        (start_date, end_date),
    )
    for r in cur.fetchall():
        parcel_classes.append(
            {
                "mail_class": r["mail_class"] or "",
                "pieces": int(r["pieces"] or 0),
                "cost": round(float(r["cost"] or 0), 2),
            }
        )

    imports: list[dict[str, Any]] = []
    cur = conn.execute(
        """
        SELECT file_name, file_date AS d, row_count, imported_at, 'Postage' AS type
        FROM postage_imports
        WHERE file_date BETWEEN ? AND ?
        UNION ALL
        SELECT file_name, NULL AS d, row_count, imported_at, 'Billing' AS type
        FROM billing_imports
        WHERE date(imported_at) BETWEEN ? AND ?
        ORDER BY imported_at DESC
        """,
        (start_date, end_date, start_date, end_date),
    )
    for r in cur.fetchall():
        imports.append(
            {
                "file_name": r["file_name"],
                "file_date": r["d"],
                "row_count": r["row_count"],
                "imported_at": r["imported_at"],
                "type": r["type"],
            }
        )

    post_pieces = sum(c["pieces"] for c in postage_customers)
    post_cost = sum(c["cost"] for c in postage_customers)
    par_pieces = sum(c["pieces"] for c in parcel_customers)
    par_cost = sum(c["cost"] for c in parcel_customers)

    return {
        "date_range": {"start": start_date, "end": end_date},
        "postage": {
            "total_pieces": post_pieces,
            "total_cost": round(post_cost, 2),
            "by_customer": postage_customers,
            "by_class": postage_classes,
        },
        "parcels": {
            "total_pieces": par_pieces,
            "total_billed": round(par_cost, 2),
            "by_customer": parcel_customers,
            "by_class": parcel_classes,
        },
        "imports": imports,
    }
