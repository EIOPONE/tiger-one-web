"""Office <-> driver chat."""
import pytest

from app import crud, models


def _driver(db, name="Sam Driver", username="sam"):
    return crud.create_office_user(db, name, username, "1234", "Driver")


def test_send_and_read_both_ways(db):
    d = _driver(db)
    crud.send_message(db, d.user_id, "Gate code is 4412", "Office", from_office=True)
    crud.send_message(db, d.user_id, "Thanks, on my way", "Sam Driver", from_office=False)
    db.commit()
    assert crud.unread_for_driver(db, d.user_id) == 1
    assert crud.unread_for_office(db) == 1
    crud.mark_thread_read(db, d.user_id, reader_is_office=False)  # driver opens chat
    assert crud.unread_for_driver(db, d.user_id) == 0 and crud.unread_for_office(db) == 1
    crud.mark_thread_read(db, d.user_id, reader_is_office=True)
    assert crud.unread_for_office(db) == 0
    assert [m.body for m in crud.get_thread(db, d.user_id)] == ["Gate code is 4412", "Thanks, on my way"]


def test_threads_are_per_driver_and_after_id_filters(db):
    a, b = _driver(db, "A One", "a"), _driver(db, "B Two", "b")
    m1 = crud.send_message(db, a.user_id, "hi A", "Office", True)
    crud.send_message(db, b.user_id, "hi B", "Office", True)
    m3 = crud.send_message(db, a.user_id, "again A", "Office", True)
    assert [m.body for m in crud.get_thread(db, a.user_id)] == ["hi A", "again A"]
    assert [m.body for m in crud.get_thread(db, a.user_id, after_id=m1.message_id)] == ["again A"]
    assert crud.unread_for_driver(db, b.user_id) == 1


def test_validation(db):
    d = _driver(db)
    for bad in ("", "   ", "x" * 2001):
        with pytest.raises(ValueError):
            crud.send_message(db, d.user_id, bad, "Office", True)
    with pytest.raises(ValueError):
        crud.send_message(db, 99999, "hi", "Office", True)
    admin = db.query(models.AppUser).filter_by(username="admin").one()
    with pytest.raises(ValueError):  # can only message drivers
        crud.send_message(db, admin.user_id, "hi", "Office", True)


def test_conversation_list_orders_unread_first(db):
    a, b = _driver(db, "A One", "a"), _driver(db, "B Two", "b")
    crud.send_message(db, a.user_id, "old", "Office", True)
    crud.send_message(db, b.user_id, "I'm stuck", "B Two", False)
    convs = crud.office_conversations(db)
    assert convs[0]["driver"].user_id == b.user_id and convs[0]["unread"] == 1


def test_office_message_triggers_push(db, monkeypatch):
    d = _driver(db)
    sent = []
    monkeypatch.setattr(crud.push_client, "is_configured", lambda: True)
    db.add(models.PushSubscription(driver_user_id=d.user_id, endpoint="e", p256dh="p", auth="a")); db.flush()
    monkeypatch.setattr(crud.push_client, "send_push", lambda *a: sent.append(a) or crud.push_client.PushResult(sent=True))
    crud.send_message(db, d.user_id, "Call me", "Dan", True)
    assert sent and sent[0][3] == "Message from Dan" and sent[0][5] == "/driver/messages"
    crud.send_message(db, d.user_id, "ok", "Sam Driver", False)  # driver->office sends no push
    assert len(sent) == 1


def test_broadcast_reaches_every_active_driver_with_own_read_receipts(db):
    a, b = _driver(db, "A One", "a"), _driver(db, "B Two", "b")
    sent = crud.send_broadcast(db, "Yard closed Monday", "Dan")
    db.commit()
    assert len(sent) == 2 and all(m.is_broadcast for m in sent)
    assert crud.unread_for_driver(db, a.user_id) == 1 and crud.unread_for_driver(db, b.user_id) == 1
    crud.mark_thread_read(db, a.user_id, reader_is_office=False)
    by_driver = {m.driver_user_id: m for m in sent}
    assert by_driver[a.user_id].read_at is not None and by_driver[b.user_id].read_at is None
    with pytest.raises(ValueError):
        crud.send_broadcast(db, "  ", "Dan")


def test_broadcast_needs_drivers(db):
    with pytest.raises(ValueError):
        crud.send_broadcast(db, "hello", "Dan")


def test_reactions_toggle_replace_and_restrictions(db):
    d, other = _driver(db), _driver(db, "Other", "o")
    msg = crud.send_message(db, d.user_id, "Delivery moved to 2pm", "Dan", True)
    admin = db.query(models.AppUser).filter_by(username="admin").one()
    crud.toggle_reaction(db, msg.message_id, d.user_id, "👍", only_driver_id=d.user_id)
    crud.toggle_reaction(db, msg.message_id, admin.user_id, "👍")
    r = crud.reactions_for(db, [msg.message_id], d.user_id)[msg.message_id]
    assert r == [{"emoji": "👍", "count": 2, "mine": True}]
    crud.toggle_reaction(db, msg.message_id, d.user_id, "👍", only_driver_id=d.user_id)   # same again removes
    assert crud.reactions_for(db, [msg.message_id], d.user_id)[msg.message_id][0]["count"] == 1
    crud.toggle_reaction(db, msg.message_id, admin.user_id, "❤️")                         # different replaces
    assert crud.reactions_for(db, [msg.message_id], admin.user_id)[msg.message_id] == [{"emoji": "❤️", "count": 1, "mine": True}]
    with pytest.raises(ValueError):
        crud.toggle_reaction(db, msg.message_id, d.user_id, "💩")                         # not in the allowed set
    with pytest.raises(ValueError):                                                       # other driver's thread
        crud.toggle_reaction(db, msg.message_id, other.user_id, "👍", only_driver_id=other.user_id)


def test_unread_by_driver_counts_only_driver_messages(db):
    a, b = _driver(db, "A One", "a"), _driver(db, "B Two", "b")
    crud.send_message(db, a.user_id, "one", "A One", False)
    crud.send_message(db, a.user_id, "two", "A One", False)
    crud.send_message(db, b.user_id, "three", "B Two", False)
    crud.send_message(db, b.user_id, "from office", "Dan", True)
    assert crud.unread_by_driver(db) == {a.user_id: 2, b.user_id: 1}
    crud.mark_thread_read(db, a.user_id, reader_is_office=True)
    assert crud.unread_by_driver(db) == {b.user_id: 1}
