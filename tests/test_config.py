import pytest

from family_finance.config import load_settings


def test_cloud_only_rejects_local_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("CLOUD_ONLY", "true")
    monkeypatch.setenv("CLOUD_DATA_ROOT", "/var/data")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "ledger.sqlite3"))
    monkeypatch.setenv("RECEIPTS_DIR", str(tmp_path / "receipts"))

    with pytest.raises(RuntimeError, match="DATABASE_PATH"):
        load_settings()


def test_cloud_only_accepts_render_disk_paths(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("CLOUD_ONLY", "true")
    monkeypatch.setenv("CLOUD_DATA_ROOT", "/var/data")
    monkeypatch.setenv("DATABASE_PATH", "/var/data/family_finance.sqlite3")
    monkeypatch.setenv("RECEIPTS_DIR", "/var/data/receipts")

    settings = load_settings()

    assert str(settings.database_path) == "/var/data/family_finance.sqlite3"
    assert str(settings.receipts_dir) == "/var/data/receipts"
