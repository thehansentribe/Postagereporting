"""Tests for GET /api/system/backup."""

from __future__ import annotations

import importlib
import json
import tempfile
import zipfile
from pathlib import Path

import pytest

import backup_restore
import db as dbmod
import watcher as watchermod

pytest.importorskip("flask")


def _client(monkeypatch, root: Path):
    monkeypatch.setattr(dbmod, "ROOT", root)
    monkeypatch.setattr(dbmod, "DB_PATH", root / "postage.db")
    monkeypatch.setattr(watchermod, "REPORTS_DIR", root / "reports")
    monkeypatch.setattr(watchermod, "WATCH_DIR", root / "watch")
    monkeypatch.setattr(watchermod, "PROCESSED_INPUT_ARCHIVE", root / "processed")
    monkeypatch.setattr(watchermod, "INPUT_DIR", root / "input")
    dbmod.init_db()
    watchermod.ensure_dirs()

    import app as appmod

    appmod = importlib.reload(appmod)
    monkeypatch.setattr(appmod, "_ensure_watcher", lambda: None)
    appmod.app.config.update(TESTING=True)
    return appmod.app.test_client()


def test_system_backup_downloads_valid_zip(monkeypatch, tmp_path):
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "sample.txt").write_text("ok", encoding="utf-8")

    client = _client(monkeypatch, tmp_path)
    r = client.get("/api/system/backup?include_archives=0")

    assert r.status_code == 200
    assert r.mimetype == "application/zip"
    assert "attachment" in (r.headers.get("Content-Disposition") or "").lower()
    assert r.headers.get("Content-Disposition", "").endswith(".zip")

    data = r.get_data()
    assert data[:2] == b"PK"
    out = tmp_path / "response.zip"
    out.write_bytes(data)
    with zipfile.ZipFile(out) as zf:
        manifest = json.loads(zf.read(backup_restore.MANIFEST_NAME))
        assert manifest["app"] == backup_restore.APP_MARKER
        assert "postage.db" in zf.namelist()
        assert "reports/sample.txt" in zf.namelist()
