"""Extra work: recorded by the driver, must be accepted by the customer before sign-off."""
from decimal import Decimal

import pytest

from app import crud, models


def _make(db):
    from tests.test_drop_adjustments import _setup
    return _setup(db)[1]


def test_extra_work_blocks_signoff_until_accepted(db):
    delivery = _make(db)
    crud.add_extra_work(db, delivery, "Extra pump hour", 1, "hrs", None, "Dan")
    db.commit()
    with pytest.raises(ValueError, match="accept"):
        crud.record_pod(db, delivery, "Foreman", "s.png", "", None, None)
    crud.record_pod(db, delivery, "Foreman", "s.png", "", None, None, accepted_extras=True)
    db.commit()
    extra = delivery.extras[0]
    assert extra.accepted_by == "Foreman" and extra.accepted_at and "immediate" in extra.terms_text
    assert extra in crud.open_extra_work(db)
    crud.acknowledge_extra_work(db, extra.extra_id, "Office")
    assert crud.open_extra_work(db) == []


def test_extra_work_validation_and_removal(db):
    delivery = _make(db)
    with pytest.raises(ValueError):
        crud.add_extra_work(db, delivery, "  ", None, "", None, "Dan")
    with pytest.raises(ValueError):
        crud.add_extra_work(db, delivery, "x", "abc", "", None, "Dan")
    row = crud.add_extra_work(db, delivery, "Wash-out", None, "", None, "Dan")
    crud.remove_extra_work(db, delivery, row.extra_id)
    assert delivery.extras == []
    crud.record_pod(db, delivery, "Foreman", "s.png", "", None, None)  # no extras: signs fine


def test_catalogue_extra_is_priced_from_office_price_list_and_options_listed(db):
    delivery = _make(db)
    prod = crud.save_product(db, {"code": "PUMP", "name": "Pump hour", "description": "", "sell_unit": "hr",
                                  "default_unit_price": 85}, [])
    db.commit()
    assert prod in crud.extra_work_options(db)
    row = crud.add_extra_work(db, delivery, "", "2", "", prod.product_id, "Dan")
    assert row.description == "Pump hour" and row.unit == "hr" and row.amount == Decimal("170.00")
    with pytest.raises(ValueError):
        crud.add_extra_work(db, delivery, "", "1", "", 99999, "Dan")


def test_extra_concrete_delivered_must_be_acknowledged_too(db):
    delivery = _make(db)
    item = delivery.order.items[0]
    crud.adjust_delivered_quantities(db, delivery, {item.order_item_id: "9"}, "", "Sam")
    db.commit()
    drops = crud.pending_extra_deliveries(db, delivery)
    assert len(drops) == 1 and drops[0]["extra"] == Decimal("2")
    with pytest.raises(ValueError, match="accept"):
        crud.record_pod(db, delivery, "Foreman", "s.png", "", None, None)
    crud.record_pod(db, delivery, "Foreman", "s.png", "", None, None, accepted_extras=True)
    assert crud.pending_extra_deliveries(db, delivery) == []


def test_reducing_quantity_needs_no_acknowledgement(db):
    delivery = _make(db)
    item = delivery.order.items[0]
    crud.adjust_delivered_quantities(db, delivery, {item.order_item_id: "5"}, "", "Sam")
    db.commit()
    assert crud.pending_extra_deliveries(db, delivery) == []
    crud.record_pod(db, delivery, "Foreman", "s.png", "", None, None)


def test_raised_then_lowered_back_is_not_an_extra(db):
    delivery = _make(db)
    item = delivery.order.items[0]
    crud.adjust_delivered_quantities(db, delivery, {item.order_item_id: "9"}, "", "Sam")
    crud.adjust_delivered_quantities(db, delivery, {item.order_item_id: "7"}, "", "Sam")
    db.commit()
    assert crud.pending_extra_deliveries(db, delivery) == []
