"""Tiger One (web) — SQLAlchemy data model.

This is a direct port of the schema from the original Tiger One desktop
app's database.py. Table names, columns and constraints are kept the same
on purpose so the business logic (recipes, reservations, quote/order
status rules) carries over unchanged. The only real differences are:
  - runs on Postgres in production (SQLite still works for local dev/tests)
  - password hashing uses bcrypt instead of raw SHA-256
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    CheckConstraint, Column, Date, DateTime, ForeignKey, Integer, Numeric,
    String, UniqueConstraint, Boolean, func,
)
from sqlalchemy.orm import DeclarativeBase, backref, relationship


class Base(DeclarativeBase):
    pass


class AppUser(Base):
    __tablename__ = "app_users"

    user_id = Column(Integer, primary_key=True)
    username = Column(String, nullable=False, unique=True)
    password_hash = Column(String, nullable=False)
    full_name = Column(String, nullable=False)
    role = Column(String, nullable=False, default="Sales")
    active = Column(Boolean, nullable=False, default=True)
    # Drivers are tracked by their tablet (Traccar Client app), not by the truck:
    # the identifier typed into Traccar Client on this driver's tablet, and the
    # latest position the Traccar sync pulled for it.
    traccar_device_id = Column(String, nullable=True)
    phone_number = Column(String, nullable=True)   # the driver's tablet SIM (4G), for calling/texting from the office
    last_latitude = Column(Numeric(9, 6), nullable=True)
    last_longitude = Column(Numeric(9, 6), nullable=True)
    last_position_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

class PaymentTermsOption(Base):
    """Admin-managed list of choices for Customer.payment_terms — starts
    seeded with Pro Forma / End Of Month / 30 Days / 60 Days / Cash but can
    be added to or retired from the Admin settings screen."""
    __tablename__ = "payment_terms_options"

    option_id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False, unique=True)
    active = Column(Boolean, nullable=False, default=True)
    sort_order = Column(Integer, nullable=False, default=0)


class CustomerGroupOption(Base):
    """Admin-managed list of choices for Customer.customer_group — e.g.
    discounted rate, late payers, cash payers — so reports can segment the
    customer base. Managed from the Admin settings screen."""
    __tablename__ = "customer_group_options"

    option_id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False, unique=True)
    active = Column(Boolean, nullable=False, default=True)
    sort_order = Column(Integer, nullable=False, default=0)


class SupplierGroupOption(Base):
    """Admin-managed list of choices for Supplier.group — e.g. Raw
    Materials, Vehicle Parts & Servicing — so the supplier list can be
    filtered/segmented by what a supplier is for."""
    __tablename__ = "supplier_group_options"

    option_id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False, unique=True)
    active = Column(Boolean, nullable=False, default=True)
    sort_order = Column(Integer, nullable=False, default=0)


class Supplier(Base):
    """A standalone supplier directory — separate from the free-text
    Material.supplier field, so both raw-material suppliers and, say,
    vehicle-parts/servicing suppliers can be tracked with contact details
    and grouped for easy filtering."""
    __tablename__ = "suppliers"

    supplier_id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    group = Column(String, nullable=False, default="")  # picked from SupplierGroupOption
    contact_name = Column(String, nullable=False, default="")
    telephone = Column(String, nullable=False, default="")
    email = Column(String, nullable=False, default="")
    address = Column(String, nullable=False, default="")
    notes = Column(String, nullable=False, default="")
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class Customer(Base):
    __tablename__ = "customers"

    customer_id = Column(Integer, primary_key=True)
    customer_type = Column(String, nullable=False)
    display_name = Column(String, nullable=False)
    contact_name = Column(String, nullable=False, default="")
    telephone = Column(String, nullable=False, default="")
    mobile = Column(String, nullable=False, default="")
    email = Column(String, nullable=False, default="")
    address_1 = Column(String, nullable=False, default="")
    address_2 = Column(String, nullable=False, default="")
    town = Column(String, nullable=False, default="")
    postcode = Column(String, nullable=False, default="")
    payment_terms = Column(String, nullable=False, default="")
    # Free-text label picked from an admin-managed list (see CustomerGroupOption)
    # so reports can segment the customer base — e.g. discounted-rate, late
    # payers, cash-payers. Kept as plain text (not a foreign key) so removing
    # an option later never breaks an existing customer's record.
    customer_group = Column(String, nullable=False, default="")
    notes = Column(String, nullable=False, default="")
    active = Column(Boolean, nullable=False, default=True)
    xero_contact_id = Column(String, nullable=True)  # set once pushed to / matched in Xero
    xero_synced_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("customer_type IN ('Commercial','Private')", name="ck_customer_type"),
    )


class Material(Base):
    __tablename__ = "materials"

    material_id = Column(Integer, primary_key=True)
    code = Column(String, nullable=False, unique=True)
    name = Column(String, nullable=False)
    unit = Column(String, nullable=False)
    on_hand = Column(Numeric(14, 3), nullable=False, default=0)
    reorder_level = Column(Numeric(14, 3), nullable=False, default=0)
    reorder_quantity = Column(Numeric(14, 3), nullable=False, default=0)
    unit_cost = Column(Numeric(14, 4), nullable=False, default=0)
    supplier = Column(String, nullable=False, default="")
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class Product(Base):
    __tablename__ = "products"

    product_id = Column(Integer, primary_key=True)
    code = Column(String, nullable=False, unique=True)
    name = Column(String, nullable=False)
    description = Column(String, nullable=False, default="")
    sell_unit = Column(String, nullable=False, default="m³")
    default_unit_price = Column(Numeric(14, 4), nullable=False, default=0)
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    recipes = relationship("Recipe", cascade="all, delete-orphan", backref="product")


class Recipe(Base):
    __tablename__ = "recipes"

    recipe_id = Column(Integer, primary_key=True)
    product_id = Column(Integer, ForeignKey("products.product_id", ondelete="CASCADE"), nullable=False)
    material_id = Column(Integer, ForeignKey("materials.material_id"), nullable=False)
    quantity_per_unit = Column(Numeric(14, 4), nullable=False)
    waste_percent = Column(Numeric(6, 2), nullable=False, default=0)

    material = relationship("Material")

    __table_args__ = (
        UniqueConstraint("product_id", "material_id", name="uq_recipe_product_material"),
        CheckConstraint("quantity_per_unit >= 0", name="ck_recipe_qty"),
        CheckConstraint("waste_percent >= 0", name="ck_recipe_waste"),
    )


class Quote(Base):
    __tablename__ = "quotes"

    quote_id = Column(Integer, primary_key=True)
    quote_number = Column(String, nullable=False, unique=True)
    revision = Column(String, nullable=False, default="A")
    customer_id = Column(Integer, ForeignKey("customers.customer_id"), nullable=False)
    project = Column(String, nullable=False, default="")
    site_address = Column(String, nullable=False, default="")
    requested_date = Column(String, nullable=False, default="")
    status = Column(String, nullable=False, default="Draft")
    validity_days = Column(Integer, nullable=False, default=14)
    commercial_notes = Column(String, nullable=False, default="")
    subtotal = Column(Numeric(14, 2), nullable=False, default=0)
    tax_rate = Column(Numeric(6, 2), nullable=False, default=20)
    tax_total = Column(Numeric(14, 2), nullable=False, default=0)
    total = Column(Numeric(14, 2), nullable=False, default=0)
    # Manual failsafe: an Accepted quote only reserves stock if this is True.
    # Lets the office leave stock free for jobs happening in the next day or
    # two even once a further-out quote has been accepted.
    allocate_stock = Column(Boolean, nullable=False, default=True)
    created_by = Column(String, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    customer = relationship("Customer")
    items = relationship("QuoteItem", cascade="all, delete-orphan", backref="quote")
    reservations = relationship("MaterialReservation", cascade="all, delete-orphan", backref="quote")
    converted_orders = relationship("Order", back_populates="source_quote")

    __table_args__ = (
        CheckConstraint(
            "status IN ('Draft','Issued','Accepted','Lost','Cancelled')", name="ck_quote_status"
        ),
    )


class QuoteItem(Base):
    __tablename__ = "quote_items"

    quote_item_id = Column(Integer, primary_key=True)
    quote_id = Column(Integer, ForeignKey("quotes.quote_id", ondelete="CASCADE"), nullable=False)
    line_number = Column(Integer, nullable=False)
    product_id = Column(Integer, ForeignKey("products.product_id"))
    description = Column(String, nullable=False)
    quantity = Column(Numeric(14, 3), nullable=False)
    unit = Column(String, nullable=False, default="m³")
    unit_price = Column(Numeric(14, 2), nullable=False, default=0)
    line_total = Column(Numeric(14, 2), nullable=False, default=0)

    product = relationship("Product")

    __table_args__ = (CheckConstraint("quantity >= 0", name="ck_quote_item_qty"),)


class MaterialReservation(Base):
    __tablename__ = "material_reservations"

    reservation_id = Column(Integer, primary_key=True)
    quote_id = Column(Integer, ForeignKey("quotes.quote_id", ondelete="CASCADE"), nullable=False)
    material_id = Column(Integer, ForeignKey("materials.material_id"), nullable=False)
    quantity = Column(Numeric(14, 3), nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("quote_id", "material_id", name="uq_reservation_quote_material"),
        CheckConstraint("quantity >= 0", name="ck_reservation_qty"),
    )


class Order(Base):
    __tablename__ = "orders"

    order_id = Column(Integer, primary_key=True)
    order_number = Column(String, nullable=False, unique=True)
    customer_id = Column(Integer, ForeignKey("customers.customer_id"), nullable=False)
    project = Column(String, nullable=False, default="")
    site_address = Column(String, nullable=False, default="")
    # Cached geocode of site_address — resolved once via Nominatim
    # (OpenStreetMap's geocoder) then reused, rather than re-geocoding the
    # same address on every ETA calculation.
    site_latitude = Column(Numeric(9, 6), nullable=True)
    site_longitude = Column(Numeric(9, 6), nullable=True)
    requested_date = Column(String, nullable=False, default="")
    status = Column(String, nullable=False, default="Draft")
    commercial_notes = Column(String, nullable=False, default="")
    subtotal = Column(Numeric(14, 2), nullable=False, default=0)
    tax_rate = Column(Numeric(6, 2), nullable=False, default=20)
    tax_total = Column(Numeric(14, 2), nullable=False, default=0)
    total = Column(Numeric(14, 2), nullable=False, default=0)
    # Same failsafe as Quote.allocate_stock — a Confirmed order only reserves
    # stock if this is True.
    allocate_stock = Column(Boolean, nullable=False, default=True)
    # Set automatically when this order was created by accepting a quote —
    # keeps the paper trail from quotation through to live job.
    source_quote_id = Column(Integer, ForeignKey("quotes.quote_id"), nullable=True)
    # Set once this order has been pushed to Xero as an invoice (happens
    # automatically when status becomes Completed) — also doubles as the
    # idempotency check so it's never pushed twice.
    xero_invoice_id = Column(String, nullable=True)
    xero_invoice_number = Column(String, nullable=True)
    xero_synced_at = Column(DateTime, nullable=True)
    created_by = Column(String, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    customer = relationship("Customer")
    source_quote = relationship("Quote", back_populates="converted_orders")
    items = relationship("OrderItem", cascade="all, delete-orphan", backref="order")
    reservations = relationship("OrderMaterialReservation", cascade="all, delete-orphan", backref="order")
    deliveries = relationship("Delivery", back_populates="order", cascade="all, delete-orphan")

    __table_args__ = (
        CheckConstraint("status IN ('Draft','Confirmed','Completed','Cancelled')", name="ck_order_status"),
    )


class OrderItem(Base):
    __tablename__ = "order_items"

    order_item_id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.order_id", ondelete="CASCADE"), nullable=False)
    line_number = Column(Integer, nullable=False)
    product_id = Column(Integer, ForeignKey("products.product_id"))
    description = Column(String, nullable=False)
    quantity = Column(Numeric(14, 3), nullable=False)
    unit = Column(String, nullable=False, default="m³")
    unit_price = Column(Numeric(14, 2), nullable=False, default=0)
    line_total = Column(Numeric(14, 2), nullable=False, default=0)

    product = relationship("Product")

    __table_args__ = (CheckConstraint("quantity >= 0", name="ck_order_item_qty"),)


class OrderMaterialReservation(Base):
    __tablename__ = "order_material_reservations"

    reservation_id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.order_id", ondelete="CASCADE"), nullable=False)
    material_id = Column(Integer, ForeignKey("materials.material_id"), nullable=False)
    quantity = Column(Numeric(14, 3), nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("order_id", "material_id", name="uq_order_reservation_material"),
        CheckConstraint("quantity >= 0", name="ck_order_reservation_qty"),
    )


class Invoice(Base):
    """A customer invoice (or credit note) raised in Tiger One. Xero is still keyed by hand
    for now, so each invoice tracks whether it has been entered there (in_xero / xero_ref)."""
    __tablename__ = "invoices"

    invoice_id = Column(Integer, primary_key=True)
    invoice_number = Column(String, nullable=False, unique=True)
    kind = Column(String, nullable=False, default="Invoice")          # Invoice | Credit note
    order_id = Column(Integer, ForeignKey("orders.order_id", ondelete="CASCADE"), nullable=False)
    customer_id = Column(Integer, ForeignKey("customers.customer_id"), nullable=False)
    status = Column(String, nullable=False, default="Draft")          # Draft | Sent | Paid | Credited
    issue_date = Column(Date, nullable=False)
    due_date = Column(Date, nullable=False)
    subtotal = Column(Numeric(14, 2), nullable=False, default=0)
    tax_rate = Column(Numeric(6, 2), nullable=False, default=20)
    tax_total = Column(Numeric(14, 2), nullable=False, default=0)
    total = Column(Numeric(14, 2), nullable=False, default=0)
    notes = Column(String, nullable=False, default="")
    public_token = Column(String, nullable=False, unique=True)
    credits_invoice_id = Column(Integer, ForeignKey("invoices.invoice_id"), nullable=True)   # credit note -> the invoice it cancels
    revises_invoice_id = Column(Integer, nullable=True)                                    # new draft -> the invoice it replaces
    in_xero = Column(Boolean, nullable=False, default=False)
    xero_ref = Column(String, nullable=False, default="")
    sent_at = Column(DateTime, nullable=True)
    sent_via = Column(String, nullable=False, default="")
    paid_at = Column(DateTime, nullable=True)
    created_by = Column(String, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    order = relationship("Order", backref=backref("invoices", cascade="all, delete-orphan"))
    customer = relationship("Customer")
    lines = relationship("InvoiceLine", cascade="all, delete-orphan", backref="invoice", order_by="InvoiceLine.line_id")


class InvoiceLine(Base):
    __tablename__ = "invoice_lines"

    line_id = Column(Integer, primary_key=True)
    invoice_id = Column(Integer, ForeignKey("invoices.invoice_id", ondelete="CASCADE"), nullable=False)
    description = Column(String, nullable=False)
    quantity = Column(Numeric(14, 3), nullable=False, default=1)
    unit = Column(String, nullable=False, default="")
    unit_price = Column(Numeric(14, 2), nullable=False, default=0)
    line_total = Column(Numeric(14, 2), nullable=False, default=0)
    extra_id = Column(Integer, nullable=True)   # set when the line bills a customer-accepted extra


class Setting(Base):
    __tablename__ = "settings"

    key = Column(String, primary_key=True)
    value = Column(String, nullable=False, default="")


# --- New for the web/field build -------------------------------------------------

class Delivery(Base):
    """One truck run against a confirmed order — the anchor for POD + tracking."""
    __tablename__ = "deliveries"

    delivery_id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.order_id"), nullable=False)
    driver_user_id = Column(Integer, ForeignKey("app_users.user_id"), nullable=True)
    driver_name = Column(String, nullable=False, default="")
    vehicle_id = Column(Integer, ForeignKey("vehicles.vehicle_id"), nullable=True)
    vehicle = Column(String, nullable=False, default="")  # kept as a display fallback for legacy free-text entries
    scheduled_date = Column(Date, nullable=True)
    # Order within a driver's day — set when scheduled, changed by
    # dragging cards up/down within a column on the kanban board. Lets a
    # driver's own job list follow the office's priority order, not just
    # whatever order jobs happened to be created in.
    sequence = Column(Integer, nullable=False, default=0)
    # Timetable slot on the day: minutes after midnight the job starts
    # (e.g. 540 = 09:00; NULL = assigned/scheduled but not given a time
    # yet) and how long it's booked for, in 15-minute blocks.
    start_minutes = Column(Integer, nullable=True)
    duration_minutes = Column(Integer, nullable=False, default=120)
    status = Column(String, nullable=False, default="Scheduled")
    # Cached ETA, refreshed on the same 30s cycle as the Traccar position
    # sync — computed there, not on every dashboard page load, to avoid
    # hammering the free routing/geocoding services on every refresh.
    eta_minutes = Column(Integer, nullable=True)
    eta_updated_at = Column(DateTime, nullable=True)
    access_token = Column(String, nullable=False, unique=True)  # driver's link, no login needed
    pod_signed_by = Column(String, nullable=False, default="")
    pod_signature_path = Column(String, nullable=False, default="")
    pod_photo_path = Column(String, nullable=False, default="")
    pod_signed_at = Column(DateTime, nullable=True)
    pod_latitude = Column(Numeric(9, 6), nullable=True)
    pod_longitude = Column(Numeric(9, 6), nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    order = relationship("Order", back_populates="deliveries")
    driver_user = relationship("AppUser")
    vehicle_ref = relationship("Vehicle")
    pings = relationship("LocationPing", cascade="all, delete-orphan", backref="delivery")
    extras = relationship("ExtraWork", cascade="all, delete-orphan", back_populates="delivery", order_by="ExtraWork.extra_id")

    __table_args__ = (
        CheckConstraint(
            "status IN ('Scheduled','En Route','Delivered','Cancelled')", name="ck_delivery_status"
        ),
    )


class ExtraWork(Base):
    """Work/materials not on the order and not agreed in advance. The driver
    records it on site; the customer must tick to accept it (with the terms,
    incl. immediate payment) before they can sign off the delivery. The terms
    wording shown at acceptance is stored with the row as the paper trail."""
    __tablename__ = "extra_work"

    extra_id = Column(Integer, primary_key=True)
    delivery_id = Column(Integer, ForeignKey("deliveries.delivery_id", ondelete="CASCADE"), nullable=False)
    order_id = Column(Integer, ForeignKey("orders.order_id", ondelete="CASCADE"), nullable=False)
    description = Column(String, nullable=False)
    quantity = Column(Numeric(14, 3), nullable=True)
    unit = Column(String, nullable=False, default="")
    product_id = Column(Integer, ForeignKey("products.product_id", ondelete="SET NULL"), nullable=True)
    amount = Column(Numeric(14, 2), nullable=True)   # ex VAT, from the office price list (qty x price); NULL = office to price. Never shown to drivers.
    added_by = Column(String, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    accepted_at = Column(DateTime, nullable=True)
    accepted_by = Column(String, nullable=False, default="")
    terms_text = Column(String, nullable=False, default="")
    acknowledged_at = Column(DateTime, nullable=True)   # office has dealt with it (taken payment / invoiced)
    acknowledged_by = Column(String, nullable=False, default="")

    invoice_id = Column(Integer, nullable=True)   # the invoice this extra was billed on
    delivery = relationship("Delivery", back_populates="extras")
    order = relationship("Order")


class OrderAdjustment(Base):
    """A driver changed the quantity actually dropped (e.g. ordered 7 m³,
    delivered 9 m³). The order line, totals and — if one already exists —
    the Xero invoice are updated automatically; this row is the paper trail
    and the office to-do ("take payment for the extra / send the updated
    invoice") until someone acknowledges it."""
    __tablename__ = "order_adjustments"

    adjustment_id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("orders.order_id", ondelete="CASCADE"), nullable=False)
    delivery_id = Column(Integer, ForeignKey("deliveries.delivery_id", ondelete="SET NULL"), nullable=True)
    order_item_id = Column(Integer, nullable=True)  # the line that changed (no FK: lines are rebuilt on office edits)
    description = Column(String, nullable=False, default="")
    unit = Column(String, nullable=False, default="m³")
    old_quantity = Column(Numeric(14, 3), nullable=False)
    new_quantity = Column(Numeric(14, 3), nullable=False)
    unit_price = Column(Numeric(14, 2), nullable=False, default=0)
    old_order_total = Column(Numeric(14, 2), nullable=False, default=0)   # inc VAT, before the driver's change
    new_order_total = Column(Numeric(14, 2), nullable=False, default=0)   # inc VAT, after
    reason = Column(String, nullable=False, default="")
    adjusted_by = Column(String, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    # 'none'    = no Xero invoice yet — it will be raised at the new quantity when the order is completed
    # 'updated' = existing Xero invoice amended automatically
    # 'failed'  = invoice exists but couldn't be amended (paid, Xero down...) — office must fix by hand
    invoice_status = Column(String, nullable=False, default="none")
    acknowledged_at = Column(DateTime, nullable=True)
    acknowledged_by = Column(String, nullable=False, default="")
    # the customer's own acceptance of extra concrete delivered, ticked at sign-off
    customer_accepted_at = Column(DateTime, nullable=True)
    customer_accepted_by = Column(String, nullable=False, default="")

    order = relationship("Order")


class Message(Base):
    """Office <-> driver chat. One conversation per driver (driver_user_id is
    the thread owner); from_office says which side wrote it. read_at is set
    when the OTHER side has seen it — that drives the unread badges."""
    __tablename__ = "messages"

    message_id = Column(Integer, primary_key=True)
    driver_user_id = Column(Integer, ForeignKey("app_users.user_id", ondelete="CASCADE"), nullable=False, index=True)
    sender_name = Column(String, nullable=False, default="")
    from_office = Column(Boolean, nullable=False, default=False)
    body = Column(String, nullable=False)
    is_broadcast = Column(Boolean, nullable=False, default=False)  # sent to every driver (one copy per driver thread)
    order_id = Column(Integer, ForeignKey("orders.order_id", ondelete="SET NULL"), nullable=True)  # optional "re: job"
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    read_at = Column(DateTime, nullable=True)

    order = relationship("Order")
    reactions = relationship("MessageReaction", cascade="all, delete-orphan", backref="message")


class MessageReaction(Base):
    """A quick emoji reaction (thumbs up etc.) — one per person per message;
    tapping the same emoji again removes it, a different one replaces it."""
    __tablename__ = "message_reactions"

    reaction_id = Column(Integer, primary_key=True)
    message_id = Column(Integer, ForeignKey("messages.message_id", ondelete="CASCADE"), nullable=False, index=True)
    reactor_user_id = Column(Integer, ForeignKey("app_users.user_id", ondelete="CASCADE"), nullable=False)
    emoji = Column(String, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (UniqueConstraint("message_id", "reactor_user_id", name="uq_reaction_message_user"),)


class LocationPing(Base):
    """A single GPS ping from a driver's delivery page while a run is in progress."""
    __tablename__ = "location_pings"

    ping_id = Column(Integer, primary_key=True)
    delivery_id = Column(Integer, ForeignKey("deliveries.delivery_id", ondelete="CASCADE"), nullable=False)
    latitude = Column(Numeric(9, 6), nullable=False)
    longitude = Column(Numeric(9, 6), nullable=False)
    recorded_at = Column(DateTime, nullable=False, server_default=func.now())


class XeroConnection(Base):
    """One row — this is a single-tenant app (one Xero organisation connected
    at a time), so there's no need for a customer/user link on this table."""
    __tablename__ = "xero_connection"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(String, nullable=False)
    tenant_name = Column(String, nullable=False, default="")
    access_token = Column(String, nullable=False)
    refresh_token = Column(String, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    connected_by = Column(String, nullable=False, default="")
    connected_at = Column(DateTime, nullable=False, server_default=func.now())
    last_customer_sync_at = Column(DateTime, nullable=True)


class Vehicle(Base):
    """The yard's own fleet — picked from a dropdown when scheduling a
    delivery, instead of a driver typing a plate in by hand each time."""
    __tablename__ = "vehicles"

    vehicle_id = Column(Integer, primary_key=True)
    registration = Column(String, nullable=False, unique=True)  # number plate
    description = Column(String, nullable=False, default="")  # e.g. "8-wheel mixer"
    active = Column(Boolean, nullable=False, default=True)
    # LEGACY: vehicles used to be tracked directly. Tracking is now per driver
    # (AppUser.traccar_device_id); these columns are kept but no longer used.
    traccar_device_id = Column(String, nullable=True)
    last_latitude = Column(Numeric(9, 6), nullable=True)
    last_longitude = Column(Numeric(9, 6), nullable=True)
    last_position_at = Column(DateTime, nullable=True)
    # A QR code for inside the cab — scanning it clocks whoever scans it in
    # as "Driving" this vehicle, and automatically hands over from anyone
    # else who was previously driving it. Nullable so existing vehicles
    # (from before this feature) get backfilled with one on startup rather
    # than needing a migration to force a value.
    qr_token = Column(String, nullable=True, unique=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class GoogleConnection(Base):
    """An office user's link to their Google account (calendar, read-only)."""
    __tablename__ = "google_connections"

    user_id = Column(Integer, ForeignKey("app_users.user_id", ondelete="CASCADE"), primary_key=True)
    refresh_token = Column(String, nullable=False)
    email = Column(String, nullable=False, default="")
    connected_at = Column(DateTime, nullable=False, server_default=func.now())


class PushSubscription(Base):
    """A driver's browser push subscription — one row per device/browser
    they've tapped 'Enable job alerts' on (the same driver can have more
    than one, e.g. a tablet and their own phone). Lets the server push a
    real OS-level notification ('New job assigned') even when the driver
    app isn't open, via the Web Push standard."""
    __tablename__ = "push_subscriptions"

    subscription_id = Column(Integer, primary_key=True)
    driver_user_id = Column(Integer, ForeignKey("app_users.user_id", ondelete="CASCADE"), nullable=False)
    endpoint = Column(String, nullable=False, unique=True)
    p256dh = Column(String, nullable=False)
    auth = Column(String, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class ScheduleEntry(Base):
    """A non-delivery item in a driver's timetable day — yard work,
    maintenance, training, anything that takes their time when there's no
    job on. Occupies the same 15-minute slots as a delivery, so a driver
    can't be double-booked across the two."""
    __tablename__ = "schedule_entries"

    entry_id = Column(Integer, primary_key=True)
    driver_user_id = Column(Integer, ForeignKey("app_users.user_id", ondelete="CASCADE"), nullable=False)
    entry_date = Column(Date, nullable=False)
    start_minutes = Column(Integer, nullable=False)
    duration_minutes = Column(Integer, nullable=False, default=60)
    title = Column(String, nullable=False)
    category = Column(String, nullable=False, default="Other")
    notes = Column(String, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    driver_user = relationship("AppUser")


class VehicleCheck(Base):
    """A driver's daily walkaround check — modelled on the standard DVSA
    HGV walkaround checklist (the same structure apps like Predrive
    digitize). One per driver, per vehicle, per day."""
    __tablename__ = "vehicle_checks"

    check_id = Column(Integer, primary_key=True)
    driver_user_id = Column(Integer, ForeignKey("app_users.user_id"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.vehicle_id"), nullable=False)
    check_date = Column(Date, nullable=False)
    # {"item_key": "pass" | "defect", ...} — kept as JSON text rather than a
    # column per item so the checklist itself can grow without a migration.
    items_json = Column(String, nullable=False, default="{}")
    has_defects = Column(Boolean, nullable=False, default=False)
    defect_notes = Column(String, nullable=False, default="")
    signed_by = Column(String, nullable=False, default="")
    signature_path = Column(String, nullable=False, default="")
    submitted_at = Column(DateTime, nullable=False, server_default=func.now())

    driver = relationship("AppUser")
    vehicle = relationship("Vehicle")

    __table_args__ = (
        UniqueConstraint("driver_user_id", "vehicle_id", "check_date", name="uq_check_driver_vehicle_date"),
    )


class ClockPoint(Base):
    """A physical location with a QR code posted on the wall — e.g. the
    yard entrance. Scanning it takes a logged-in driver straight to the
    clock in/out screen for that location."""
    __tablename__ = "clock_points"

    clock_point_id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)  # e.g. "Yard Entrance"
    token = Column(String, nullable=False, unique=True)
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class TimeEntry(Base):
    """One block of a driver's day — driving, yard work, a break, or other
    duty. Foundations for two separate things: DVSA/tachograph-style
    driving-hours records (though the tachograph itself, not this, is the
    legal record if one's required) and Working Time Directive tracking
    (which covers ALL working time, including yard work — this app-based
    log is a legitimate way to capture that side).

    Starting a new entry automatically closes whatever was open before it
    — a driver is only ever doing one thing at a time."""
    __tablename__ = "time_entries"

    entry_id = Column(Integer, primary_key=True)
    driver_user_id = Column(Integer, ForeignKey("app_users.user_id"), nullable=False)
    activity_type = Column(String, nullable=False)  # Driving | Yard Work | Break | Other
    vehicle_id = Column(Integer, ForeignKey("vehicles.vehicle_id"), nullable=True)
    clock_point_id = Column(Integer, ForeignKey("clock_points.clock_point_id"), nullable=True)
    source = Column(String, nullable=False, default="qr_scan")  # qr_scan | manual_office
    added_by = Column(String, nullable=True)  # office user's name, only set for manual corrections
    started_at = Column(DateTime, nullable=False, server_default=func.now())
    ended_at = Column(DateTime, nullable=True)  # NULL while this entry is still active

    driver = relationship("AppUser")
    vehicle = relationship("Vehicle")
    clock_point = relationship("ClockPoint")

    __table_args__ = (
        CheckConstraint(
            "activity_type IN ('On Shift','Driving','Yard Work','Break','Other')", name="ck_time_entry_activity_type"
        ),
    )


class TachographRecord(Base):
    """The authoritative driving-hours figure for a driver on a given day
    — entered by office staff after reading the actual tachograph
    (chart or digital card), not self-reported live by the driver. This
    is what compliance reporting should be based on for the driving-hours
    side; TimeEntry's own 'Driving' activity is a live operational signal
    (who's out driving right now), not a substitute for this.

    This table is a searchable summary for reporting convenience — it
    does NOT replace the legal obligation to retain the actual tachograph
    records (charts/digital data) themselves."""
    __tablename__ = "tachograph_records"

    record_id = Column(Integer, primary_key=True)
    driver_user_id = Column(Integer, ForeignKey("app_users.user_id"), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("vehicles.vehicle_id"), nullable=True)
    record_date = Column(Date, nullable=False)
    driving_hours = Column(Numeric(5, 2), nullable=False)
    notes = Column(String, nullable=False, default="")
    source_reference = Column(String, nullable=False, default="")  # e.g. tacho card/chart number, for audit trail
    entered_by = Column(String, nullable=False, default="")
    entered_at = Column(DateTime, nullable=False, server_default=func.now())

    driver = relationship("AppUser")
    vehicle = relationship("Vehicle")

    __table_args__ = (
        UniqueConstraint("driver_user_id", "record_date", name="uq_tacho_driver_date"),
    )


class HolidayRecord(Base):
    """A day marked as holiday by the office for a driver — deliberately
    separate from a normal shift. Shows as HOLIDAY on the timesheet with
    zero hours logged, rather than the previous practice of faking an
    8-hour shift to process holiday pay, which quietly skewed Working
    Time Directive totals. The driver isn't expected to clock in on a
    day marked this way; the office adds it directly."""
    __tablename__ = "holiday_records"

    holiday_id = Column(Integer, primary_key=True)
    driver_user_id = Column(Integer, ForeignKey("app_users.user_id"), nullable=False)
    holiday_date = Column(Date, nullable=False)
    notes = Column(String, nullable=False, default="")
    added_by = Column(String, nullable=False, default="")
    added_at = Column(DateTime, nullable=False, server_default=func.now())

    driver = relationship("AppUser")

    __table_args__ = (
        UniqueConstraint("driver_user_id", "holiday_date", name="uq_holiday_driver_date"),
    )

