"""Driver reports a different delivered quantity: order, totals, Xero invoice and office alert."""
from decimal import Decimal

import pytest

from app import crud, xero_client


def _setup(db, qty=7, status="Confirmed", invoice=False):
    cust = crud.save_customer(db, {"customer_type": "Commercial", "display_name": "Test Trade Ltd"}, sync_xero=False)
    mat = crud.save_material(db, {"code": "M1", "name": "Cement", "unit": "kg", "on_hand": 50000,
        "reorder_level": 1, "reorder_quantity": 1, "unit_cost": 0.1, "supplier": "x"})
    prod = crud.save_product(db, {"code": "C32", "name": "C32/40", "description": "", "sell_unit": "m³",
        "default_unit_price": 100}, [{"material_id": mat.material_id, "quantity_per_unit": 300, "waste_percent": 0}])
    order = crud.save_order(db, {"customer_id": cust.customer_id, "project": "Slab", "site_address": "1 Rd",
        "requested_date": "2026-11-28", "status": status, "tax_rate": 20},
        [{"product_id": prod.product_id, "description": "C32/40", "quantity": qty, "unit": "m³", "unit_price": 100}], "admin")
    if invoice:
        order.xero_invoice_id = "INV-1"
    delivery = crud.create_delivery(db, order.order_id, driver_name="Sam")
    db.commit()
    return order, delivery


def test_driver_update_changes_order_totals_and_records_adjustment(db):
    order, delivery = _setup(db)
    item = order.items[0]
    adjs = crud.adjust_delivered_quantities(db, delivery, {item.order_item_id: "9"}, "ground took more", "Sam")
    assert len(adjs) == 1
    assert order.items[0].quantity == Decimal("9")
    assert order.subtotal == Decimal("900.00") and order.total == Decimal("1080.00")
    assert crud.adjustment_difference(adjs[0]) == Decimal("240.00")  # 2 m³ x £100 + VAT
    assert adjs[0].invoice_status == "none"
    assert len(crud.open_adjustments(db)) == 1
    # stock reservation follows the new quantity (9 x 300kg)
    assert sum(r.quantity for r in order.reservations) == Decimal("2700")


def test_unchanged_quantity_does_nothing(db):
    order, delivery = _setup(db)
    assert crud.adjust_delivered_quantities(db, delivery, {order.items[0].order_item_id: "7"}, "", "Sam") == []
    assert crud.open_adjustments(db) == []


def test_second_edit_merges_and_reverting_removes_alert(db):
    order, delivery = _setup(db)
    iid = order.items[0].order_item_id
    crud.adjust_delivered_quantities(db, delivery, {iid: "9"}, "", "Sam")
    crud.adjust_delivered_quantities(db, delivery, {iid: "8"}, "", "Sam")
    rows = crud.open_adjustments(db)
    assert len(rows) == 1 and rows[0].old_quantity == Decimal("7") and rows[0].new_quantity == Decimal("8")
    assert crud.adjustment_difference(rows[0]) == Decimal("120.00")
    crud.adjust_delivered_quantities(db, delivery, {iid: "7"}, "", "Sam")
    assert crud.open_adjustments(db) == []


def test_rejects_bad_values_and_signed_off_deliveries(db):
    order, delivery = _setup(db)
    iid = order.items[0].order_item_id
    for bad in ("0", "-2", "abc", "9999"):
        with pytest.raises(ValueError):
            crud.adjust_delivered_quantities(db, delivery, {iid: bad}, "", "Sam")
    with pytest.raises(ValueError):
        crud.adjust_delivered_quantities(db, delivery, {99999: "5"}, "", "Sam")
    delivery.status = "Delivered"
    with pytest.raises(ValueError):
        crud.adjust_delivered_quantities(db, delivery, {iid: "9"}, "", "Sam")


def test_existing_xero_invoice_is_amended(db, monkeypatch):
    order, delivery = _setup(db, status="Completed", invoice=True)
    calls = []
    monkeypatch.setattr(crud, "ensure_valid_xero_token", lambda *a: type("C", (), {"access_token": "t", "tenant_id": "x"})())
    monkeypatch.setattr(xero_client, "update_invoice_lines", lambda tok, ten, inv, o: calls.append((inv, [float(i.quantity) for i in o.items])))
    adjs = crud.adjust_delivered_quantities(db, delivery, {order.items[0].order_item_id: "9"}, "", "Sam")
    assert calls == [("INV-1", [9.0])]
    assert adjs[0].invoice_status == "updated"


def test_failed_xero_amend_is_flagged_not_raised(db, monkeypatch):
    order, delivery = _setup(db, status="Completed", invoice=True)
    monkeypatch.setattr(crud, "ensure_valid_xero_token", lambda *a: type("C", (), {"access_token": "t", "tenant_id": "x"})())
    def boom(*a):
        raise xero_client.XeroError("paid")
    monkeypatch.setattr(xero_client, "update_invoice_lines", boom)
    adjs = crud.adjust_delivered_quantities(db, delivery, {order.items[0].order_item_id: "9"}, "", "Sam")
    assert adjs[0].invoice_status == "failed"
    assert order.total == Decimal("1080.00")  # the order itself still updated


def test_acknowledge_clears_alert(db):
    order, delivery = _setup(db)
    adjs = crud.adjust_delivered_quantities(db, delivery, {order.items[0].order_item_id: "9"}, "", "Sam")
    crud.acknowledge_adjustment(db, adjs[0].adjustment_id, "Office")
    assert crud.open_adjustments(db) == [] and len(crud.recent_acknowledged_adjustments(db)) == 1
