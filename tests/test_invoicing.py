"""Tiger One invoicing: raising from orders (with extras), draft editing, revise/credit, numbering."""
from decimal import Decimal

import pytest

from app import crud, models
from tests.test_drop_adjustments import _setup


def _order_with_extra(db, price_product=True):
    order, delivery = _setup(db)  # 7 m3 @ £100, tax 20
    prod = crud.save_product(db, {"code": "PUMP", "name": "Pump hour", "description": "", "sell_unit": "hr",
                                  "default_unit_price": 85}, [])
    db.commit()
    crud.add_extra_work(db, delivery, "", 2, "", prod.product_id if price_product else None, "Dan") if price_product \
        else crud.add_extra_work(db, delivery, "Wash-out", 1, "", None, "Dan")
    crud.record_pod(db, delivery, "Foreman", "s.png", "", None, None, accepted_extras=True)
    db.commit()
    return order, delivery


def test_invoice_from_order_includes_lines_and_accepted_extras_with_vat(db):
    order, _ = _order_with_extra(db)
    inv = crud.create_invoice_for_order(db, order, "Office")
    assert inv.status == "Draft" and inv.invoice_number == "TC-INV-1001"
    assert [l.description for l in inv.lines] == ["C32/40", "Extra: Pump hour"]
    assert inv.subtotal == Decimal("870.00") and inv.tax_total == Decimal("174.00") and inv.total == Decimal("1044.00")
    assert crud.uninvoiced_extras(order) == []


def test_numbers_increment_and_settings_are_editable(db):
    order, _ = _setup(db)
    crud.save_invoice_settings(db, {"invoice_prefix": "TIG-", "next_invoice_number": "250", "payment_days": "7"})
    inv = crud.create_invoice_for_order(db, order, "Office")
    assert inv.invoice_number == "TIG-250" and (inv.due_date - inv.issue_date).days == 7
    assert crud.invoice_settings(db)["next_invoice_number"] == "251"
    with pytest.raises(ValueError):
        crud.save_invoice_settings(db, {"next_invoice_number": "abc"})


def test_unpriced_extra_blocks_sending_until_priced_and_draft_is_editable(db):
    order, _ = _order_with_extra(db, price_product=False)
    inv = crud.create_invoice_for_order(db, order, "Office")
    with pytest.raises(ValueError, match="no price"):
        crud.mark_invoice_sent(db, inv, "whatsapp")
    extra_line = [l for l in inv.lines if l.extra_id][0]
    crud.save_invoice_line(db, inv, extra_line.line_id, "Extra: Wash-out", 1, "", "40")
    assert inv.total == Decimal("888.00")  # (700 + 40) * 1.2
    crud.mark_invoice_sent(db, inv, "whatsapp")
    assert inv.status == "Sent" and inv.sent_via == "whatsapp"
    with pytest.raises(ValueError):
        crud.save_invoice_line(db, inv, None, "late line", 1, "", "5")  # sent invoices are locked


def test_revise_issues_credit_note_and_new_draft_and_extras_follow(db):
    order, _ = _order_with_extra(db)
    inv = crud.create_invoice_for_order(db, order, "Office")
    crud.mark_invoice_sent(db, inv, "email")
    fresh = crud.revise_invoice(db, inv, "Office")
    db.commit()
    credit = [i for i in order.invoices if i.kind == "Credit note"][0]
    assert inv.status == "Credited" and credit.total == -inv.total and credit.invoice_number == "TC-CN-1"
    assert fresh.status == "Draft" and fresh.total == inv.total and fresh.revises_invoice_id == inv.invoice_id
    assert crud.uninvoiced_extras(order) == []   # extras moved onto the new draft
    with pytest.raises(ValueError):
        crud.revise_invoice(db, fresh, "Office")  # drafts aren't revised, they're edited


def test_second_invoice_for_same_order_only_bills_new_extras(db):
    order, delivery = _order_with_extra(db)
    first = crud.create_invoice_for_order(db, order, "Office")
    crud.mark_invoice_sent(db, first, "email")
    with pytest.raises(ValueError, match="already invoiced"):
        crud.create_invoice_for_order(db, order, "Office")
    # a later extra on a (re-opened) delivery gets its own small invoice
    late = models.ExtraWork(delivery_id=delivery.delivery_id, order_id=order.order_id, description="Late wait time",
                            quantity=Decimal(1), unit="hr", amount=Decimal("60"), added_by="Dan",
                            accepted_at=first.created_at, accepted_by="Foreman")
    db.add(late); db.commit(); db.expire(delivery, ["extras"])
    second = crud.create_invoice_for_order(db, order, "Office")
    assert [l.description for l in second.lines] == ["Extra: Late wait time"] and second.total == Decimal("72.00")


def test_delete_draft_frees_extras_and_xero_tracking(db):
    order, _ = _order_with_extra(db)
    inv = crud.create_invoice_for_order(db, order, "Office")
    crud.delete_draft_invoice(db, inv); db.commit()
    assert len(crud.uninvoiced_extras(order)) == 1
    inv2 = crud.create_invoice_for_order(db, order, "Office")
    crud.mark_invoice_sent(db, inv2, "manual")
    assert inv2 in crud.list_invoices(db, not_in_xero=True)
    crud.set_invoice_in_xero(db, inv2, True, "INV-0123")
    assert inv2 not in crud.list_invoices(db, not_in_xero=True)
    crud.mark_invoice_paid(db, inv2); assert inv2.status == "Paid"


def test_whatsapp_number_formats():
    class C: mobile = "07123 456789"; telephone = ""
    assert crud.whatsapp_number(C) == "447123456789"
    C.mobile = "+44 7123 456789"; assert crud.whatsapp_number(C) == "447123456789"
    C.mobile = "00447123456789"; assert crud.whatsapp_number(C) == "447123456789"


def test_deleting_an_order_removes_its_invoices_credit_notes_and_extras(db):
    order, _ = _order_with_extra(db)
    inv = crud.create_invoice_for_order(db, order, "Office")
    crud.mark_invoice_sent(db, inv, "email")
    crud.revise_invoice(db, inv, "Office")      # credit note + new draft
    db.commit()
    assert len(order.invoices) >= 2
    oid = order.order_id
    crud.delete_order(db, oid)
    db.commit()
    assert db.get(models.Order, oid) is None
    assert db.query(models.Invoice).filter_by(order_id=oid).count() == 0
