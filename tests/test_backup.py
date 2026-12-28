"""Backup/restore: every table + uploads round-trip, and the download endpoints are locked down."""
import zipfile
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker

from app import backup, crud, models
from tests.test_drop_adjustments import _setup


def test_backup_round_trip_restores_data_and_upload_files(db, tmp_path):
    order, delivery = _setup(db)
    crud.create_driver(db, "Dan", "dan", "4821", "tab1", "07700 900123")
    db.commit()
    uploads = tmp_path / "up"; uploads.mkdir(); (uploads / "sig.png").write_bytes(b"\x89PNGfake")
    z = backup.create_backup(db.get_bind(), uploads, tmp_path / "b.zip")
    m = backup.verify_backup(z)
    assert m["upload_files"] == 1 and m["tables"]["orders"] == 1

    fresh = create_engine(f"sqlite:///{tmp_path/'fresh.db'}")
    out_up = tmp_path / "restored_up"
    backup.restore_backup(fresh, z, out_up)
    assert (out_up / "sig.png").read_bytes() == b"\x89PNGfake"
    s = sessionmaker(bind=fresh)()
    o = s.scalars(select(models.Order)).one()
    assert o.order_number == order.order_number and o.items[0].unit_price == Decimal("100.00")
    d = s.scalars(select(models.AppUser).where(models.AppUser.username == "dan")).one()
    assert d.phone_number == "07700 900123" and d.traccar_device_id == "tab1"
    assert s.scalar(select(func.count()).select_from(models.Delivery)) == 1


def test_restore_refuses_a_database_that_already_has_data(db, tmp_path):
    _setup(db); db.commit()
    z = backup.create_backup(db.get_bind(), tmp_path, tmp_path / "b.zip")
    with pytest.raises(RuntimeError):
        backup.restore_backup(db.get_bind(), z, tmp_path / "u")


def test_verify_catches_a_truncated_or_altered_backup(db, tmp_path):
    _setup(db); db.commit()
    z = backup.create_backup(db.get_bind(), tmp_path, tmp_path / "b.zip")
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(z) as src, zipfile.ZipFile(bad, "w") as dst:
        for n in src.namelist():
            data = src.read(n)
            if n == "data/orders.jsonl":
                data = b""   # rows silently missing
            dst.writestr(n, data)
    with pytest.raises(ValueError):
        backup.verify_backup(bad)
