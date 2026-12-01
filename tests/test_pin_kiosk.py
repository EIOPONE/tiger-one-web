"""Base-tablet PIN kiosk: PIN checks with lockout, and clock in/out states."""
from datetime import datetime, timedelta, timezone

import pytest

from app import crud, models


@pytest.fixture(autouse=True)
def _clear_lockouts():
    crud._kiosk_failures.clear()
    yield
    crud._kiosk_failures.clear()


def _driver(db, name="Dan Driver", username="dan", pin="4821"):
    d = crud.create_driver(db, name, username, pin)
    db.commit()
    return d


def test_right_pin_passes_wrong_pin_fails(db):
    d = _driver(db)
    assert crud.verify_kiosk_pin(db, d.user_id, "4821").user_id == d.user_id
    with pytest.raises(PermissionError, match="Wrong PIN"):
        crud.verify_kiosk_pin(db, d.user_id, "0000")


def test_five_wrong_pins_lock_the_driver_out_even_for_the_right_pin(db):
    d = _driver(db)
    for _ in range(4):
        with pytest.raises(PermissionError, match="Wrong PIN"):
            crud.verify_kiosk_pin(db, d.user_id, "1111")
    with pytest.raises(PermissionError, match="Too many"):
        crud.verify_kiosk_pin(db, d.user_id, "1111")
    with pytest.raises(PermissionError, match="Too many"):
        crud.verify_kiosk_pin(db, d.user_id, "4821")  # locked, even with the correct PIN


def test_lockout_is_per_driver_and_a_good_pin_resets_the_count(db):
    dan = _driver(db)
    sam = _driver(db, "Sam Driver", "sam", "1234")
    for _ in range(3):
        with pytest.raises(PermissionError):
            crud.verify_kiosk_pin(db, dan.user_id, "9999")
    crud.verify_kiosk_pin(db, dan.user_id, "4821")  # resets
    for _ in range(4):
        with pytest.raises(PermissionError, match="Wrong PIN"):
            crud.verify_kiosk_pin(db, dan.user_id, "9999")
    assert crud.verify_kiosk_pin(db, sam.user_id, "1234")  # unaffected


def test_office_users_and_unknown_ids_cannot_use_the_kiosk(db):
    admin = db.query(models.AppUser).filter_by(username="admin").one()
    with pytest.raises(ValueError):
        crud.verify_kiosk_pin(db, admin.user_id, "tigerone")
    with pytest.raises(ValueError):
        crud.verify_kiosk_pin(db, 9999, "1234")


def test_kiosk_states_are_just_out_or_on_shift(db):
    d = _driver(db)
    assert crud.driver_kiosk_states(db)[d.user_id] == "out"
    crud.start_activity(db, d.user_id, "On Shift", source="pin_kiosk")
    db.commit()
    assert crud.driver_kiosk_states(db)[d.user_id] == "on_shift"
    crud.clock_out(db, d.user_id)
    db.commit()
    assert crud.driver_kiosk_states(db)[d.user_id] == "out"
