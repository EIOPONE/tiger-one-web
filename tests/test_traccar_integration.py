"""Traccar integration tests (drivers are tracked by their tablet, not the truck). No live Traccar server to test against yet,
so these monkeypatch traccar_client's HTTP calls with fake device/position
data — this proves the actual matching logic (Traccar's internal device id
vs. the human-friendly identifier typed into Traccar Client) and that a
Traccar outage never breaks anything else, ahead of having a real server
to point at."""
from datetime import datetime, timezone

import pytest

from app import crud, traccar_client


@pytest.fixture()
def fake_traccar(monkeypatch):
    state = {"devices": [], "positions": [], "fail": False}

    def fake_get_devices(base_url, username, password):
        if state["fail"]:
            raise traccar_client.TraccarError("simulated outage")
        return state["devices"]

    def fake_get_positions(base_url, username, password):
        if state["fail"]:
            raise traccar_client.TraccarError("simulated outage")
        return state["positions"]

    monkeypatch.setattr(traccar_client, "get_devices", fake_get_devices)
    monkeypatch.setattr(traccar_client, "get_positions", fake_get_positions)
    return state


def test_sync_matches_device_by_unique_id_not_internal_id(db, fake_traccar):
    """Positions are keyed by Traccar's internal numeric id, not the
    friendly identifier (e.g. 'TC01') typed into Traccar Client — this is
    the trickiest part of the integration to get right."""
    vehicle = crud.create_driver(db, "Dan Driver", "dan", "4821", traccar_device_id="TC01")
    db.commit()

    fake_traccar["devices"] = [{"id": 42, "uniqueId": "TC01"}]
    fake_traccar["positions"] = [{"deviceId": 42, "latitude": 52.6336, "longitude": -1.1362, "fixTime": "2026-09-01T08:30:00Z"}]

    updated = crud.sync_driver_positions(db, "https://traccar.example.com", "user", "pass")
    db.commit()

    assert updated == 1
    assert float(vehicle.last_latitude) == pytest.approx(52.6336, abs=0.0001)
    assert float(vehicle.last_longitude) == pytest.approx(-1.1362, abs=0.0001)
    assert vehicle.last_position_at.year == 2026


def test_sync_ignores_drivers_without_a_traccar_device_id(db, fake_traccar):
    crud.create_driver(db, "No Tablet", "nt", "4821")  # no traccar_device_id set
    db.commit()

    fake_traccar["devices"] = [{"id": 1, "uniqueId": "SOMETHING-ELSE"}]
    fake_traccar["positions"] = [{"deviceId": 1, "latitude": 1.0, "longitude": 1.0, "fixTime": "2026-09-01T08:30:00Z"}]

    updated = crud.sync_driver_positions(db, "https://traccar.example.com", "user", "pass")
    assert updated == 0


def test_sync_ignores_devices_with_no_matching_driver(db, fake_traccar):
    crud.create_driver(db, "Dan Driver", "dan", "4821", traccar_device_id="TC01")
    db.commit()

    fake_traccar["devices"] = [{"id": 99, "uniqueId": "SOME-OTHER-TRUCK"}]
    fake_traccar["positions"] = [{"deviceId": 99, "latitude": 1.0, "longitude": 1.0, "fixTime": "2026-09-01T08:30:00Z"}]

    updated = crud.sync_driver_positions(db, "https://traccar.example.com", "user", "pass")
    assert updated == 0


def test_sync_never_raises_on_traccar_outage(db, fake_traccar):
    """A Traccar server being down (or not set up yet) must never crash
    anything else in the app — same principle as the Xero push functions."""
    crud.create_driver(db, "Dan Driver", "dan", "4821", traccar_device_id="TC01")
    db.commit()
    fake_traccar["fail"] = True

    updated = crud.sync_driver_positions(db, "https://traccar.example.com", "user", "pass")
    assert updated == 0  # no exception raised


def test_driver_can_be_created_without_a_tablet_and_vehicles_have_no_tracking_field(db, fake_traccar):
    driver = crud.create_driver(db, "Dan", "dan", "4821")
    vehicle = crud.save_vehicle(db, "tc03", "small mixer")
    db.commit()
    assert driver.traccar_device_id is None and driver.last_latitude is None
    assert vehicle.registration == "TC03"


def test_relinking_a_driver_to_another_tablet_clears_the_old_position(db, fake_traccar):
    driver = crud.create_driver(db, "Dan", "dan", "4821", traccar_device_id="OLD")
    driver.last_latitude, driver.last_longitude = 52.0, -1.0
    db.commit()
    crud.update_driver(db, driver.user_id, "Dan", "dan", "", "NEW")
    assert driver.traccar_device_id == "NEW" and driver.last_latitude is None
    crud.update_driver(db, driver.user_id, "Dan", "dan", "")   # editing other fields leaves the link alone
    assert driver.traccar_device_id == "NEW"


def test_map_label_uses_drivers_current_vehicle_and_job(db, fake_traccar):
    from tests.test_eta import _confirmed_order_with_vehicle
    order, delivery, vehicle = _confirmed_order_with_vehicle(db)
    db.commit()
    assert crud.driver_current_delivery(db, delivery.driver_user_id) is delivery
    assert delivery.vehicle_ref.registration == "TC01"


def test_driver_phone_number_saved_edited_and_kept_when_not_sent(db):
    d = crud.create_driver(db, "Dan", "dan", "4821", phone_number=" 07700 900123 ")
    assert d.phone_number == "07700 900123"
    crud.update_driver(db, d.user_id, "Dan", "dan", "")            # not sent -> unchanged
    assert d.phone_number == "07700 900123"
    crud.update_driver(db, d.user_id, "Dan", "dan", "", None, "07700 900456")
    assert d.phone_number == "07700 900456"
    crud.update_driver(db, d.user_id, "Dan", "dan", "", None, "")  # cleared
    assert d.phone_number is None
