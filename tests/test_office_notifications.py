"""Desktop (web push) notifications for office users."""
from app import crud, models, push_client
from tests.test_drop_adjustments import _setup


def _wire(db, monkeypatch):
    sent = []
    monkeypatch.setattr(crud.push_client, "is_configured", lambda: True)
    monkeypatch.setattr(crud.push_client, "send_push",
                        lambda endpoint, p, a, title, body, url="/": sent.append((endpoint, title, body, url)) or push_client.PushResult(sent=True))
    return sent


def _subscribe(db, user, endpoint):
    crud.save_push_subscription(db, user.user_id, endpoint, "p", "a")
    db.commit()


def test_driver_message_notifies_office_only(db, monkeypatch):
    sent = _wire(db, monkeypatch)
    admin = db.query(models.AppUser).filter_by(username="admin").one()
    driver = crud.create_office_user(db, "Sam Driver", "sam", "1234", "Driver")
    _subscribe(db, admin, "office-pc"); _subscribe(db, driver, "sam-tablet")
    crud.send_message(db, driver.user_id, "Gate locked", "Sam Driver", from_office=False)
    assert [s[0] for s in sent] == ["office-pc"] and sent[0][1] == "💬 Sam Driver" and "/messages?driver=" in sent[0][3]


def test_office_message_notifies_driver_not_office(db, monkeypatch):
    sent = _wire(db, monkeypatch)
    admin = db.query(models.AppUser).filter_by(username="admin").one()
    driver = crud.create_office_user(db, "Sam Driver", "sam", "1234", "Driver")
    _subscribe(db, admin, "office-pc"); _subscribe(db, driver, "sam-tablet")
    crud.send_message(db, driver.user_id, "Ring the foreman", "Dan", from_office=True)
    assert [s[0] for s in sent] == ["sam-tablet"]


def test_drop_update_and_delivery_notify_office(db, monkeypatch):
    sent = _wire(db, monkeypatch)
    admin = db.query(models.AppUser).filter_by(username="admin").one()
    _subscribe(db, admin, "office-pc")
    order, delivery = _setup(db)
    crud.adjust_delivered_quantities(db, delivery, {order.items[0].order_item_id: "9"}, "", "Sam")
    assert sent[-1][1].startswith("Drop updated") and "7 → 9" in sent[-1][2] and sent[-1][3] == "/drop-updates"
    crud.record_pod(db, delivery, "Foreman", "sig.png", "", None, None, accepted_extras=True)
    assert sent[-1][1].startswith("Delivered") and "Foreman" in sent[-1][2]


def test_expired_subscription_is_removed_and_unconfigured_is_noop(db, monkeypatch):
    admin = db.query(models.AppUser).filter_by(username="admin").one()
    _subscribe(db, admin, "dead")
    monkeypatch.setattr(crud.push_client, "is_configured", lambda: False)
    crud.notify_office(db, "x", "y")  # no keys configured: nothing happens, nothing raises
    assert db.query(models.PushSubscription).count() == 1
    monkeypatch.setattr(crud.push_client, "is_configured", lambda: True)
    monkeypatch.setattr(crud.push_client, "send_push", lambda *a: push_client.PushResult(sent=False, expired=True))
    crud.notify_office(db, "x", "y")
    assert db.query(models.PushSubscription).count() == 0


def test_send_test_push(db, monkeypatch):
    sent = _wire(db, monkeypatch)
    admin = db.query(models.AppUser).filter_by(username="admin").one()
    assert crud.send_test_push(db, admin.user_id) == 0   # nothing registered yet
    _subscribe(db, admin, "office-pc")
    assert crud.send_test_push(db, admin.user_id) == 1 and sent[-1][1] == "Tiger One test"
    monkeypatch.setattr(crud.push_client, "is_configured", lambda: False)
    assert crud.send_test_push(db, admin.user_id) == -1
