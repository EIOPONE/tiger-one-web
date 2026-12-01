"""Extra work: recorded by the driver, must be accepted by the customer before sign-off."""
import pytest

from app import crud, models


def _make(db):
    from tests.test_drop_adjustments import _setup
    return _setup(db)[1]


def test_extra_work_blocks_signoff_until_accepted(db):
    delivery = _make(db)
    crud.add_extra_work(db, delivery, "Extra pump hour", 1, "hrs", "120", "Dan")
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
