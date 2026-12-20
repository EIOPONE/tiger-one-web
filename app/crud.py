"""Business rules — recipes, allocation, quote/order lifecycle.

This mirrors the original Tiger One desktop database.py function-for-function
where possible, so the same behaviour (and the same self-tests, ported into
tests/test_business_rules.py) carry over unchanged.
"""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import models
from . import xero_client
from . import traccar_client
from . import routing_client
from . import push_client
from .security import hash_password, verify_password, new_access_token

XERO_CLIENT_ID = os.environ.get("XERO_CLIENT_ID", "")
XERO_CLIENT_SECRET = os.environ.get("XERO_CLIENT_SECRET", "")

TWOPLACES = Decimal("0.01")
QUOTE_STATUSES = ("Draft", "Issued", "Accepted", "Lost", "Cancelled")
ORDER_STATUSES = ("Draft", "Confirmed", "Completed", "Cancelled")


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)


# --- users -------------------------------------------------------------------

def ensure_admin_user(db: Session) -> None:
    existing = db.scalar(select(models.AppUser).where(models.AppUser.username == "admin"))
    if existing:
        if existing.role != "Admin":
            existing.role = "Admin"  # promotes the existing seeded account on upgrade, not just new installs
            db.flush()
        return
    db.add(models.AppUser(
        username="admin", password_hash=hash_password("tigerone"),
        full_name="Daniel Anderson", role="Admin",
    ))
    db.flush()


def create_office_user(db: Session, full_name: str, username: str, password: str, role: str) -> models.AppUser:
    user = models.AppUser(
        username=username.strip().lower(), password_hash=hash_password(password),
        full_name=full_name.strip(), role=role.strip() or "Office",
    )
    db.add(user)
    db.flush()
    return user


def list_office_users(db: Session) -> list[models.AppUser]:
    return list(db.scalars(
        select(models.AppUser)
        .where(models.AppUser.role != "Driver", models.AppUser.active.is_(True))
        .order_by(models.AppUser.full_name)
    ))


def update_office_user(db: Session, user_id: int, full_name: str, username: str, role: str,
                        password: str = "") -> models.AppUser:
    """Edits an office login in place. Password is only changed if a new
    one is actually typed — leaving it blank keeps the existing one."""
    user = db.get(models.AppUser, user_id)
    if not user:
        raise ValueError("Staff account not found")
    user.full_name = full_name.strip()
    user.username = username.strip().lower()
    user.role = role.strip() or user.role
    if password:
        user.password_hash = hash_password(password)
    db.flush()
    return user


def deactivate_office_user(db: Session, user_id: int) -> None:
    user = db.get(models.AppUser, user_id)
    if user:
        user.active = False
        db.flush()


def create_driver(db: Session, full_name: str, username: str, pin: str, traccar_device_id: str = "", phone_number: str = "") -> models.AppUser:
    """A driver account authenticates with a short PIN instead of a password —
    same hashing underneath (crud.authenticate doesn't care which it was)."""
    driver = models.AppUser(
        username=username.strip().lower(), password_hash=hash_password(pin),
        full_name=full_name.strip(), role="Driver", traccar_device_id=(traccar_device_id or "").strip() or None,
        phone_number=(phone_number or "").strip() or None,
    )
    db.add(driver)
    db.flush()
    return driver


def update_driver(db: Session, driver_user_id: int, full_name: str, username: str, pin: str = "",
                  traccar_device_id: str | None = None, phone_number: str | None = None) -> models.AppUser:
    """Edits a driver account in place. PIN is only changed if a new one is
    actually typed — leaving it blank keeps the existing PIN."""
    driver = db.get(models.AppUser, driver_user_id)
    if not driver:
        raise ValueError("Driver not found")
    driver.full_name = full_name.strip()
    driver.username = username.strip().lower()
    if pin:
        driver.password_hash = hash_password(pin)
    if traccar_device_id is not None:
        new_id = traccar_device_id.strip() or None
        if new_id != driver.traccar_device_id:
            driver.traccar_device_id = new_id
            driver.last_latitude = driver.last_longitude = driver.last_position_at = None  # old tablet's position no longer applies
    if phone_number is not None:
        driver.phone_number = phone_number.strip() or None
    db.flush()
    return driver


def list_drivers(db: Session) -> list[models.AppUser]:
    return list(db.scalars(
        select(models.AppUser)
        .where(models.AppUser.role == "Driver", models.AppUser.active.is_(True))
        .order_by(models.AppUser.full_name)
    ))


def deactivate_driver(db: Session, driver_user_id: int) -> None:
    """Soft-delete — keeps the account (and its history of deliveries/checks
    intact) but takes it off the active driver list and blocks login."""
    driver = db.get(models.AppUser, driver_user_id)
    if driver:
        driver.active = False
        db.flush()


def authenticate(db: Session, username: str, password: str) -> models.AppUser | None:
    user = db.scalar(
        select(models.AppUser).where(
            func.lower(models.AppUser.username) == username.strip().lower(),
            models.AppUser.active.is_(True),
        )
    )
    if user and verify_password(password, user.password_hash):
        return user
    return None


# --- numbering -----------------------------------------------------------------

def _next_number(db: Session, column, prefix: str) -> str:
    """Next document number: one more than the highest one in use — NOT
    'how many documents exist + 1', which collides with an existing number
    as soon as any document has been deleted (e.g. clearing out test data)
    and made every new order/quote fail on the unique constraint."""
    highest = 0
    for number in db.scalars(select(column).where(column.like(f"{prefix} %"))):
        try:
            highest = max(highest, int(number.split(" ", 1)[1]))
        except (IndexError, ValueError):
            continue
    return f"{prefix} {highest + 1:05d}"


def next_quote_number(db: Session) -> str:
    return _next_number(db, models.Quote.quote_number, "TCQ")


def next_order_number(db: Session) -> str:
    return _next_number(db, models.Order.order_number, "TCO")


# --- customers / materials / products -------------------------------------------

def payment_terms_options(db: Session, active_only: bool = True) -> list[models.PaymentTermsOption]:
    q = select(models.PaymentTermsOption).order_by(models.PaymentTermsOption.sort_order, models.PaymentTermsOption.name)
    if active_only:
        q = q.where(models.PaymentTermsOption.active.is_(True))
    return list(db.scalars(q))


def customer_group_options(db: Session, active_only: bool = True) -> list[models.CustomerGroupOption]:
    q = select(models.CustomerGroupOption).order_by(models.CustomerGroupOption.sort_order, models.CustomerGroupOption.name)
    if active_only:
        q = q.where(models.CustomerGroupOption.active.is_(True))
    return list(db.scalars(q))


def add_payment_terms_option(db: Session, name: str) -> models.PaymentTermsOption:
    name = name.strip()
    existing = db.scalar(select(models.PaymentTermsOption).where(models.PaymentTermsOption.name == name))
    if existing:
        existing.active = True
        db.flush()
        return existing
    max_order = db.scalar(select(func.max(models.PaymentTermsOption.sort_order))) or 0
    option = models.PaymentTermsOption(name=name, sort_order=max_order + 1)
    db.add(option)
    db.flush()
    return option


def remove_payment_terms_option(db: Session, option_id: int) -> None:
    option = db.get(models.PaymentTermsOption, option_id)
    if option:
        option.active = False
        db.flush()


def add_customer_group_option(db: Session, name: str) -> models.CustomerGroupOption:
    name = name.strip()
    existing = db.scalar(select(models.CustomerGroupOption).where(models.CustomerGroupOption.name == name))
    if existing:
        existing.active = True
        db.flush()
        return existing
    max_order = db.scalar(select(func.max(models.CustomerGroupOption.sort_order))) or 0
    option = models.CustomerGroupOption(name=name, sort_order=max_order + 1)
    db.add(option)
    db.flush()
    return option


def remove_customer_group_option(db: Session, option_id: int) -> None:
    option = db.get(models.CustomerGroupOption, option_id)
    if option:
        option.active = False
        db.flush()


def supplier_group_options(db: Session, active_only: bool = True) -> list[models.SupplierGroupOption]:
    q = select(models.SupplierGroupOption).order_by(models.SupplierGroupOption.sort_order, models.SupplierGroupOption.name)
    if active_only:
        q = q.where(models.SupplierGroupOption.active.is_(True))
    return list(db.scalars(q))


def add_supplier_group_option(db: Session, name: str) -> models.SupplierGroupOption:
    name = name.strip()
    existing = db.scalar(select(models.SupplierGroupOption).where(models.SupplierGroupOption.name == name))
    if existing:
        existing.active = True
        db.flush()
        return existing
    max_order = db.scalar(select(func.max(models.SupplierGroupOption.sort_order))) or 0
    option = models.SupplierGroupOption(name=name, sort_order=max_order + 1)
    db.add(option)
    db.flush()
    return option


def remove_supplier_group_option(db: Session, option_id: int) -> None:
    option = db.get(models.SupplierGroupOption, option_id)
    if option:
        option.active = False
        db.flush()


def save_supplier(db: Session, values: dict, supplier_id: int | None = None) -> models.Supplier:
    if supplier_id:
        supplier = db.get(models.Supplier, supplier_id)
        for key, value in values.items():
            setattr(supplier, key, value)
    else:
        supplier = models.Supplier(**values)
        db.add(supplier)
    db.flush()
    return supplier


def list_suppliers(db: Session) -> list[models.Supplier]:
    return list(db.scalars(
        select(models.Supplier).where(models.Supplier.active.is_(True))
        .order_by(models.Supplier.group, models.Supplier.name)
    ))


def deactivate_supplier(db: Session, supplier_id: int) -> None:
    supplier = db.get(models.Supplier, supplier_id)
    if supplier:
        supplier.active = False
        db.flush()


def xlsx_to_csv_text(raw: bytes) -> str:
    """Flattens the first sheet of an .xlsx workbook (e.g. a Xero contacts
    export) into CSV text so it can go through the same importer. Whole
    numbers stored as numeric cells come through without a trailing .0
    (the importer restores a dropped leading 0 on phone numbers)."""
    import csv
    import io as _io
    from openpyxl import load_workbook

    wb = load_workbook(_io.BytesIO(raw), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    out = _io.StringIO()
    writer = csv.writer(out)
    for row in ws.iter_rows(values_only=True):
        cells = []
        for v in row:
            if v is None:
                cells.append("")
            elif isinstance(v, float) and v.is_integer():
                cells.append(str(int(v)))
            else:
                cells.append(str(v))
        writer.writerow(cells)
    wb.close()
    return out.getvalue()


def import_customers_csv(db: Session, csv_text: str) -> dict:
    """Bulk-loads customers from a CSV export (e.g. from the old system or
    Xero). Recognises common header spellings case-insensitively; any column
    it doesn't recognise is ignored, and a row missing a name is skipped
    rather than failing the whole import. Best-effort by design — a big,
    messy real-world customer list is exactly what this needs to survive."""
    import csv
    import io as _io

    _COLUMN_ALIASES = {
        "display_name": {"display_name", "name", "customer", "customer name", "company", "company name"},
        "customer_type": {"customer_type", "type"},
        "contact_name": {"contact_name", "contact", "contact person", "contact name"},
        "telephone": {"telephone", "phone", "tel", "landline", "phone number"},
        "mobile": {"mobile", "cell", "mobile number", "sms phone number", "sms phone"},
        "first_name": {"first name", "firstname", "first_name"},
        "last_name": {"last name", "lastname", "last_name", "surname"},
        "secondary_email": {"secondary email", "secondary_email", "email 2", "second email"},
        "email": {"email", "email address"},
        "address_1": {"address_1", "address1", "address", "address line 1"},
        "address_2": {"address_2", "address2", "address line 2"},
        "town": {"town", "city"},
        "postcode": {"postcode", "post code", "zip"},
        "payment_terms": {"payment_terms", "payment terms", "terms"},
        "customer_group": {"customer_group", "customer group", "group"},
        "notes": {"notes", "note", "comments"},
    }

    reader = csv.DictReader(_io.StringIO(csv_text))
    field_map: dict[str, str] = {}
    for header in reader.fieldnames or []:
        key = (header or "").strip().lower()
        for target, aliases in _COLUMN_ALIASES.items():
            if key in aliases:
                field_map[header] = target
                break

    existing_names = {
        (n or "").strip().lower()
        for n in db.scalars(select(models.Customer.display_name))
    }
    created, skipped, duplicates, errors = 0, 0, 0, []
    for i, row in enumerate(reader, start=2):  # row 1 is the header
        values = {}
        for header, raw in row.items():
            target = field_map.get(header)
            if target:
                values[target] = (raw or "").strip()
        for phone_key in ("telephone", "mobile"):
            digits = values.get(phone_key, "")
            if digits.isdigit() and len(digits) == 10:  # Excel dropped a UK leading 0
                values[phone_key] = "0" + digits
        person_name = " ".join(p for p in (values.get("first_name", ""), values.get("last_name", "")) if p)
        display_name = values.get("display_name", "")
        derived_from_person = False
        if not display_name and person_name:
            # e.g. a Xero contact with no company — trade under their own name
            display_name = person_name
            derived_from_person = True
        if not display_name:
            skipped += 1
            errors.append(f"Row {i}: no name/company/first-last name — skipped")
            continue
        if display_name.lower() in existing_names:
            duplicates += 1
            continue
        customer_type = values.get("customer_type") or ("Private" if derived_from_person else "Commercial")
        if customer_type not in ("Commercial", "Private"):
            customer_type = "Commercial"
        notes = values.get("notes", "")
        if values.get("secondary_email"):
            extra = f"Secondary email: {values['secondary_email']}"
            notes = f"{notes}\n{extra}".strip()
        try:
            save_customer(db, {
                "customer_type": customer_type,
                "display_name": display_name,
                "contact_name": values.get("contact_name") or (person_name if not derived_from_person else ""),
                "telephone": values.get("telephone", ""),
                "mobile": values.get("mobile", ""),
                "email": values.get("email", ""),
                "address_1": values.get("address_1", ""),
                "address_2": values.get("address_2", ""),
                "town": values.get("town", ""),
                "postcode": values.get("postcode", ""),
                "payment_terms": values.get("payment_terms", ""),
                "customer_group": values.get("customer_group", ""),
                "notes": notes,
            }, sync_xero=False)  # these customers came from Xero already
            existing_names.add(display_name.lower())
            created += 1
        except Exception as exc:  # keep going — one bad row shouldn't kill the whole import
            skipped += 1
            errors.append(f"Row {i} ({display_name}): {exc}")
    return {"created": created, "skipped": skipped, "duplicates": duplicates, "errors": errors}


def save_customer(db: Session, values: dict, customer_id: int | None = None, sync_xero: bool = True) -> models.Customer:
    is_new = customer_id is None
    if customer_id:
        customer = db.get(models.Customer, customer_id)
        for key, value in values.items():
            setattr(customer, key, value)
    else:
        customer = models.Customer(**values)
        db.add(customer)
    db.flush()
    if is_new and sync_xero:
        sync_customer_to_xero(db, customer, XERO_CLIENT_ID, XERO_CLIENT_SECRET)
    return customer


CUSTOMERS_PER_PAGE = 25


def search_customers(db: Session, query: str = "", page: int = 1, per_page: int = CUSTOMERS_PER_PAGE):
    """One page of active customers, optionally filtered by a search term
    matched against name, contact, email, phones, town, postcode and group
    — so the Customers page never has to load the whole list. Returns
    (customers, total_matching)."""
    stmt = select(models.Customer).where(models.Customer.active.is_(True))
    term = (query or "").strip().lower()
    if term:
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        cols = (models.Customer.display_name, models.Customer.contact_name, models.Customer.email,
                models.Customer.mobile, models.Customer.telephone, models.Customer.town,
                models.Customer.postcode, models.Customer.customer_group)
        stmt = stmt.where(or_(*[func.lower(c).like(like, escape="\\") for c in cols]))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = max(1, page)
    rows = list(db.scalars(
        stmt.order_by(func.lower(models.Customer.display_name))
        .limit(per_page).offset((page - 1) * per_page)
    ))
    return rows, total


def _search_documents(db: Session, model, number_col, query: str, status: str, page: int,
                      per_page: int = CUSTOMERS_PER_PAGE):
    """Shared by the quote and order lists: filter by status and a free-text
    term (number, customer, project, site address), newest first, one page
    at a time. Returns (rows, total_matching)."""
    stmt = select(model).join(models.Customer, model.customer_id == models.Customer.customer_id)
    if status:
        stmt = stmt.where(model.status == status)
    term = (query or "").strip().lower()
    if term:
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        cols = [number_col, model.project, model.site_address, models.Customer.display_name]
        if hasattr(model, "xero_invoice_number"):
            cols.append(model.xero_invoice_number)
        stmt = stmt.where(or_(*[func.lower(func.coalesce(c, "")).like(like, escape="\\") for c in cols]))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = list(db.scalars(
        stmt.order_by(model.created_at.desc(), number_col.desc())
        .limit(per_page).offset((max(1, page) - 1) * per_page)
    ))
    return rows, total


def search_orders(db: Session, query: str = "", status: str = "", page: int = 1):
    return _search_documents(db, models.Order, models.Order.order_number, query, status, page)


def search_quotes(db: Session, query: str = "", status: str = "", page: int = 1):
    return _search_documents(db, models.Quote, models.Quote.quote_number, query, status, page)


def customer_delete_impacts(db: Session, customer_ids: list[int]) -> dict:
    """customer_delete_impact for many customers in two queries total
    (not two per customer)."""
    impacts = {cid: {"quote_count": 0, "order_count": 0} for cid in customer_ids}
    if not customer_ids:
        return impacts
    for cid, n in db.execute(
        select(models.Quote.customer_id, func.count()).where(models.Quote.customer_id.in_(customer_ids))
        .group_by(models.Quote.customer_id)
    ):
        impacts[cid]["quote_count"] = n
    for cid, n in db.execute(
        select(models.Order.customer_id, func.count()).where(models.Order.customer_id.in_(customer_ids))
        .group_by(models.Order.customer_id)
    ):
        impacts[cid]["order_count"] = n
    return impacts


def customer_delete_impact(db: Session, customer_id: int) -> dict:
    """What deleting this customer would take with it — shown as a warning
    before an admin confirms, so cascading isn't a surprise."""
    quote_count = db.scalar(select(func.count()).select_from(models.Quote).where(models.Quote.customer_id == customer_id)) or 0
    order_count = db.scalar(select(func.count()).select_from(models.Order).where(models.Order.customer_id == customer_id)) or 0
    return {"quote_count": quote_count, "order_count": order_count}


def delete_customer(db: Session, customer_id: int) -> None:
    """Admin-only, same principle as delete_quote/delete_order — for
    wiping out fake test customers created during the soft rollout. A
    customer can't be deleted while quotes/orders reference it (that FK
    is required, not nullable), so this cascades: deletes every quote and
    order for this customer first (each of which already cleans up its
    own items/reservations/deliveries), then the customer itself."""
    for quote in list(db.scalars(select(models.Quote).where(models.Quote.customer_id == customer_id))):
        delete_quote(db, quote.quote_id)
    for order in list(db.scalars(select(models.Order).where(models.Order.customer_id == customer_id))):
        delete_order(db, order.order_id)
    customer = db.get(models.Customer, customer_id)
    if customer:
        db.delete(customer)
        db.flush()


def save_material(db: Session, values: dict, material_id: int | None = None) -> models.Material:
    if material_id:
        material = db.get(models.Material, material_id)
        for key, value in values.items():
            setattr(material, key, value)
    else:
        material = models.Material(**values)
        db.add(material)
    db.flush()
    return material


def deactivate_material(db: Session, material_id: int) -> None:
    """Soft-delete — e.g. a supplier change makes an old material code
    obsolete. Keeps past recipes/reservations referencing it intact rather
    than a hard delete, which would be blocked by those references anyway."""
    material = db.get(models.Material, material_id)
    if material:
        material.active = False
        db.flush()


def material_delete_impact(db: Session, material_id: int) -> dict:
    """How many active products' recipes use this material — shown as a
    heads-up before removing it, since their recipe would lose that line."""
    recipe_count = db.scalar(
        select(func.count()).select_from(models.Recipe)
        .join(models.Product, models.Recipe.product_id == models.Product.product_id)
        .where(models.Recipe.material_id == material_id, models.Product.active.is_(True))
    ) or 0
    return {"recipe_count": recipe_count}


def receive_stock(db: Session, material_id: int, quantity: float, reference: str = "", notes: str = "") -> None:
    material = db.get(models.Material, material_id)
    if not material:
        raise ValueError("Material not found")
    material.on_hand = Decimal(str(material.on_hand)) + Decimal(str(quantity))
    db.flush()


def deactivate_product(db: Session, product_id: int) -> None:
    """Soft-delete — for a supplier/spec change where the product needs
    retiring. Keeps past quotes/orders that reference it intact rather than
    a hard delete, which would be blocked by those references anyway."""
    product = db.get(models.Product, product_id)
    if product:
        product.active = False
        db.flush()


def save_product(db: Session, values: dict, recipe_lines: list[dict], product_id: int | None = None) -> models.Product:
    if product_id:
        product = db.get(models.Product, product_id)
        for key, value in values.items():
            setattr(product, key, value)
        product.recipes.clear()
        db.flush()
    else:
        product = models.Product(**values)
        db.add(product)
        db.flush()
    for line in recipe_lines:
        db.add(models.Recipe(
            product_id=product.product_id,
            material_id=int(line["material_id"]),
            quantity_per_unit=Decimal(str(line["quantity_per_unit"])),
            waste_percent=Decimal(str(line.get("waste_percent", 0) or 0)),
        ))
    db.flush()
    return product


def recipe_for_product(db: Session, product_id: int) -> list[models.Recipe]:
    return list(db.scalars(select(models.Recipe).where(models.Recipe.product_id == product_id)))


# --- quotes ----------------------------------------------------------------------

def _prepare_items(items: list[dict]) -> tuple[list[dict], Decimal]:
    if not items:
        raise ValueError("Add at least one line item (description, quantity and price) before saving")
    prepared = []
    subtotal = Decimal("0")
    for index, item in enumerate(items, start=1):
        quantity = Decimal(str(item.get("quantity") or 0))
        unit_price = money(item.get("unit_price") or 0)
        if quantity <= 0 or unit_price < 0:
            raise ValueError("Quantities must be positive and prices cannot be negative")
        line_total = money(quantity * unit_price)
        subtotal += line_total
        prepared.append({
            "line_number": index,
            "product_id": int(item["product_id"]) if item.get("product_id") else None,
            "description": str(item.get("description", "")).strip(),
            "quantity": quantity,
            "unit": str(item.get("unit", "m³")).strip(),
            "unit_price": unit_price,
            "line_total": line_total,
        })
    return prepared, money(subtotal)


def update_quote_details(db: Session, quote_id: int, project: str, site_address: str) -> models.Quote:
    """Lets the office fix the project name/site address after a quote's
    been saved — e.g. a site address that was typed too short or pasted
    wrong — without touching its lines, totals or status."""
    quote = db.get(models.Quote, quote_id)
    if not quote:
        raise ValueError("Quote not found")
    quote.project = project.strip()
    quote.site_address = site_address.strip()
    db.flush()
    return quote


def save_quote(db: Session, header: dict, items: list[dict], username: str, quote_id: int | None = None) -> models.Quote:
    prepared, subtotal = _prepare_items(items)
    tax_rate = Decimal(str(header.get("tax_rate", 20) or 0))
    tax_total = money(subtotal * tax_rate / Decimal("100"))
    total = subtotal + tax_total
    status = str(header.get("status", "Draft"))
    if status not in QUOTE_STATUSES:
        raise ValueError("Invalid quotation status")

    if quote_id:
        quote = db.get(models.Quote, quote_id)
        quote.items.clear()
    else:
        quote = models.Quote(
            quote_number=str(header.get("quote_number") or next_quote_number(db)),
            created_by=username,
        )
        db.add(quote)

    quote.revision = str(header.get("revision", "A")).strip() or "A"
    quote.customer_id = int(header["customer_id"])
    quote.project = str(header.get("project", "")).strip()
    quote.site_address = str(header.get("site_address", "")).strip()
    quote.requested_date = str(header.get("requested_date", "")).strip()
    quote.status = status
    quote.validity_days = int(header.get("validity_days", 14) or 14)
    quote.commercial_notes = str(header.get("commercial_notes", "")).strip()
    quote.subtotal = subtotal
    quote.tax_rate = tax_rate
    quote.tax_total = tax_total
    quote.total = total
    if "allocate_stock" in header:
        quote.allocate_stock = bool(header["allocate_stock"])
    elif quote_id is None:
        quote.allocate_stock = True
    db.flush()

    for row in prepared:
        db.add(models.QuoteItem(quote_id=quote.quote_id, **row))
    db.flush()

    _rebuild_quote_reservations(db, quote)
    return quote


def _rebuild_quote_reservations(db: Session, quote: models.Quote) -> None:
    quote.reservations.clear()
    db.flush()
    if quote.status != "Accepted" or not quote.allocate_stock:
        return
    requirements = db.execute(
        select(
            models.Recipe.material_id,
            func.sum(
                models.QuoteItem.quantity * models.Recipe.quantity_per_unit
                * (1 + models.Recipe.waste_percent / Decimal("100"))
            ),
        )
        .join(models.QuoteItem, models.QuoteItem.product_id == models.Recipe.product_id)
        .where(models.QuoteItem.quote_id == quote.quote_id)
        .group_by(models.Recipe.material_id)
    ).all()
    for material_id, required in requirements:
        db.add(models.MaterialReservation(
            quote_id=quote.quote_id, material_id=material_id, quantity=required,
        ))
    db.flush()


def set_quote_status(db: Session, quote_id: int, status: str) -> models.Quote:
    if status not in QUOTE_STATUSES:
        raise ValueError("Invalid quotation status")
    quote = db.get(models.Quote, quote_id)
    quote.status = status
    db.flush()

    if status == "Accepted" and not quote.converted_orders:
        # Won — copy it straight into a live order so it shows up on the
        # jobs board, instead of living on as a quote forever.
        _convert_quote_to_order(db, quote)
        # The order now owns the stock reservation for this job; the quote
        # itself stops reserving so the same material isn't held twice.
        quote.allocate_stock = False
    elif status in ("Lost", "Cancelled"):
        # A quote that was accepted (and so already converted) can still
        # fall through afterwards — cancel the order it became too, so
        # the stock it was holding is released rather than reserved forever.
        for order in quote.converted_orders:
            if order.status not in ("Completed", "Cancelled"):
                set_order_status(db, order.order_id, "Cancelled")

    _rebuild_quote_reservations(db, quote)
    return quote


def _convert_quote_to_order(db: Session, quote: models.Quote) -> models.Order:
    order = models.Order(
        order_number=next_order_number(db),
        created_by=quote.created_by,
        source_quote_id=quote.quote_id,
        customer_id=quote.customer_id,
        project=quote.project,
        site_address=quote.site_address,
        requested_date=quote.requested_date,
        status="Confirmed",
        commercial_notes=quote.commercial_notes,
        subtotal=quote.subtotal,
        tax_rate=quote.tax_rate,
        tax_total=quote.tax_total,
        total=quote.total,
        # Carries over whatever the quote's allocate-stock failsafe was set
        # to, so a quote that was deliberately left un-reserved (e.g. job's
        # a week out) doesn't suddenly grab stock the moment it's won.
        allocate_stock=quote.allocate_stock,
    )
    db.add(order)
    db.flush()
    for line_number, item in enumerate(sorted(quote.items, key=lambda i: i.line_number), start=1):
        db.add(models.OrderItem(
            order_id=order.order_id, line_number=line_number, product_id=item.product_id,
            description=item.description, quantity=item.quantity, unit=item.unit,
            unit_price=item.unit_price, line_total=item.line_total,
        ))
    db.flush()
    _rebuild_order_reservations(db, order)
    return order


def set_quote_allocate_stock(db: Session, quote_id: int, allocate: bool) -> models.Quote:
    """The manual 'allocate stock: yes/no' failsafe. Lets the office un-reserve
    materials for an Accepted quote that isn't needed for a while, so stock
    stays free for jobs happening in the next day or two — without changing
    the quote's status or touching its lines.

    Once a quote has been won and converted to an order, the order owns the
    reservation instead — this becomes a no-op so the two can't double up."""
    quote = db.get(models.Quote, quote_id)
    if not quote:
        raise ValueError("Quotation not found")
    if quote.converted_orders:
        return quote
    quote.allocate_stock = bool(allocate)
    db.flush()
    _rebuild_quote_reservations(db, quote)
    return quote


def delete_quote(db: Session, quote_id: int) -> None:
    """Admin-only, for cleaning up test/skewed data during the soft
    rollout — a hard delete, not a status change. Items and reservations
    cascade automatically; a quote that's already been converted to an
    order is left alone (the order stands on its own either way)."""
    quote = db.get(models.Quote, quote_id)
    if quote:
        db.delete(quote)
        db.flush()


# --- orders ------------------------------------------------------------------------

def update_order_details(db: Session, order_id: int, project: str, site_address: str) -> models.Order:
    """Lets the office fix the project name/site address after an order's
    been saved — e.g. the delivery driver flagged the address got cut
    short — without touching its lines, totals, status or stock
    allocation. Also clears the cached geocode so the next ETA refresh
    re-geocodes the corrected address instead of reusing the old one."""
    order = db.get(models.Order, order_id)
    if not order:
        raise ValueError("Order not found")
    new_address = site_address.strip()
    if new_address != order.site_address:
        order.site_latitude = None
        order.site_longitude = None
    order.project = project.strip()
    order.site_address = new_address
    db.flush()
    return order


def save_order(db: Session, header: dict, items: list[dict], username: str, order_id: int | None = None) -> models.Order:
    prepared, subtotal = _prepare_items(items)
    tax_rate = Decimal(str(header.get("tax_rate", 20) or 0))
    tax_total = money(subtotal * tax_rate / Decimal("100"))
    total = subtotal + tax_total
    status = str(header.get("status", "Draft"))
    if status not in ORDER_STATUSES:
        raise ValueError("Invalid order status")

    if order_id:
        order = db.get(models.Order, order_id)
        order.items.clear()
    else:
        order = models.Order(
            order_number=str(header.get("order_number") or next_order_number(db)),
            created_by=username,
        )
        db.add(order)

    order.customer_id = int(header["customer_id"])
    order.project = str(header.get("project", "")).strip()
    order.site_address = str(header.get("site_address", "")).strip()
    order.requested_date = str(header.get("requested_date", "")).strip()
    order.status = status
    order.commercial_notes = str(header.get("commercial_notes", "")).strip()
    order.subtotal = subtotal
    order.tax_rate = tax_rate
    order.tax_total = tax_total
    order.total = total
    if "allocate_stock" in header:
        order.allocate_stock = bool(header["allocate_stock"])
    elif order_id is None:
        order.allocate_stock = True
    db.flush()

    for row in prepared:
        db.add(models.OrderItem(order_id=order.order_id, **row))
    db.flush()

    _rebuild_order_reservations(db, order)
    return order


def _rebuild_order_reservations(db: Session, order: models.Order) -> None:
    order.reservations.clear()
    db.flush()
    if order.status != "Confirmed" or not order.allocate_stock:
        return
    requirements = db.execute(
        select(
            models.Recipe.material_id,
            func.sum(
                models.OrderItem.quantity * models.Recipe.quantity_per_unit
                * (1 + models.Recipe.waste_percent / Decimal("100"))
            ),
        )
        .join(models.OrderItem, models.OrderItem.product_id == models.Recipe.product_id)
        .where(models.OrderItem.order_id == order.order_id)
        .group_by(models.Recipe.material_id)
    ).all()
    for material_id, required in requirements:
        db.add(models.OrderMaterialReservation(
            order_id=order.order_id, material_id=material_id, quantity=required,
        ))
    db.flush()
    db.expire(order, ["reservations"])  # rows were added directly, so reload the collection next time


def set_order_status(db: Session, order_id: int, status: str) -> models.Order:
    if status not in ORDER_STATUSES:
        raise ValueError("Invalid order status")
    order = db.get(models.Order, order_id)
    order.status = status
    db.flush()
    _rebuild_order_reservations(db, order)
    if status == "Completed":
        sync_order_to_xero(db, order, XERO_CLIENT_ID, XERO_CLIENT_SECRET)
    return order


def set_order_allocate_stock(db: Session, order_id: int, allocate: bool) -> models.Order:
    """Same manual failsafe as set_quote_allocate_stock, for Confirmed orders."""
    order = db.get(models.Order, order_id)
    if not order:
        raise ValueError("Order not found")
    order.allocate_stock = bool(allocate)
    db.flush()
    _rebuild_order_reservations(db, order)
    return order


def delete_order(db: Session, order_id: int) -> None:
    """Admin-only, same principle as delete_quote — a hard delete for
    cleaning up test/skewed data. Items, reservations, deliveries and
    their GPS pings, extras and Tiger One invoices/credit notes all cascade automatically. Note: if this order was
    already pushed to Xero as an invoice, deleting it here does NOT
    remove or void that invoice in Xero — only the Tiger One record."""
    order = db.get(models.Order, order_id)
    if order:
        # Credit notes point at the invoice they cancel; unlink those first so the
        # invoices can be deleted together in any order without a FK violation.
        for inv in order.invoices:
            inv.credits_invoice_id = None
        db.flush()
        db.delete(order)
        db.flush()


# --- stock -----------------------------------------------------------------------

def material_balances(db: Session) -> list[dict]:
    quote_reserved = dict(db.execute(
        select(models.MaterialReservation.material_id, func.sum(models.MaterialReservation.quantity))
        .group_by(models.MaterialReservation.material_id)
    ).all())
    order_reserved = dict(db.execute(
        select(models.OrderMaterialReservation.material_id, func.sum(models.OrderMaterialReservation.quantity))
        .group_by(models.OrderMaterialReservation.material_id)
    ).all())
    rows = []
    for material in db.scalars(select(models.Material).where(models.Material.active.is_(True)).order_by(models.Material.name)):
        q_reserved = Decimal(str(quote_reserved.get(material.material_id, 0) or 0))
        o_reserved = Decimal(str(order_reserved.get(material.material_id, 0) or 0))
        on_hand = Decimal(str(material.on_hand))
        rows.append({
            "material_id": material.material_id, "code": material.code, "name": material.name,
            "unit": material.unit, "on_hand": on_hand, "reorder_level": material.reorder_level,
            "reorder_quantity": material.reorder_quantity, "unit_cost": material.unit_cost,
            "supplier": material.supplier,
            "quote_reserved": q_reserved, "order_reserved": o_reserved,
            "reserved": q_reserved + o_reserved, "available": on_hand - q_reserved - o_reserved,
        })
    return rows


# --- payloads for documents / API -------------------------------------------------

def quote_payload(db: Session, quote_id: int) -> dict:
    quote = db.get(models.Quote, quote_id)
    if not quote:
        raise ValueError("Quotation not found")
    customer = quote.customer
    return {
        "quote_number": quote.quote_number, "revision": quote.revision,
        "status": quote.status, "project": quote.project, "site_address": quote.site_address,
        "requested_date": quote.requested_date, "validity_days": quote.validity_days,
        "created_at": quote.created_at.isoformat() if quote.created_at else "",
        "commercial_notes": quote.commercial_notes,
        "customer_name": customer.display_name, "customer_type": customer.customer_type,
        "contact_name": customer.contact_name, "telephone": customer.telephone, "mobile": customer.mobile,
        "address_1": customer.address_1, "address_2": customer.address_2, "town": customer.town,
        "postcode": customer.postcode, "payment_terms": customer.payment_terms,
        "subtotal": quote.subtotal, "tax_rate": quote.tax_rate, "tax_total": quote.tax_total,
        "total": quote.total, "allocate_stock": quote.allocate_stock,
        "company_name": get_setting(db, "company_name", "Tiger Concrete Ltd"),
        "company_telephone": get_setting(db, "company_telephone", "0116 298 3234"),
        "company_email": get_setting(db, "company_email", "office@tigerconcrete.co.uk"),
        "company_address": get_setting(db, "company_address", "Leicestershire"),
        "items": [
            {"description": i.description, "quantity": i.quantity, "unit": i.unit,
             "unit_price": i.unit_price, "line_total": i.line_total}
            for i in sorted(quote.items, key=lambda i: i.line_number)
        ],
    }


def order_payload(db: Session, order_id: int) -> dict:
    order = db.get(models.Order, order_id)
    if not order:
        raise ValueError("Order not found")
    customer = order.customer
    return {
        "order_number": order.order_number, "document_number": order.order_number,
        "revision": "A", "status": order.status, "project": order.project,
        "site_address": order.site_address, "requested_date": order.requested_date,
        "created_at": order.created_at.isoformat() if order.created_at else "",
        "commercial_notes": order.commercial_notes,
        "source_quote_number": order.source_quote.quote_number if order.source_quote else "",
        "customer_name": customer.display_name, "customer_type": customer.customer_type,
        "contact_name": customer.contact_name, "telephone": customer.telephone, "mobile": customer.mobile,
        "address_1": customer.address_1, "address_2": customer.address_2, "town": customer.town,
        "postcode": customer.postcode, "payment_terms": customer.payment_terms,
        "subtotal": order.subtotal, "tax_rate": order.tax_rate, "tax_total": order.tax_total,
        "total": order.total, "allocate_stock": order.allocate_stock,
        "company_name": get_setting(db, "company_name", "Tiger Concrete Ltd"),
        "company_telephone": get_setting(db, "company_telephone", "0116 298 3234"),
        "company_email": get_setting(db, "company_email", "office@tigerconcrete.co.uk"),
        "company_address": get_setting(db, "company_address", "Leicestershire"),
        "items": [
            {"description": i.description, "quantity": i.quantity, "unit": i.unit,
             "unit_price": i.unit_price, "line_total": i.line_total}
            for i in sorted(order.items, key=lambda i: i.line_number)
        ],
    }


def get_setting(db: Session, key: str, default: str = "") -> str:
    setting = db.get(models.Setting, key)
    return setting.value if setting else default


def extract_calendar_embed_url(text: str) -> str:
    """Accepts the Google Calendar embed link OR the whole <iframe ...> snippet Google gives you,
    and returns just the https://calendar.google.com/calendar/embed?... address ('' to clear)."""
    import html, re
    text = (text or "").strip()
    if not text:
        return ""
    match = re.search(r'src\s*=\s*["\']([^"\']+)["\']', text)
    url = html.unescape(match.group(1) if match else text).strip()
    if not re.match(r"^https://calendar\.google\.com/calendar/(u/\d+/)?embed\?", url):
        raise ValueError("That doesn't look like a Google Calendar embed link - it should start https://calendar.google.com/calendar/embed?")
    return url


def calendar_embed_url(db: Session) -> str:
    return get_setting(db, "calendar_embed_url", "")


def save_calendar_embed_url(db: Session, text: str) -> None:
    url = extract_calendar_embed_url(text)
    row = db.get(models.Setting, "calendar_embed_url")
    if row:
        row.value = url
    else:
        db.add(models.Setting(key="calendar_embed_url", value=url))
    db.flush()


def database_summary(db: Session) -> dict:
    result = {
        "commercial_customers": db.scalar(select(func.count()).select_from(models.Customer).where(
            models.Customer.active.is_(True), models.Customer.customer_type == "Commercial")) or 0,
        "private_customers": db.scalar(select(func.count()).select_from(models.Customer).where(
            models.Customer.active.is_(True), models.Customer.customer_type == "Private")) or 0,
        "open_quotes": db.scalar(select(func.count()).select_from(models.Quote).where(
            models.Quote.status.in_(("Draft", "Issued")))) or 0,
        "open_orders": db.scalar(select(func.count()).select_from(models.Order).where(
            models.Order.status.in_(("Draft", "Confirmed")))) or 0,
    }
    result["low_stock"] = sum(1 for row in material_balances(db) if row["available"] <= row["reorder_level"])
    return result


# --- deliveries: POD + tracking (new) ----------------------------------------------

# --- push notifications -----------------------------------------------------------------

def save_push_subscription(db: Session, driver_user_id: int, endpoint: str, p256dh: str, auth: str) -> models.PushSubscription:
    """Upserts by endpoint — a driver re-enabling alerts on the same
    device (e.g. after reinstalling the app) updates the existing row
    rather than piling up duplicates."""
    sub = db.scalar(select(models.PushSubscription).where(models.PushSubscription.endpoint == endpoint))
    if sub:
        sub.driver_user_id = driver_user_id
        sub.p256dh = p256dh
        sub.auth = auth
    else:
        sub = models.PushSubscription(
            driver_user_id=driver_user_id, endpoint=endpoint, p256dh=p256dh, auth=auth,
        )
        db.add(sub)
    db.flush()
    return sub


def remove_push_subscription(db: Session, endpoint: str) -> None:
    sub = db.scalar(select(models.PushSubscription).where(models.PushSubscription.endpoint == endpoint))
    if sub:
        db.delete(sub)
        db.flush()


def notify_driver_new_job(db: Session, driver_user_id: int, title: str, body: str, url: str = "/driver") -> None:
    """Pushes a real notification to every device that driver has
    enabled alerts on — best-effort in every sense: no subscriptions
    (alerts never turned on, or VAPID keys not configured) is a silent
    no-op, and a dead subscription (push service returns 404/410because
    the driver uninstalled the app, say) is cleaned up rather than kept
    around to fail forever. Never raises — a notification failing is
    never a reason to fail the scheduling action that triggered it."""
    if not push_client.is_configured():
        return
    try:
        subs = list(db.scalars(
            select(models.PushSubscription).where(models.PushSubscription.driver_user_id == driver_user_id)
        ))
        for sub in subs:
            result = push_client.send_push(sub.endpoint, sub.p256dh, sub.auth, title, body, url)
            if result.expired:
                db.delete(sub)
        db.flush()
    except Exception:
        pass  # a notification is a nice-to-have, never something that should break scheduling


def notify_office(db: Session, title: str, body: str, url: str = "/") -> None:
    """Pushes an OS-level notification (Windows toast, bottom-right of the
    screen, even with the app minimised or closed) to every office user who
    has turned on desktop notifications. Best-effort like every push: no
    subscribers / VAPID keys not configured is a silent no-op, dead
    subscriptions are cleaned up, and it never raises."""
    if not push_client.is_configured():
        return
    try:
        subs = list(db.scalars(
            select(models.PushSubscription)
            .join(models.AppUser, models.AppUser.user_id == models.PushSubscription.driver_user_id)
            .where(models.AppUser.role != "Driver", models.AppUser.active.is_(True))
        ))
        for sub in subs:
            result = push_client.send_push(sub.endpoint, sub.p256dh, sub.auth, title, body, url)
            if result.expired:
                db.delete(sub)
        db.flush()
    except Exception:
        pass


def send_test_push(db: Session, user_id: int) -> int:
    """Sends a test notification to just this user's devices. Returns how
    many subscriptions it was attempted on (0 = notifications not turned on)."""
    if not push_client.is_configured():
        return -1
    subs = list(db.scalars(select(models.PushSubscription).where(models.PushSubscription.driver_user_id == user_id)))
    for sub in subs:
        result = push_client.send_push(sub.endpoint, sub.p256dh, sub.auth, "Tiger One test", "Notifications are working 🎉", "/")
        if result.expired:
            db.delete(sub)
    db.flush()
    return len(subs)


def create_delivery(
    db: Session, order_id: int,
    driver_user_id: int | None = None, driver_name: str = "",
    vehicle_id: int | None = None, vehicle: str = "",
    scheduled_date: date | None = None,
) -> models.Delivery:
    if driver_user_id and not driver_name:
        driver = db.get(models.AppUser, driver_user_id)
        driver_name = driver.full_name if driver else ""
    if vehicle_id and not vehicle:
        vehicle_row = db.get(models.Vehicle, vehicle_id)
        vehicle = vehicle_row.registration if vehicle_row else ""
    resolved_date = scheduled_date or datetime.now(timezone.utc).date()
    next_sequence = 0
    if driver_user_id:
        # Lands at the end of that driver's day by default — dragged
        # into a specific position afterwards if it needs to jump the
        # queue.
        max_sequence = db.scalar(
            select(func.max(models.Delivery.sequence)).where(
                models.Delivery.driver_user_id == driver_user_id,
                models.Delivery.scheduled_date == resolved_date,
            )
        )
        next_sequence = (max_sequence or 0) + 1
    delivery = models.Delivery(
        order_id=order_id, driver_user_id=driver_user_id, driver_name=driver_name,
        vehicle_id=vehicle_id, vehicle=vehicle,
        scheduled_date=resolved_date, sequence=next_sequence,
        status="Scheduled", access_token=new_access_token(),
    )
    db.add(delivery)
    db.flush()
    if driver_user_id:
        order = db.get(models.Order, order_id)
        label = order.customer.display_name if order and order.customer else "a customer"
        notify_driver_new_job(db, driver_user_id, "New job assigned", f"{label} — {order.project or 'delivery'}" if order else "A new delivery has been scheduled")
    return delivery


def reassign_delivery(
    db: Session, delivery_id: int,
    driver_user_id: int | None, vehicle_id: int | None,
) -> models.Delivery:
    """Change who's doing a scheduled/en-route delivery — a job handed to
    the wrong driver, a truck that's broken down, etc. Not allowed once
    it's already Delivered (that history shouldn't change retroactively)."""
    delivery = db.get(models.Delivery, delivery_id)
    if not delivery:
        raise ValueError("Delivery not found")
    if delivery.status == "Delivered":
        raise ValueError("Can't reassign a delivery that's already been signed off")
    if driver_user_id:
        driver = db.get(models.AppUser, driver_user_id)
        if delivery.driver_user_id != driver_user_id:
            delivery.start_minutes = None  # a time slot belongs to one driver's day
        delivery.driver_user_id = driver_user_id
        delivery.driver_name = driver.full_name if driver else ""
        # Lands at the end of the new driver's day by default — same
        # principle as a freshly-scheduled job.
        max_sequence = db.scalar(
            select(func.max(models.Delivery.sequence)).where(
                models.Delivery.driver_user_id == driver_user_id,
                models.Delivery.scheduled_date == delivery.scheduled_date,
                models.Delivery.delivery_id != delivery.delivery_id,
            )
        )
        delivery.sequence = (max_sequence or 0) + 1
    if vehicle_id:
        vehicle_row = db.get(models.Vehicle, vehicle_id)
        delivery.vehicle_id = vehicle_id
        delivery.vehicle = vehicle_row.registration if vehicle_row else ""
    db.flush()
    if driver_user_id:
        order = delivery.order
        label = order.customer.display_name if order and order.customer else "a customer"
        notify_driver_new_job(db, driver_user_id, "Job assigned to you", f"{label} — {order.project or 'delivery'}" if order else "A delivery has been reassigned to you")
    return delivery


def unassign_delivery(db: Session, delivery_id: int) -> models.Delivery:
    """Removes the driver from a scheduled/en-route delivery without
    cancelling the job itself — sends it back to the Unassigned column on
    the kanban board for when a job needs to move but it's not yet known
    who'll do it. Same 'not once Delivered' rule as reassign_delivery."""
    delivery = db.get(models.Delivery, delivery_id)
    if not delivery:
        raise ValueError("Delivery not found")
    if delivery.status == "Delivered":
        raise ValueError("Can't unassign a delivery that's already been signed off")
    delivery.driver_user_id = None
    delivery.driver_name = ""
    delivery.start_minutes = None
    db.flush()
    return delivery


def get_delivery(db: Session, delivery_id: int) -> models.Delivery | None:
    return db.get(models.Delivery, delivery_id)


# --- kanban job board -------------------------------------------------------------------

def unscheduled_confirmed_orders(db: Session, for_date: str) -> list[models.Order]:
    """Confirmed orders due on this date with no delivery scheduled yet —
    the 'Unassigned' column on the kanban board."""
    return list(db.scalars(
        select(models.Order)
        .where(models.Order.status == "Confirmed", models.Order.requested_date == for_date)
        .where(~models.Order.deliveries.any())
        .order_by(models.Order.order_number)
    ))


def deliveries_for_date(db: Session, for_date) -> list[models.Delivery]:
    """Every non-cancelled delivery scheduled for a given date, across all
    drivers — the driver columns on the kanban board."""
    return list(db.scalars(
        select(models.Delivery)
        .where(models.Delivery.scheduled_date == for_date, models.Delivery.status != "Cancelled")
        .order_by(models.Delivery.delivery_id)
    ))


def deliveries_between(db: Session, start, end) -> list[models.Delivery]:
    """Non-cancelled deliveries scheduled from start to end inclusive (week/month views)."""
    return list(db.scalars(
        select(models.Delivery)
        .where(models.Delivery.scheduled_date >= start, models.Delivery.scheduled_date <= end,
               models.Delivery.status != "Cancelled")
        .order_by(models.Delivery.scheduled_date, models.Delivery.start_minutes, models.Delivery.delivery_id)
    ))


def entries_between(db: Session, start, end) -> list[models.ScheduleEntry]:
    return list(db.scalars(
        select(models.ScheduleEntry)
        .where(models.ScheduleEntry.entry_date >= start, models.ScheduleEntry.entry_date <= end)
        .order_by(models.ScheduleEntry.entry_date, models.ScheduleEntry.start_minutes)
    ))


def unscheduled_confirmed_orders_between(db: Session, start, end) -> list[models.Order]:
    """Confirmed orders due in the range that have no delivery yet (dates are stored as ISO text)."""
    return list(db.scalars(
        select(models.Order)
        .where(models.Order.status == "Confirmed",
               models.Order.requested_date >= start.isoformat(), models.Order.requested_date <= end.isoformat())
        .where(~models.Order.deliveries.any())
        .order_by(models.Order.requested_date, models.Order.order_number)
    ))


def range_for_view(view: str, anchor) -> tuple:
    """(first_day, last_day) shown for a week (Mon-Sun) or month (whole Mon-Sun weeks) view."""
    if view == "month":
        first = anchor.replace(day=1)
        nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
        last = nxt - timedelta(days=1)
        return first - timedelta(days=first.weekday()), last + timedelta(days=6 - last.weekday())
    monday = anchor - timedelta(days=anchor.weekday())
    return monday, monday + timedelta(days=6)


# --- timetable (15-minute appointment-style day view) -----------------------------------

TIMETABLE_START_MIN = 8 * 60    # 08:00
TIMETABLE_END_MIN = 20 * 60     # 20:00
TIMETABLE_SLOT_MIN = 15
DEFAULT_JOB_MINUTES = 120


def fmt_minutes(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _validate_slot(db: Session, driver_user_id: int, for_date, start: int, duration: int,
                   exclude_delivery_id: int | None = None, exclude_entry_id: int | None = None) -> None:
    if start % TIMETABLE_SLOT_MIN or duration % TIMETABLE_SLOT_MIN or duration < TIMETABLE_SLOT_MIN:
        raise ValueError("Jobs go in 15-minute blocks")
    if start < TIMETABLE_START_MIN or start + duration > TIMETABLE_END_MIN:
        raise ValueError(f"That's outside the {fmt_minutes(TIMETABLE_START_MIN)}-{fmt_minutes(TIMETABLE_END_MIN)} timetable")
    query = select(models.Delivery).where(
        models.Delivery.driver_user_id == driver_user_id,
        models.Delivery.scheduled_date == for_date,
        models.Delivery.status != "Cancelled",
        models.Delivery.start_minutes.is_not(None),
    )
    if exclude_delivery_id:
        query = query.where(models.Delivery.delivery_id != exclude_delivery_id)
    for other in db.scalars(query):
        if start < other.start_minutes + other.duration_minutes and other.start_minutes < start + duration:
            raise ValueError(
                f"Clashes with {other.order.order_number} "
                f"({fmt_minutes(other.start_minutes)}-{fmt_minutes(other.start_minutes + other.duration_minutes)})"
            )
    entries = select(models.ScheduleEntry).where(
        models.ScheduleEntry.driver_user_id == driver_user_id,
        models.ScheduleEntry.entry_date == for_date,
    )
    if exclude_entry_id:
        entries = entries.where(models.ScheduleEntry.entry_id != exclude_entry_id)
    for other in db.scalars(entries):
        if start < other.start_minutes + other.duration_minutes and other.start_minutes < start + duration:
            raise ValueError(
                f"Clashes with {other.title} "
                f"({fmt_minutes(other.start_minutes)}-{fmt_minutes(other.start_minutes + other.duration_minutes)})"
            )


ENTRY_CATEGORIES = ["Yard work", "Maintenance", "Vehicle servicing", "Training", "Other"]


def entries_for_date(db: Session, for_date) -> list[models.ScheduleEntry]:
    return list(db.scalars(
        select(models.ScheduleEntry).where(models.ScheduleEntry.entry_date == for_date)
        .order_by(models.ScheduleEntry.start_minutes)
    ))


def entries_for_driver(db: Session, driver_user_id: int, from_date) -> list[models.ScheduleEntry]:
    """A driver's non-delivery tasks from a date onwards — shown on their app."""
    return list(db.scalars(
        select(models.ScheduleEntry).where(
            models.ScheduleEntry.driver_user_id == driver_user_id,
            models.ScheduleEntry.entry_date >= from_date,
        ).order_by(models.ScheduleEntry.entry_date, models.ScheduleEntry.start_minutes)
    ))


def save_schedule_entry(db: Session, driver_user_id: int, for_date, start_minutes: int,
                        duration_minutes: int, title: str, category: str = "Other", notes: str = "",
                        entry_id: int | None = None) -> models.ScheduleEntry:
    title = title.strip()
    if not title:
        raise ValueError("Give the task a name (e.g. 'Yard tidy')")
    if not db.get(models.AppUser, driver_user_id):
        raise ValueError("Driver not found")
    if category not in ENTRY_CATEGORIES:
        category = "Other"
    _validate_slot(db, driver_user_id, for_date, start_minutes, duration_minutes, exclude_entry_id=entry_id)
    if entry_id:
        entry = db.get(models.ScheduleEntry, entry_id)
        if not entry:
            raise ValueError("Task not found")
    else:
        entry = models.ScheduleEntry(entry_date=for_date)
        db.add(entry)
    entry.driver_user_id = driver_user_id
    entry.entry_date = for_date
    entry.start_minutes = start_minutes
    entry.duration_minutes = duration_minutes
    entry.title = title
    entry.category = category
    entry.notes = notes.strip()
    db.flush()
    return entry


def move_schedule_entry(db: Session, entry_id: int, driver_user_id: int, start_minutes: int,
                        duration_minutes: int) -> models.ScheduleEntry:
    entry = db.get(models.ScheduleEntry, entry_id)
    if not entry:
        raise ValueError("Task not found")
    return save_schedule_entry(db, driver_user_id, entry.entry_date, start_minutes, duration_minutes,
                               entry.title, entry.category, entry.notes, entry_id=entry_id)


def delete_schedule_entry(db: Session, entry_id: int) -> None:
    entry = db.get(models.ScheduleEntry, entry_id)
    if entry:
        db.delete(entry)
        db.flush()


def _resequence_driver_day(db: Session, driver_user_id: int, for_date) -> None:
    """Keeps the driver's own job list (ordered by sequence) in the same
    order as their timetable: timed jobs by start time, untimed after."""
    rows = list(db.scalars(
        select(models.Delivery).where(
            models.Delivery.driver_user_id == driver_user_id,
            models.Delivery.scheduled_date == for_date,
            models.Delivery.status != "Cancelled",
        )
    ))
    rows.sort(key=lambda d: (d.start_minutes is None, d.start_minutes or 0, d.sequence))
    for position, row in enumerate(rows, start=1):
        row.sequence = position
    db.flush()


def place_delivery(db: Session, delivery_id: int, driver_user_id: int, start_minutes: int,
                   duration_minutes: int | None = None) -> models.Delivery:
    """Puts an existing delivery into a driver's timetable slot (moving it
    to that driver if needed, or just changing its time/length)."""
    delivery = db.get(models.Delivery, delivery_id)
    if not delivery:
        raise ValueError("Delivery not found")
    if delivery.status == "Delivered":
        raise ValueError("Can't move a delivery that's already been signed off")
    duration = duration_minutes or delivery.duration_minutes or DEFAULT_JOB_MINUTES
    _validate_slot(db, driver_user_id, delivery.scheduled_date, start_minutes, duration, exclude_delivery_id=delivery_id)
    previous_driver = delivery.driver_user_id
    if previous_driver != driver_user_id:
        reassign_delivery(db, delivery_id, driver_user_id=driver_user_id, vehicle_id=None)
    delivery.start_minutes = start_minutes
    delivery.duration_minutes = duration
    db.flush()
    _resequence_driver_day(db, driver_user_id, delivery.scheduled_date)
    if previous_driver and previous_driver != driver_user_id:
        _resequence_driver_day(db, previous_driver, delivery.scheduled_date)
    return delivery


def schedule_order_at_slot(db: Session, order_id: int, driver_user_id: int, for_date,
                           start_minutes: int, duration_minutes: int = DEFAULT_JOB_MINUTES) -> models.Delivery:
    """Creates the delivery for an unscheduled order straight into a slot."""
    _validate_slot(db, driver_user_id, for_date, start_minutes, duration_minutes)
    delivery = create_delivery(db, order_id, driver_user_id=driver_user_id, scheduled_date=for_date)
    delivery.start_minutes = start_minutes
    delivery.duration_minutes = duration_minutes
    db.flush()
    _resequence_driver_day(db, driver_user_id, for_date)
    return delivery


def active_delivery_ids_for_driver(db: Session, driver_user_id: int) -> list[int]:
    """A driver's currently active (not yet Delivered/Cancelled) delivery
    IDs — what the driver app polls to notice its job list has changed,
    without needing a manual refresh."""
    return list(db.scalars(
        select(models.Delivery.delivery_id).where(
            models.Delivery.driver_user_id == driver_user_id,
            models.Delivery.status.in_(("Scheduled", "En Route")),
        )
    ))


def get_delivery_by_token(db: Session, token: str) -> models.Delivery | None:
    return db.scalar(select(models.Delivery).where(models.Delivery.access_token == token))


# --- vehicles ---------------------------------------------------------------------------

def save_vehicle(
    db: Session, registration: str, description: str = "",
    traccar_device_id: str = "", vehicle_id: int | None = None,
) -> models.Vehicle:
    if vehicle_id:
        vehicle = db.get(models.Vehicle, vehicle_id)
        vehicle.registration = registration.strip().upper()
        vehicle.description = description.strip()
    else:
        vehicle = models.Vehicle(
            registration=registration.strip().upper(), description=description.strip(),
            traccar_device_id=traccar_device_id.strip() or None, qr_token=new_access_token(),
        )
        db.add(vehicle)
    db.flush()
    return vehicle


def list_vehicles(db: Session) -> list[models.Vehicle]:
    return list(db.scalars(
        select(models.Vehicle).where(models.Vehicle.active.is_(True)).order_by(models.Vehicle.registration)
    ))


def deactivate_vehicle(db: Session, vehicle_id: int) -> None:
    vehicle = db.get(models.Vehicle, vehicle_id)
    if vehicle:
        vehicle.active = False
        db.flush()


def deliveries_for_driver(db: Session, driver_user_id: int, include_delivered: bool = False) -> list[models.Delivery]:
    """A driver's own jobs — what their dashboard shows after they log in.
    Ordered by the office's priority sequence within each day, not just
    creation order, so the driver actually sees jobs in the order
    they're meant to be done."""
    query = select(models.Delivery).where(models.Delivery.driver_user_id == driver_user_id)
    if not include_delivered:
        query = query.where(models.Delivery.status != "Delivered", models.Delivery.status != "Cancelled")
    return list(db.scalars(query.order_by(models.Delivery.scheduled_date, models.Delivery.sequence)))


def reorder_deliveries(db: Session, delivery_ids_in_order: list[int]) -> None:
    """Sets each delivery's sequence to its position in the given list —
    called after dragging cards into a new order within a driver's
    column on the kanban board."""
    for index, delivery_id in enumerate(delivery_ids_in_order):
        delivery = db.get(models.Delivery, delivery_id)
        if delivery:
            delivery.sequence = index
    db.flush()


def get_or_geocode_site_location(db: Session, order: models.Order) -> tuple[float, float] | None:
    """Cached geocode of an order's site address — resolves via Nominatim
    once, then reuses the stored result on every later call, rather than
    re-geocoding the same address repeatedly."""
    if order.site_latitude is not None and order.site_longitude is not None:
        return float(order.site_latitude), float(order.site_longitude)
    result = routing_client.geocode_address(order.site_address)
    if result:
        order.site_latitude, order.site_longitude = result
        db.flush()
    return result


def refresh_etas_for_active_deliveries(db: Session) -> int:
    """Recomputes ETA for every En Route delivery whose driver's tablet has
    a known position — called from the same background loop that syncs
    Traccar positions, not on every dashboard page load, to avoid
    hammering the free public routing/geocoding services. Returns how
    many were updated. Best-effort per delivery: one bad address or a
    routing failure never stops the rest from updating."""
    deliveries = list(db.scalars(
        select(models.Delivery).where(models.Delivery.status == "En Route", models.Delivery.driver_user_id.isnot(None))
    ))
    updated = 0
    for delivery in deliveries:
        try:
            driver = db.get(models.AppUser, delivery.driver_user_id)
            if not driver or driver.last_latitude is None or driver.last_longitude is None:
                continue
            # Skip a tablet that hasn't reported in a while — showing an
            # ETA computed from a stale position would be misleading.
            if not driver.last_position_at or (datetime.now(timezone.utc) - driver.last_position_at.replace(tzinfo=timezone.utc)) > timedelta(minutes=10):
                continue
            order = delivery.order
            destination = get_or_geocode_site_location(db, order)
            if not destination:
                continue
            eta_seconds = routing_client.get_eta_seconds(
                float(driver.last_latitude), float(driver.last_longitude), destination[0], destination[1],
            )
            if eta_seconds is None:
                continue
            delivery.eta_minutes = round(eta_seconds / 60)
            delivery.eta_updated_at = datetime.now(timezone.utc)
            updated += 1
        except Exception:
            continue  # one bad delivery never stops the rest
    if updated:
        db.flush()
    return updated


def todays_jobs(db: Session, today: str) -> list[dict]:
    """Every order requested for today, with its driver/vehicle if a delivery
    has been scheduled — this is what the home screen shows so the office
    knows every job and every driver allocation for the day at a glance."""
    orders = db.scalars(
        select(models.Order)
        .where(models.Order.requested_date == today, models.Order.status != "Cancelled")
        .order_by(models.Order.order_number)
    ).all()
    jobs = []
    for order in orders:
        delivery = order.deliveries[0] if order.deliveries else None
        summary = ", ".join(f"{i.quantity} {i.unit} {i.description}" for i in order.items) or "—"
        jobs.append({
            "order_number": order.order_number,
            "customer_name": order.customer.display_name,
            "site_address": order.site_address,
            "summary": summary,
            "driver_name": delivery.driver_name if delivery else "",
            "vehicle": delivery.vehicle if delivery else "",
            "status": delivery.status if delivery else order.status,
            "eta_minutes": delivery.eta_minutes if delivery else None,
        })
    return jobs


def record_ping(db: Session, delivery: models.Delivery, latitude: float, longitude: float) -> None:
    db.add(models.LocationPing(delivery_id=delivery.delivery_id, latitude=latitude, longitude=longitude))
    if delivery.status == "Scheduled":
        delivery.status = "En Route"
    db.flush()


EXTRA_WORK_TERMS = (
    "I acknowledge the extra work and/or extra material listed above, which was not on the original order, "
    "and accept it. I agree to Tiger Concrete Ltd's Terms and Conditions, and by signing I agree to make "
    "immediate payment for the extras, priced by Tiger Concrete Ltd."
)


def add_extra_work(db: Session, delivery: models.Delivery, description: str, quantity, unit: str,
                   product_id, added_by: str) -> models.ExtraWork:
    """Driver records extra work. Either a catalogue item (priced from the office price list,
    quantity x default price, never shown to the driver) or free text 'Other' (office prices it)."""
    if delivery.status in ("Delivered", "Cancelled"):
        raise ValueError("This delivery is already closed")
    qty = None
    if quantity not in (None, ""):
        try:
            qty = Decimal(str(quantity))
        except Exception:
            raise ValueError("Quantity must be a number")
        if qty <= 0 or qty > 100000:
            raise ValueError("Quantity is out of range")
    amount = None
    product = db.get(models.Product, int(product_id)) if product_id not in (None, "", 0, "0") else None
    if product_id not in (None, "", 0, "0") and (not product or not product.active):
        raise ValueError("That item isn't available")
    if product:
        description = product.name
        unit = product.sell_unit
        if qty is None:
            qty = Decimal(1)
        amount = (qty * product.default_unit_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    description = (description or "").strip()
    if not description:
        raise ValueError("Pick or describe the extra work")
    if len(description) > 300:
        raise ValueError("Keep the description under 300 characters")
    row = models.ExtraWork(
        delivery_id=delivery.delivery_id, order_id=delivery.order_id, description=description,
        quantity=qty, unit=(unit or "").strip()[:20], product_id=product.product_id if product else None,
        amount=amount, added_by=added_by,
    )
    db.add(row)
    db.flush()
    db.expire(delivery, ["extras"])
    return row


def extra_work_options(db: Session) -> list[models.Product]:
    """Items the driver can tap for extra work — the active products & services list."""
    return list(db.scalars(select(models.Product).where(models.Product.active.is_(True)).order_by(models.Product.name)))


def pending_extra_deliveries(db: Session, delivery: models.Delivery) -> list[dict]:
    """Extra concrete the driver reported delivering (drop quantity went UP) that the customer
    hasn't acknowledged yet. Collapsed per order line: first old quantity -> latest new quantity."""
    rows = list(db.scalars(select(models.OrderAdjustment).where(
        models.OrderAdjustment.delivery_id == delivery.delivery_id,
        models.OrderAdjustment.customer_accepted_at.is_(None),
    ).order_by(models.OrderAdjustment.adjustment_id)))
    lines: dict = {}
    for r in rows:
        lines.setdefault(r.order_item_id, []).append(r)
    out = []
    for group in lines.values():
        first, last = group[0], group[-1]
        if last.new_quantity > first.old_quantity:
            out.append({"description": last.description, "unit": last.unit,
                        "ordered": first.old_quantity, "delivered": last.new_quantity,
                        "extra": last.new_quantity - first.old_quantity})
    return out


def remove_extra_work(db: Session, delivery: models.Delivery, extra_id: int) -> None:
    row = db.get(models.ExtraWork, extra_id)
    if not row or row.delivery_id != delivery.delivery_id:
        raise ValueError("Extra work not found")
    if row.accepted_at or delivery.status == "Delivered":
        raise ValueError("The customer has already accepted this")
    db.delete(row)
    db.flush()
    db.expire(delivery, ["extras"])


def pending_extra_work(delivery: models.Delivery) -> list[models.ExtraWork]:
    return [e for e in delivery.extras if not e.accepted_at]


def open_extra_work(db: Session) -> list[models.ExtraWork]:
    """Accepted by the customer, not yet dealt with by the office."""
    return list(db.scalars(select(models.ExtraWork).where(
        models.ExtraWork.accepted_at.is_not(None), models.ExtraWork.acknowledged_at.is_(None)
    ).order_by(models.ExtraWork.accepted_at.desc())))


def recent_acknowledged_extra_work(db: Session, limit: int = 20) -> list[models.ExtraWork]:
    return list(db.scalars(select(models.ExtraWork).where(models.ExtraWork.acknowledged_at.is_not(None))
                           .order_by(models.ExtraWork.acknowledged_at.desc()).limit(limit)))


def acknowledge_extra_work(db: Session, extra_id: int, by: str) -> None:
    row = db.get(models.ExtraWork, extra_id)
    if row and row.accepted_at and not row.acknowledged_at:
        row.acknowledged_at = datetime.now(timezone.utc)
        row.acknowledged_by = by
        db.flush()


def record_pod(
    db: Session, delivery: models.Delivery, signed_by: str,
    signature_path: str, photo_path: str, latitude: float | None, longitude: float | None,
    accepted_extras: bool = False,
) -> models.Delivery:
    pending = pending_extra_work(delivery)
    pending_drops = pending_extra_deliveries(db, delivery)
    if (pending or pending_drops) and not accepted_extras:
        raise ValueError("The customer must accept the extras before signing")
    now = datetime.now(timezone.utc)
    for adj in db.scalars(select(models.OrderAdjustment).where(
            models.OrderAdjustment.delivery_id == delivery.delivery_id,
            models.OrderAdjustment.customer_accepted_at.is_(None))):
        adj.customer_accepted_at = now
        adj.customer_accepted_by = signed_by
    for extra in pending:
        extra.accepted_at = now
        extra.accepted_by = signed_by
        extra.terms_text = EXTRA_WORK_TERMS
    delivery.pod_signed_by = signed_by
    delivery.pod_signature_path = signature_path
    delivery.pod_photo_path = photo_path
    delivery.pod_signed_at = now
    delivery.pod_latitude = latitude
    delivery.pod_longitude = longitude
    delivery.status = "Delivered"
    db.flush()
    extra_note = ""
    if pending:
        total = sum((e.amount or 0) for e in pending)
        extra_note = f" · EXTRA WORK accepted ({len(pending)} item{'s' if len(pending) != 1 else ''}" + (f", £{total:.2f} ex VAT" if total else ", price to confirm") + ")"
    if pending_drops:
        extra_note += " · extra concrete acknowledged"
    notify_office(db, f"Delivered — {delivery.order.order_number}",
                  f"{delivery.order.customer.display_name} · signed by {signed_by}{extra_note}", "/drop-updates" if (pending or pending_drops) else "/orders")
    return delivery


# --- Google Calendar connection ---------------------------------------------------------------

def get_google_connection(db: Session, user_id: int) -> models.GoogleConnection | None:
    return db.get(models.GoogleConnection, user_id)


def save_google_connection(db: Session, user_id: int, refresh_token: str, email: str) -> None:
    conn = db.get(models.GoogleConnection, user_id)
    if conn:
        conn.refresh_token, conn.email = refresh_token, email
    else:
        db.add(models.GoogleConnection(user_id=user_id, refresh_token=refresh_token, email=email))
    db.flush()


def delete_google_connection(db: Session, user_id: int) -> None:
    conn = db.get(models.GoogleConnection, user_id)
    if conn:
        db.delete(conn)
        db.flush()


# --- office <-> driver messages -------------------------------------------------------------

MAX_MESSAGE_LENGTH = 2000


def send_message(db: Session, driver_user_id: int, body: str, sender_name: str, from_office: bool,
                 order_id: int | None = None) -> models.Message:
    text = (body or "").strip()
    if not text:
        raise ValueError("Type a message first")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise ValueError(f"Messages can be up to {MAX_MESSAGE_LENGTH} characters")
    driver = db.get(models.AppUser, driver_user_id)
    if not driver or driver.role != "Driver" or not driver.active:
        raise ValueError("Driver not found")
    if order_id and not db.get(models.Order, order_id):
        order_id = None
    msg = models.Message(
        driver_user_id=driver_user_id, sender_name=sender_name, from_office=from_office,
        body=text, order_id=order_id,
    )
    db.add(msg)
    db.flush()
    if from_office:
        notify_driver_new_job(db, driver_user_id, f"Message from {sender_name or 'the office'}", text[:140], "/driver/messages")
    else:
        notify_office(db, f"💬 {sender_name or 'Driver'}", text[:140], f"/messages?driver={driver_user_id}")
    return msg


def send_broadcast(db: Session, body: str, sender_name: str) -> list[models.Message]:
    """Office -> every active driver. One copy lands in each driver's own
    thread so each driver has their own read receipt and can reply privately."""
    text = (body or "").strip()
    if not text:
        raise ValueError("Type a message first")
    drivers = list_drivers(db)
    if not drivers:
        raise ValueError("There are no drivers to send to")
    sent = []
    for driver in drivers:
        msg = send_message(db, driver.user_id, text, sender_name, from_office=True)
        msg.is_broadcast = True
        sent.append(msg)
    db.flush()
    return sent


REACTION_EMOJIS = ["👍", "❤️", "😂", "😮", "🙏", "✅"]


def toggle_reaction(db: Session, message_id: int, user_id: int, emoji: str, only_driver_id: int | None = None) -> None:
    """Same emoji again removes your reaction; a different one replaces it.
    `only_driver_id` restricts a driver to reacting inside their own thread."""
    if emoji not in REACTION_EMOJIS:
        raise ValueError("That reaction isn't available")
    msg = db.get(models.Message, message_id)
    if not msg or (only_driver_id is not None and msg.driver_user_id != only_driver_id):
        raise ValueError("Message not found")
    existing = db.scalar(select(models.MessageReaction).where(
        models.MessageReaction.message_id == message_id, models.MessageReaction.reactor_user_id == user_id))
    if existing and existing.emoji == emoji:
        db.delete(existing)
    elif existing:
        existing.emoji = emoji
    else:
        db.add(models.MessageReaction(message_id=message_id, reactor_user_id=user_id, emoji=emoji))
    db.flush()


def reactions_for(db: Session, message_ids: list[int], viewer_id: int) -> dict[int, list[dict]]:
    """message_id -> [{emoji, count, mine}] in a stable order."""
    out: dict[int, dict[str, dict]] = {}
    if not message_ids:
        return {}
    for r in db.scalars(select(models.MessageReaction).where(models.MessageReaction.message_id.in_(message_ids))
                        .order_by(models.MessageReaction.reaction_id)):
        slot = out.setdefault(r.message_id, {}).setdefault(r.emoji, {"emoji": r.emoji, "count": 0, "mine": False})
        slot["count"] += 1
        slot["mine"] = slot["mine"] or r.reactor_user_id == viewer_id
    return {mid: list(v.values()) for mid, v in out.items()}


def get_thread(db: Session, driver_user_id: int, after_id: int = 0, limit: int = 300) -> list[models.Message]:
    rows = list(db.scalars(
        select(models.Message)
        .where(models.Message.driver_user_id == driver_user_id, models.Message.message_id > after_id)
        .order_by(models.Message.message_id.desc()).limit(limit)
    ))
    rows.reverse()
    return rows


def mark_thread_read(db: Session, driver_user_id: int, reader_is_office: bool) -> None:
    """Marks messages written by the OTHER side as read."""
    rows = db.scalars(select(models.Message).where(
        models.Message.driver_user_id == driver_user_id,
        models.Message.from_office.is_(not reader_is_office),
        models.Message.read_at.is_(None),
    ))
    now = datetime.now(timezone.utc)
    for m in rows:
        m.read_at = now
    db.flush()


def unread_for_driver(db: Session, driver_user_id: int) -> int:
    return db.scalar(select(func.count()).select_from(models.Message).where(
        models.Message.driver_user_id == driver_user_id,
        models.Message.from_office.is_(True), models.Message.read_at.is_(None))) or 0


def unread_for_office(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(models.Message).where(
        models.Message.from_office.is_(False), models.Message.read_at.is_(None))) or 0


def unread_by_driver(db: Session) -> dict[int, int]:
    rows = db.execute(
        select(models.Message.driver_user_id, func.count()).where(
            models.Message.from_office.is_(False), models.Message.read_at.is_(None)
        ).group_by(models.Message.driver_user_id)
    ).all()
    return {driver_id: count for driver_id, count in rows}


def office_conversations(db: Session) -> list[dict]:
    """Every active driver with their latest message and unread count —
    drivers with unread messages first, then most recent chat, then name."""
    out = []
    for driver in list_drivers(db):
        last = db.scalar(select(models.Message).where(models.Message.driver_user_id == driver.user_id)
                         .order_by(models.Message.message_id.desc()).limit(1))
        unread = db.scalar(select(func.count()).select_from(models.Message).where(
            models.Message.driver_user_id == driver.user_id,
            models.Message.from_office.is_(False), models.Message.read_at.is_(None))) or 0
        out.append({"driver": driver, "last": last, "unread": unread})
    out.sort(key=lambda c: (-c["unread"], -(c["last"].message_id if c["last"] else 0), c["driver"].full_name))
    return out


def driver_messages_after(db: Session, after_id: int) -> list[models.Message]:
    return list(db.scalars(
        select(models.Message).where(models.Message.message_id > after_id, models.Message.from_office.is_(False))
        .order_by(models.Message.message_id)
    ))


def latest_message_id(db: Session) -> int:
    return db.scalar(select(func.max(models.Message.message_id))) or 0


# --- driver-reported drop quantities ------------------------------------------------------

MAX_DROP_QUANTITY = Decimal("500")  # sanity ceiling — nobody pours 500 m³ off one truck


def sync_invoice_update_to_xero(db: Session, order: models.Order) -> str:
    """Pushes the order's current lines to its existing Xero invoice.
    Returns 'none' (no invoice yet — nothing to amend; it'll be raised at the
    new quantity when the order is completed), 'updated' or 'failed'. Never
    raises, same best-effort rule as the other Xero pushes."""
    if not order.xero_invoice_id:
        return "none"
    try:
        connection = ensure_valid_xero_token(db, XERO_CLIENT_ID, XERO_CLIENT_SECRET)
        if not connection:
            return "failed"
        xero_client.update_invoice_lines(connection.access_token, connection.tenant_id, order.xero_invoice_id, order)
        order.xero_synced_at = datetime.now(timezone.utc)
        db.flush()
        return "updated"
    except Exception:
        return "failed"


def _recalculate_order_totals(order: models.Order) -> None:
    subtotal = money(sum((item.line_total for item in order.items), Decimal("0")))
    tax_total = money(subtotal * Decimal(str(order.tax_rate)) / Decimal("100"))
    order.subtotal = subtotal
    order.tax_total = tax_total
    order.total = subtotal + tax_total


def adjust_delivered_quantities(
    db: Session, delivery: models.Delivery, quantities: dict[int, object], reason: str, adjusted_by: str,
) -> list[models.OrderAdjustment]:
    """The driver says the actual drop differed from the order. Updates the
    order lines + totals (and stock reservations), amends the Xero invoice if
    one exists, and records an OrderAdjustment for the office to act on.
    `quantities` maps order_item_id -> actual quantity delivered; unchanged
    lines are ignored. Only allowed until the delivery is signed off — after
    that the signed POD stands and the office edits the order instead."""
    order = delivery.order
    if delivery.status in ("Delivered", "Cancelled") or order.status == "Cancelled":
        raise ValueError("This delivery is already signed off — ask the office to change the quantity")

    items_by_id = {item.order_item_id: item for item in order.items}
    changes = []
    for raw_id, raw_qty in quantities.items():
        item = items_by_id.get(int(raw_id))
        if not item:
            raise ValueError("That line isn't on this order")
        try:
            new_qty = Decimal(str(raw_qty)).quantize(Decimal("0.001"))
        except Exception:
            raise ValueError("Enter the quantity as a number")
        if new_qty <= 0 or new_qty > MAX_DROP_QUANTITY:
            raise ValueError(f"Quantity must be more than 0 and no more than {MAX_DROP_QUANTITY} {item.unit}")
        if new_qty != Decimal(str(item.quantity)):
            changes.append((item, new_qty))
    if not changes:
        return []

    old_total = Decimal(str(order.total))
    old_quantities = {item.order_item_id: Decimal(str(item.quantity)) for item, _ in changes}
    for item, new_qty in changes:
        item.quantity = new_qty
        item.line_total = money(new_qty * Decimal(str(item.unit_price)))
    db.flush()
    _recalculate_order_totals(order)
    db.flush()
    _rebuild_order_reservations(db, order)
    invoice_status = sync_invoice_update_to_xero(db, order)
    new_total = Decimal(str(order.total))

    adjustments = []
    for item, new_qty in changes:
        # A second edit of the same line before the office has dealt with the
        # first stays ONE row (original -> latest), so they see the net change.
        open_row = db.scalar(select(models.OrderAdjustment).where(
            models.OrderAdjustment.order_id == order.order_id,
            models.OrderAdjustment.order_item_id == item.order_item_id,
            models.OrderAdjustment.acknowledged_at.is_(None),
        ))
        if open_row:
            open_row.new_quantity = new_qty
            open_row.new_order_total = new_total
            open_row.reason = reason.strip() or open_row.reason
            open_row.adjusted_by = adjusted_by
            open_row.invoice_status = invoice_status
            open_row.created_at = datetime.now(timezone.utc)
            if open_row.new_quantity == open_row.old_quantity:
                db.delete(open_row)  # driver put it back to the ordered amount
                continue
            adjustments.append(open_row)
        else:
            row = models.OrderAdjustment(
                order_id=order.order_id, delivery_id=delivery.delivery_id, order_item_id=item.order_item_id,
                description=item.description, unit=item.unit,
                old_quantity=old_quantities[item.order_item_id], new_quantity=new_qty,
                unit_price=item.unit_price, old_order_total=old_total, new_order_total=new_total,
                reason=reason.strip(), adjusted_by=adjusted_by, invoice_status=invoice_status,
            )
            db.add(row)
            adjustments.append(row)
    db.flush()
    if adjustments:
        first = adjustments[0]
        notify_office(
            db, f"Drop updated — {order.order_number}",
            f"{order.customer.display_name}: {float(first.old_quantity):g} → {float(first.new_quantity):g} {first.unit}",
            "/drop-updates",
        )
    return adjustments


def adjustment_difference(adj: models.OrderAdjustment) -> Decimal:
    """Money difference (inc VAT) caused by this adjustment — positive means
    the customer owes extra, negative means a credit/refund is due."""
    return money(Decimal(str(adj.new_order_total)) - Decimal(str(adj.old_order_total)))


def open_adjustments(db: Session) -> list[models.OrderAdjustment]:
    return list(db.scalars(
        select(models.OrderAdjustment)
        .where(models.OrderAdjustment.acknowledged_at.is_(None))
        .order_by(models.OrderAdjustment.created_at.desc())
    ))


def recent_acknowledged_adjustments(db: Session, limit: int = 20) -> list[models.OrderAdjustment]:
    return list(db.scalars(
        select(models.OrderAdjustment)
        .where(models.OrderAdjustment.acknowledged_at.is_not(None))
        .order_by(models.OrderAdjustment.acknowledged_at.desc()).limit(limit)
    ))


def adjustments_since(db: Session, since: datetime) -> list[models.OrderAdjustment]:
    return list(db.scalars(
        select(models.OrderAdjustment)
        .where(models.OrderAdjustment.created_at > since, models.OrderAdjustment.acknowledged_at.is_(None))
        .order_by(models.OrderAdjustment.created_at)
    ))


def acknowledge_adjustment(db: Session, adjustment_id: int, username: str) -> None:
    adj = db.get(models.OrderAdjustment, adjustment_id)
    if adj and adj.acknowledged_at is None:
        adj.acknowledged_at = datetime.now(timezone.utc)
        adj.acknowledged_by = username
        db.flush()


def retry_adjustment_invoice(db: Session, adjustment_id: int) -> str:
    """Re-tries the Xero amend for an adjustment whose first attempt failed."""
    adj = db.get(models.OrderAdjustment, adjustment_id)
    if not adj:
        raise ValueError("Adjustment not found")
    status = sync_invoice_update_to_xero(db, adj.order)
    for other in db.scalars(select(models.OrderAdjustment).where(
        models.OrderAdjustment.order_id == adj.order_id, models.OrderAdjustment.acknowledged_at.is_(None),
    )):
        other.invoice_status = status
    db.flush()
    return status


# --- Xero -----------------------------------------------------------------------------

def get_xero_connection(db: Session) -> models.XeroConnection | None:
    return db.scalar(select(models.XeroConnection).order_by(models.XeroConnection.id.desc()).limit(1))


def save_xero_connection(db: Session, tenant_id: str, tenant_name: str, tokens: dict, connected_by: str) -> models.XeroConnection:
    """Single-tenant app — one Xero organisation connected at a time, so a
    fresh connect replaces whatever was there before."""
    existing = get_xero_connection(db)
    if existing:
        db.delete(existing)
        db.flush()
    connection = models.XeroConnection(
        tenant_id=tenant_id, tenant_name=tenant_name, connected_by=connected_by,
        access_token=tokens["access_token"], refresh_token=tokens["refresh_token"],
        expires_at=tokens["expires_at"],
    )
    db.add(connection)
    db.flush()
    return connection


def update_xero_tokens(db: Session, connection: models.XeroConnection, tokens: dict) -> None:
    connection.access_token = tokens["access_token"]
    connection.refresh_token = tokens["refresh_token"]
    connection.expires_at = tokens["expires_at"]
    db.flush()


def disconnect_xero(db: Session) -> None:
    existing = get_xero_connection(db)
    if existing:
        db.delete(existing)
        db.flush()


def ensure_valid_xero_token(db: Session, client_id: str, client_secret: str) -> models.XeroConnection | None:
    """A connection with a guaranteed-fresh access token, refreshing first
    if it's expired (or close to it). Returns None if not connected at all."""
    connection = get_xero_connection(db)
    if not connection:
        return None
    if xero_client.is_expired(connection.expires_at):
        tokens = xero_client.refresh_tokens(client_id, client_secret, connection.refresh_token)
        update_xero_tokens(db, connection, xero_client.tokens_to_row_fields(tokens))
    return connection


def sync_customer_to_xero(db: Session, customer: models.Customer, client_id: str, client_secret: str) -> None:
    """Best-effort, deliberately swallows errors — a Xero hiccup (or Xero
    simply not being connected) must never stop the office from saving a
    customer. Called right after a customer is created."""
    try:
        connection = ensure_valid_xero_token(db, client_id, client_secret)
        if not connection:
            return
        contact_id = xero_client.find_or_create_contact(connection.access_token, connection.tenant_id, customer)
        customer.xero_contact_id = contact_id
        customer.xero_synced_at = datetime.now(timezone.utc)
        db.flush()
    except Exception:
        pass


def sync_order_to_xero(db: Session, order: models.Order, client_id: str, client_secret: str) -> None:
    """Called when an order becomes Completed. Idempotent (skips if this
    order already has a Xero invoice) and, like the customer push, never
    raises — a failed Xero push doesn't undo marking the order Completed."""
    if order.xero_invoice_id:
        return
    if db.scalar(select(func.count()).select_from(models.Invoice).where(models.Invoice.order_id == order.order_id)):
        return  # invoiced in Tiger One: Xero is keyed by hand for now, so don't raise a duplicate
    try:
        connection = ensure_valid_xero_token(db, client_id, client_secret)
        if not connection:
            return
        customer = order.customer
        if not customer.xero_contact_id:
            customer.xero_contact_id = xero_client.find_or_create_contact(
                connection.access_token, connection.tenant_id, customer,
            )
            customer.xero_synced_at = datetime.now(timezone.utc)
        invoice_id, invoice_number = xero_client.create_invoice(
            connection.access_token, connection.tenant_id, order, customer.xero_contact_id,
        )
        order.xero_invoice_id = invoice_id
        order.xero_invoice_number = invoice_number
        order.xero_synced_at = datetime.now(timezone.utc)
        db.flush()
    except Exception:
        pass


# --- invoicing (Tiger One invoices; Xero keyed by hand for now) ---------------------------------

INVOICE_SETTING_DEFAULTS = {
    "company_name": "Tiger Concrete Ltd",
    "company_address": "[Registered address - edit in Settings]",
    "company_phone": "",
    "company_email": "",
    "company_vat": "GB [VAT number - edit in Settings]",
    "company_number": "[Company number - edit in Settings]",
    "bank_name": "[Bank name]",
    "bank_account_name": "Tiger Concrete Ltd",
    "bank_sort_code": "00-00-00",
    "bank_account_number": "00000000",
    "invoice_prefix": "TC-INV-",
    "next_invoice_number": "1001",
    "credit_prefix": "TC-CN-",
    "next_credit_number": "1",
    "payment_days": "0",
    "invoice_footer": "Payment is due on receipt unless otherwise agreed. Please quote the invoice number as your payment reference.",
}


def invoice_settings(db: Session) -> dict:
    return {k: get_setting(db, k, default) or default for k, default in INVOICE_SETTING_DEFAULTS.items()}


def save_invoice_settings(db: Session, values: dict) -> None:
    for key in INVOICE_SETTING_DEFAULTS:
        if key not in values:
            continue
        value = str(values[key]).strip()
        if key in ("next_invoice_number", "next_credit_number", "payment_days") and not value.isdigit():
            raise ValueError("Numbers only for the next numbers and payment days")
        row = db.get(models.Setting, key)
        if row:
            row.value = value
        else:
            db.add(models.Setting(key=key, value=value))
    db.flush()


def _next_invoice_counter(db: Session, prefix_key: str, counter_key: str) -> str:
    settings = invoice_settings(db)
    number = int(settings[counter_key])
    row = db.get(models.Setting, counter_key)
    if row:
        row.value = str(number + 1)
    else:
        db.add(models.Setting(key=counter_key, value=str(number + 1)))
    db.flush()
    return f"{settings[prefix_key]}{number}"


def _recalc_invoice(invoice: models.Invoice) -> None:
    for line in invoice.lines:
        line.line_total = (Decimal(line.quantity) * Decimal(line.unit_price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    invoice.subtotal = sum((l.line_total for l in invoice.lines), Decimal("0"))
    invoice.tax_total = (invoice.subtotal * Decimal(invoice.tax_rate) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    invoice.total = invoice.subtotal + invoice.tax_total


def live_invoices(order: models.Order) -> list[models.Invoice]:
    return [i for i in order.invoices if i.kind == "Invoice" and i.status != "Credited"]


def uninvoiced_extras(order: models.Order) -> list[models.ExtraWork]:
    out = []
    for delivery in order.deliveries:
        out += [e for e in delivery.extras if e.accepted_at and not e.invoice_id]
    return out


def _new_invoice(db: Session, order: models.Order, kind: str, number: str, by: str) -> models.Invoice:
    import secrets
    settings = invoice_settings(db)
    today = date.today()
    invoice = models.Invoice(
        invoice_number=number, kind=kind, order_id=order.order_id, customer_id=order.customer_id,
        status="Draft", issue_date=today, due_date=today + timedelta(days=int(settings["payment_days"])),
        tax_rate=order.tax_rate, public_token=secrets.token_urlsafe(24), created_by=by,
    )
    db.add(invoice)
    db.flush()
    db.expire(order, ["invoices"])
    return invoice


def create_invoice_for_order(db: Session, order: models.Order, by: str) -> models.Invoice:
    """First invoice for an order: the order's lines (as delivered) plus any accepted extras.
    If a live invoice already exists, this raises an extras-only invoice for whatever extras
    haven't been billed yet."""
    extras = uninvoiced_extras(order)
    existing = live_invoices(order)
    if existing and not extras:
        raise ValueError("Everything on this order is already invoiced")
    invoice = _new_invoice(db, order, "Invoice", _next_invoice_counter(db, "invoice_prefix", "next_invoice_number"), by)
    if not existing:
        for item in order.items:
            db.add(models.InvoiceLine(invoice_id=invoice.invoice_id, description=item.description,
                                      quantity=item.quantity, unit=item.unit, unit_price=item.unit_price))
    for extra in extras:
        qty = extra.quantity if extra.quantity else Decimal(1)
        unit_price = (extra.amount / qty).quantize(Decimal("0.01")) if extra.amount is not None else Decimal(0)
        db.add(models.InvoiceLine(invoice_id=invoice.invoice_id, description="Extra: " + extra.description,
                                  quantity=qty, unit=extra.unit, unit_price=unit_price, extra_id=extra.extra_id))
        extra.invoice_id = invoice.invoice_id
    db.flush()
    db.refresh(invoice)
    _recalc_invoice(invoice)
    db.flush()
    return invoice


def _require_draft(invoice: models.Invoice) -> None:
    if invoice.status != "Draft":
        raise ValueError("Only draft invoices can be edited - use Revise for a sent one")


def save_invoice_line(db: Session, invoice: models.Invoice, line_id: int | None, description: str,
                      quantity, unit: str, unit_price) -> None:
    _require_draft(invoice)
    description = (description or "").strip()
    if not description:
        raise ValueError("Add a description")
    try:
        qty, price = Decimal(str(quantity)), Decimal(str(unit_price))
    except Exception:
        raise ValueError("Quantity and price must be numbers")
    if qty <= 0 or qty > 1000000 or price < 0 or price > 1000000:
        raise ValueError("Quantity or price is out of range")
    line = next((l for l in invoice.lines if l.line_id == line_id), None) if line_id else None
    if line_id and not line:
        raise ValueError("Line not found")
    if not line:
        line = models.InvoiceLine(invoice_id=invoice.invoice_id)
        db.add(line)
    line.description, line.quantity, line.unit, line.unit_price = description, qty, (unit or "").strip()[:20], price
    db.flush()
    db.refresh(invoice)
    _recalc_invoice(invoice)
    db.flush()


def delete_invoice_line(db: Session, invoice: models.Invoice, line_id: int) -> None:
    _require_draft(invoice)
    line = next((l for l in invoice.lines if l.line_id == line_id), None)
    if line:
        if line.extra_id:
            extra = db.get(models.ExtraWork, line.extra_id)
            if extra:
                extra.invoice_id = None   # goes back to "not billed yet"
        db.delete(line)
        db.flush()
        db.refresh(invoice)
        _recalc_invoice(invoice)
        db.flush()


def delete_draft_invoice(db: Session, invoice: models.Invoice) -> None:
    _require_draft(invoice)
    for extra in db.scalars(select(models.ExtraWork).where(models.ExtraWork.invoice_id == invoice.invoice_id)):
        extra.invoice_id = None
    db.delete(invoice)
    db.flush()


def update_invoice_details(db: Session, invoice: models.Invoice, issue_date: str, due_date: str, notes: str) -> None:
    _require_draft(invoice)
    try:
        invoice.issue_date, invoice.due_date = date.fromisoformat(issue_date), date.fromisoformat(due_date)
    except ValueError:
        raise ValueError("Check the dates")
    invoice.notes = (notes or "").strip()[:1000]
    db.flush()


def mark_invoice_sent(db: Session, invoice: models.Invoice, via: str) -> None:
    if invoice.status == "Draft":
        if not invoice.lines or invoice.total <= 0 and invoice.kind == "Invoice":
            raise ValueError("Add priced lines before sending")
        if any(l.unit_price == 0 for l in invoice.lines):
            raise ValueError("A line has no price yet - price it first")
        invoice.status = "Sent"
    if not invoice.sent_at:
        invoice.sent_at = datetime.now(timezone.utc)
    invoice.sent_via = via[:20]
    db.flush()


def mark_invoice_paid(db: Session, invoice: models.Invoice) -> None:
    if invoice.status not in ("Sent", "Paid"):
        raise ValueError("Send the invoice first")
    invoice.status = "Paid"
    invoice.paid_at = invoice.paid_at or datetime.now(timezone.utc)
    db.flush()


def mark_invoice_unpaid(db: Session, invoice: models.Invoice) -> None:
    if invoice.status == "Paid":
        invoice.status, invoice.paid_at = "Sent", None
        db.flush()


def set_invoice_in_xero(db: Session, invoice: models.Invoice, in_xero: bool, ref: str = "") -> None:
    invoice.in_xero = in_xero
    invoice.xero_ref = (ref or "").strip()[:50] if in_xero else ""
    db.flush()


def revise_invoice(db: Session, invoice: models.Invoice, by: str) -> models.Invoice:
    """A sent invoice needs changing: issue a credit note that cancels it and open a fresh draft
    copy to correct and re-send. The original is kept, marked Credited."""
    if invoice.kind != "Invoice" or invoice.status not in ("Sent", "Paid"):
        raise ValueError("Only a sent invoice can be revised")
    credit = _new_invoice(db, invoice.order, "Credit note", _next_invoice_counter(db, "credit_prefix", "next_credit_number"), by)
    credit.credits_invoice_id = invoice.invoice_id
    credit.status, credit.sent_at, credit.sent_via = "Sent", datetime.now(timezone.utc), "auto"
    credit.tax_rate = invoice.tax_rate
    for line in invoice.lines:
        db.add(models.InvoiceLine(invoice_id=credit.invoice_id, description=line.description,
                                  quantity=-line.quantity, unit=line.unit, unit_price=line.unit_price))
    db.flush(); db.refresh(credit); _recalc_invoice(credit)
    fresh = _new_invoice(db, invoice.order, "Invoice", _next_invoice_counter(db, "invoice_prefix", "next_invoice_number"), by)
    fresh.revises_invoice_id = invoice.invoice_id
    for line in invoice.lines:
        db.add(models.InvoiceLine(invoice_id=fresh.invoice_id, description=line.description, quantity=line.quantity,
                                  unit=line.unit, unit_price=line.unit_price, extra_id=line.extra_id))
        if line.extra_id:
            extra = db.get(models.ExtraWork, line.extra_id)
            if extra:
                extra.invoice_id = fresh.invoice_id
    invoice.status = "Credited"
    db.flush(); db.refresh(fresh); _recalc_invoice(fresh)
    db.flush()
    return fresh


def get_invoice(db: Session, invoice_id: int) -> models.Invoice | None:
    return db.get(models.Invoice, invoice_id)


def get_invoice_by_token(db: Session, token: str) -> models.Invoice | None:
    return db.scalar(select(models.Invoice).where(models.Invoice.public_token == token))


def list_invoices(db: Session, status: str = "", not_in_xero: bool = False, search: str = "") -> list[models.Invoice]:
    q = select(models.Invoice).order_by(models.Invoice.invoice_id.desc())
    if status:
        q = q.where(models.Invoice.status == status)
    if not_in_xero:
        q = q.where(models.Invoice.in_xero.is_(False), models.Invoice.status.in_(["Sent", "Paid"]))
    if search:
        like = f"%{search.strip()}%"
        q = q.join(models.Customer, models.Customer.customer_id == models.Invoice.customer_id).where(
            or_(models.Invoice.invoice_number.ilike(like), models.Customer.display_name.ilike(like)))
    return list(db.scalars(q.limit(300)))


def whatsapp_number(customer: models.Customer) -> str:
    """UK mobile -> international digits for wa.me (07123 456789 -> 447123456789)."""
    raw = "".join(ch for ch in (customer.mobile or customer.telephone or "") if ch.isdigit() or ch == "+")
    digits = raw.lstrip("+")
    if raw.startswith("+"):
        return digits
    if digits.startswith("00"):
        return digits[2:]
    if digits.startswith("0"):
        return "44" + digits[1:]
    return digits


# --- sales reports ----------------------------------------------------------------------

def sales_report(db: Session, date_from: str, date_to: str) -> dict:
    """Completed orders (i.e. actually delivered) with a requested_date in
    [date_from, date_to] inclusive — both as 'YYYY-MM-DD' strings, matching
    how requested_date is stored. This is what the office's date-range
    report button and its CSV export both run off."""
    orders = list(db.scalars(
        select(models.Order)
        .where(
            models.Order.status == "Completed",
            models.Order.requested_date >= date_from,
            models.Order.requested_date <= date_to,
        )
        .order_by(models.Order.requested_date, models.Order.order_number)
    ))
    subtotal = sum((o.subtotal for o in orders), Decimal("0"))
    tax_total = sum((o.tax_total for o in orders), Decimal("0"))
    total = sum((o.total for o in orders), Decimal("0"))
    return {
        "date_from": date_from, "date_to": date_to, "order_count": len(orders),
        "subtotal": subtotal, "tax_total": tax_total, "total": total,
        "orders": orders,
    }


# --- vehicle checks (daily walkaround, DVSA-style) --------------------------------------

# The standard DVSA HGV daily walkaround checklist, condensed to what
# applies to a rigid mixer truck (no trailer-coupling items). Grouped the
# same way the official guidance groups them: inside the cab, then outside.
# Stored by key in items_json — add/remove/reorder here any time without a
# database migration.
WALKAROUND_CHECKLIST = [
    {"group": "Inside the cab", "checks": [
        ("front_view", "Front view — mirrors, cameras and glass clear and undamaged"),
        ("wipers_washers", "Windscreen wipers and washers working"),
        ("dash_warning_lights", "Dashboard warning lights and gauges working correctly"),
        ("steering", "Steering — no excessive play, doesn't jam"),
        ("horn", "Horn works and is accessible"),
        ("brakes_air", "Brakes and air build-up — no leaks, warning system works"),
        ("seatbelts", "Seatbelts — no cuts or damage, secure and retract properly"),
        ("cab_doors_steps", "Cab, doors and steps secure and safe to use"),
    ]},
    {"group": "Outside the vehicle", "checks": [
        ("lights_indicators", "Lights and indicators all working, lenses clean and correct colour"),
        ("fuel_oil_leaks", "No fuel or oil leaks underneath the vehicle"),
        ("body_wings", "Body, wings and panels secure"),
        ("battery", "Battery secure, good condition, not leaking"),
        ("adblue", "AdBlue / diesel exhaust fluid topped up"),
        ("exhaust_smoke", "No excessive engine exhaust smoke"),
        ("tyres_wheels", "Tyres and wheels — tread, pressure, no damage, all nuts tight"),
        ("number_plate", "Number plate clean, undamaged and correctly displayed"),
        ("reflectors_markings", "Reflectors and markings present, clean and secure"),
    ]},
    {"group": "Concrete equipment", "checks": [
        ("mixer_drum", "Mixer drum / chute condition and operation"),
        ("water_tank", "Water tank / hopper — no leaks, adequate level"),
        ("load_security", "Load and equipment secure"),
    ]},
]


def get_todays_vehicle_check(db: Session, driver_user_id: int, vehicle_id: int) -> models.VehicleCheck | None:
    today = datetime.now(timezone.utc).date()
    return db.scalar(
        select(models.VehicleCheck).where(
            models.VehicleCheck.driver_user_id == driver_user_id,
            models.VehicleCheck.vehicle_id == vehicle_id,
            models.VehicleCheck.check_date == today,
        )
    )


def driver_has_checked_in_today(db: Session, driver_user_id: int) -> bool:
    """Used for the dashboard reminder banner — true if this driver has
    submitted a walkaround check for ANY vehicle today."""
    today = datetime.now(timezone.utc).date()
    return db.scalar(
        select(func.count()).select_from(models.VehicleCheck).where(
            models.VehicleCheck.driver_user_id == driver_user_id,
            models.VehicleCheck.check_date == today,
        )
    ) > 0


def save_vehicle_check(
    db: Session, driver_user_id: int, vehicle_id: int, items: dict,
    defect_notes: str, signed_by: str, signature_path: str,
) -> models.VehicleCheck:
    import json
    has_defects = any(v == "defect" for v in items.values())
    check = models.VehicleCheck(
        driver_user_id=driver_user_id, vehicle_id=vehicle_id,
        check_date=datetime.now(timezone.utc).date(), items_json=json.dumps(items),
        has_defects=has_defects, defect_notes=defect_notes.strip(),
        signed_by=signed_by.strip(), signature_path=signature_path,
    )
    db.add(check)
    db.flush()
    return check


def list_vehicle_checks(db: Session, limit: int = 50) -> list[models.VehicleCheck]:
    return list(db.scalars(
        select(models.VehicleCheck).order_by(models.VehicleCheck.submitted_at.desc()).limit(limit)
    ))


# --- office notifications (delivery completed toast) ------------------------------------

def deliveries_completed_since(db: Session, since: datetime) -> list[models.Delivery]:
    return list(db.scalars(
        select(models.Delivery)
        .where(models.Delivery.status == "Delivered", models.Delivery.pod_signed_at > since)
        .order_by(models.Delivery.pod_signed_at)
    ))


# --- Traccar (live truck tracking) --------------------------------------------------------

def sync_driver_positions(db: Session, base_url: str, username: str, password: str) -> int:
    """Pulls current positions from Traccar and updates every driver whose
    traccar_device_id (the identifier typed into Traccar Client on their
    tablet) matches a registered Traccar device. Returns how many drivers
    were updated. Best-effort — never raises: a Traccar hiccup (or it simply
    not being configured yet) must never break anything else in the app."""
    try:
        devices = traccar_client.get_devices(base_url, username, password)
        positions = traccar_client.get_positions(base_url, username, password)
    except Exception:
        return 0

    # Positions are keyed by Traccar's own internal device id, not the
    # human-friendly identifier typed into Traccar Client on the tablet —
    # the devices list is what bridges the two.
    unique_id_by_internal_id = {d["id"]: d.get("uniqueId") for d in devices}
    position_by_unique_id = {}
    for pos in positions:
        unique_id = unique_id_by_internal_id.get(pos.get("deviceId"))
        if unique_id:
            position_by_unique_id[unique_id] = pos

    drivers = list(db.scalars(select(models.AppUser).where(
        models.AppUser.role == "Driver", models.AppUser.active.is_(True), models.AppUser.traccar_device_id.isnot(None))))
    updated = 0
    for driver in drivers:
        pos = position_by_unique_id.get(driver.traccar_device_id)
        if not pos:
            continue
        driver.last_latitude = pos.get("latitude")
        driver.last_longitude = pos.get("longitude")
        fix_time = pos.get("fixTime")
        try:
            driver.last_position_at = datetime.fromisoformat(fix_time.replace("Z", "+00:00")) if fix_time else datetime.now(timezone.utc)
        except ValueError:
            driver.last_position_at = datetime.now(timezone.utc)
        updated += 1
    db.flush()
    return updated


def driver_current_delivery(db: Session, driver_user_id: int) -> models.Delivery | None:
    """What a driver is doing right now for the map: the delivery they're En Route on,
    otherwise their next scheduled one today."""
    en_route = db.scalar(select(models.Delivery).where(
        models.Delivery.driver_user_id == driver_user_id, models.Delivery.status == "En Route"))
    if en_route:
        return en_route
    return db.scalar(select(models.Delivery).where(
        models.Delivery.driver_user_id == driver_user_id, models.Delivery.status == "Scheduled",
        models.Delivery.scheduled_date == date.today()).order_by(models.Delivery.start_minutes, models.Delivery.delivery_id))


# --- driver hours: clock points + time entries -------------------------------------------

ACTIVITY_TYPES = ("On Shift", "Driving", "Yard Work", "Break", "Other")


def create_clock_point(db: Session, name: str) -> models.ClockPoint:
    point = models.ClockPoint(name=name.strip(), token=new_access_token())
    db.add(point)
    db.flush()
    return point


def list_clock_points(db: Session) -> list[models.ClockPoint]:
    return list(db.scalars(
        select(models.ClockPoint).where(models.ClockPoint.active.is_(True)).order_by(models.ClockPoint.name)
    ))


def get_clock_point_by_token(db: Session, token: str) -> models.ClockPoint | None:
    return db.scalar(select(models.ClockPoint).where(models.ClockPoint.token == token))


def deactivate_clock_point(db: Session, clock_point_id: int) -> None:
    point = db.get(models.ClockPoint, clock_point_id)
    if point:
        point.active = False
        db.flush()


def get_active_time_entry(db: Session, driver_user_id: int) -> models.TimeEntry | None:
    return db.scalar(
        select(models.TimeEntry)
        .where(models.TimeEntry.driver_user_id == driver_user_id, models.TimeEntry.ended_at.is_(None))
    )


def start_activity(
    db: Session, driver_user_id: int, activity_type: str,
    clock_point_id: int | None = None, vehicle_id: int | None = None, source: str = "qr_scan",
) -> models.TimeEntry:
    """Closes whatever the driver was doing before (if anything) and opens
    a new entry — a driver is only ever doing one thing at a time, so
    switching activity is just starting the next one."""
    if activity_type not in ACTIVITY_TYPES:
        raise ValueError("Invalid activity type")
    clock_out(db, driver_user_id)  # closes any currently-open entry first
    entry = models.TimeEntry(
        driver_user_id=driver_user_id, activity_type=activity_type,
        clock_point_id=clock_point_id, vehicle_id=vehicle_id, source=source,
    )
    db.add(entry)
    db.flush()
    return entry


def clock_out(db: Session, driver_user_id: int) -> models.TimeEntry | None:
    """Ends whatever the driver's currently clocked into, with nothing new
    started. Harmless no-op if nothing was open."""
    active = get_active_time_entry(db, driver_user_id)
    if active:
        active.ended_at = datetime.now(timezone.utc)
        db.flush()
    return active


# --- the PIN kiosk (scan the QR at base, tap your name, enter your PIN) ----------------------------------------------------

KIOSK_MAX_ATTEMPTS = 5
KIOSK_LOCK_SECONDS = 60
_kiosk_failures: dict[int, tuple[int, float]] = {}  # driver_id -> (wrong PINs in a row, locked until)


def verify_kiosk_pin(db: Session, driver_user_id: int, pin: str) -> models.AppUser:
    """Checks a driver's PIN on the shared base tablet. A 4-digit PIN is
    guessable, so 5 wrong tries in a row lock that driver out for a minute.
    Raises ValueError (unknown driver) or PermissionError (wrong PIN / locked)."""
    import time
    driver = db.get(models.AppUser, driver_user_id)
    if not driver or driver.role != "Driver" or not driver.active:
        raise ValueError("Unknown driver")
    failures, locked_until = _kiosk_failures.get(driver_user_id, (0, 0.0))
    now = time.monotonic()
    if locked_until > now:
        raise PermissionError(f"Too many wrong PINs — try again in {int(locked_until - now) + 1} seconds")
    if not verify_password(pin or "", driver.password_hash):
        failures += 1
        if failures >= KIOSK_MAX_ATTEMPTS:
            _kiosk_failures[driver_user_id] = (0, now + KIOSK_LOCK_SECONDS)
            raise PermissionError(f"Too many wrong PINs — try again in {KIOSK_LOCK_SECONDS} seconds")
        _kiosk_failures[driver_user_id] = (failures, 0.0)
        raise PermissionError("Wrong PIN — try again")
    _kiosk_failures.pop(driver_user_id, None)
    return driver


def driver_kiosk_states(db: Session) -> dict:
    """{driver_id: 'out' | 'on_shift'} for the clocking page's name grid."""
    return {d.user_id: ("on_shift" if get_active_time_entry(db, d.user_id) else "out") for d in list_drivers(db)}


def add_manual_time_entry(
    db: Session, driver_user_id: int, entry_date, clock_in_time, clock_out_time, added_by: str,
) -> models.TimeEntry:
    """Office correction for a driver who forgot to clock in and/or out —
    same 'one clean record per day' principle as holidays and tachograph
    entries. Replaces any existing entries for that date first (whether a
    partial forgotten scan or a previous correction), so this becomes the
    single authoritative record for the day rather than double-counting
    alongside whatever was already there."""
    start = datetime.combine(entry_date, clock_in_time, tzinfo=timezone.utc)
    end = datetime.combine(entry_date, clock_out_time, tzinfo=timezone.utc)
    if end <= start:
        raise ValueError("Clock-out must be after clock-in")

    day_start = datetime.combine(entry_date, dt_time.min, tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)
    existing = list(db.scalars(
        select(models.TimeEntry).where(
            models.TimeEntry.driver_user_id == driver_user_id,
            models.TimeEntry.started_at >= day_start, models.TimeEntry.started_at < day_end,
        )
    ))
    for e in existing:
        db.delete(e)
    db.flush()

    entry = models.TimeEntry(
        driver_user_id=driver_user_id, activity_type="On Shift", source="manual_office",
        added_by=added_by, started_at=start, ended_at=end,
    )
    db.add(entry)
    db.flush()
    return entry


def delete_time_entry(db: Session, entry_id: int) -> None:
    entry = db.get(models.TimeEntry, entry_id)
    if entry:
        db.delete(entry)
        db.flush()


def time_entries_for_driver(db: Session, driver_user_id: int, date_from: str, date_to: str) -> list[models.TimeEntry]:
    """date_from/date_to are 'YYYY-MM-DD' strings, inclusive, compared
    against when each entry started."""
    start = datetime.fromisoformat(date_from)
    end = datetime.fromisoformat(date_to) + timedelta(days=1)
    return list(db.scalars(
        select(models.TimeEntry)
        .where(models.TimeEntry.driver_user_id == driver_user_id,
               models.TimeEntry.started_at >= start, models.TimeEntry.started_at < end)
        .order_by(models.TimeEntry.started_at)
    ))


def hours_summary(entries: list[models.TimeEntry]) -> dict:
    """Raw totals only, by activity type — deliberately no compliance
    threshold checking here (see the module docstring in models.py):
    which specific hour limits legally apply depends on vehicle type and
    exemptions that need confirming, not something to hard-code blind."""
    totals = {activity: timedelta() for activity in ACTIVITY_TYPES}
    now = datetime.now(timezone.utc)
    for entry in entries:
        started = entry.started_at if entry.started_at.tzinfo else entry.started_at.replace(tzinfo=timezone.utc)
        ended = entry.ended_at
        if ended and not ended.tzinfo:
            ended = ended.replace(tzinfo=timezone.utc)
        duration = (ended or now) - started
        totals[entry.activity_type] = totals.get(entry.activity_type, timedelta()) + duration
    return {activity: round(td.total_seconds() / 3600, 2) for activity, td in totals.items()}


def list_all_drivers_time_status(db: Session) -> list[dict]:
    """Office overview — every driver and what they're currently clocked
    into (or not), for a quick 'who's doing what right now' view."""
    drivers = list_drivers(db)
    result = []
    for driver in drivers:
        active = get_active_time_entry(db, driver.user_id)
        result.append({
            "driver": driver, "active_entry": active,
            "since": active.started_at if active else None,
        })
    return result


# --- tachograph records (office-verified driving hours) --------------------------------

def save_tachograph_record(
    db: Session, driver_user_id: int, record_date, driving_hours, entered_by: str,
    vehicle_id: int | None = None, notes: str = "", source_reference: str = "",
) -> models.TachographRecord:
    """One record per driver per day — re-entering the same date updates
    it in place (e.g. a correction after re-checking the chart) rather
    than creating a duplicate."""
    existing = db.scalar(
        select(models.TachographRecord).where(
            models.TachographRecord.driver_user_id == driver_user_id,
            models.TachographRecord.record_date == record_date,
        )
    )
    if existing:
        existing.driving_hours = driving_hours
        existing.vehicle_id = vehicle_id
        existing.notes = notes.strip()
        existing.source_reference = source_reference.strip()
        existing.entered_by = entered_by
        db.flush()
        return existing
    record = models.TachographRecord(
        driver_user_id=driver_user_id, vehicle_id=vehicle_id, record_date=record_date,
        driving_hours=driving_hours, notes=notes.strip(), source_reference=source_reference.strip(),
        entered_by=entered_by,
    )
    db.add(record)
    db.flush()
    return record


def tachograph_records_for_driver(db: Session, driver_user_id: int, date_from: str, date_to: str) -> list[models.TachographRecord]:
    start = datetime.fromisoformat(date_from).date()
    end = datetime.fromisoformat(date_to).date()
    return list(db.scalars(
        select(models.TachographRecord)
        .where(models.TachographRecord.driver_user_id == driver_user_id,
               models.TachographRecord.record_date >= start, models.TachographRecord.record_date <= end)
        .order_by(models.TachographRecord.record_date)
    ))


def delete_tachograph_record(db: Session, record_id: int) -> None:
    record = db.get(models.TachographRecord, record_id)
    if record:
        db.delete(record)
        db.flush()


# --- holidays -----------------------------------------------------------------------------

def add_holiday(db: Session, driver_user_id: int, holiday_date, added_by: str, notes: str = "") -> models.HolidayRecord:
    """Idempotent — marking the same driver+date twice just returns the
    existing record rather than erroring or duplicating."""
    existing = db.scalar(
        select(models.HolidayRecord).where(
            models.HolidayRecord.driver_user_id == driver_user_id,
            models.HolidayRecord.holiday_date == holiday_date,
        )
    )
    if existing:
        return existing
    record = models.HolidayRecord(
        driver_user_id=driver_user_id, holiday_date=holiday_date, added_by=added_by, notes=notes.strip(),
    )
    db.add(record)
    db.flush()
    return record


def remove_holiday(db: Session, holiday_id: int) -> None:
    record = db.get(models.HolidayRecord, holiday_id)
    if record:
        db.delete(record)
        db.flush()


def holidays_for_driver(db: Session, driver_user_id: int, date_from: str, date_to: str) -> list[models.HolidayRecord]:
    start = datetime.fromisoformat(date_from).date()
    end = datetime.fromisoformat(date_to).date()
    return list(db.scalars(
        select(models.HolidayRecord)
        .where(models.HolidayRecord.driver_user_id == driver_user_id,
               models.HolidayRecord.holiday_date >= start, models.HolidayRecord.holiday_date <= end)
        .order_by(models.HolidayRecord.holiday_date)
    ))


# --- unified daily timesheet (shifts + driving hours + holidays, one row per day) -------

def daily_timesheet(db: Session, driver_user_id: int, date_from: str, date_to: str) -> list[dict]:
    """One row per calendar day in the range — merges clock in/out,
    tachograph driving hours, and holiday status into a single view.
    Both the timesheets page and the printable PDF are built from this,
    so they can never show different numbers from each other.

    A holiday day always shows zero hours worked and zero driving hours,
    regardless of any shift or tacho data that happens to exist for that
    date — this is the actual fix for the 'faking 8 hours' problem: a
    holiday is a distinct state, not a shift with invented numbers."""
    start = datetime.fromisoformat(date_from).date()
    end = datetime.fromisoformat(date_to).date()
    entries = time_entries_for_driver(db, driver_user_id, date_from, date_to)
    tacho_records = tachograph_records_for_driver(db, driver_user_id, date_from, date_to)
    holidays = holidays_for_driver(db, driver_user_id, date_from, date_to)

    entries_by_date: dict = {}
    for e in entries:
        started = e.started_at if e.started_at.tzinfo else e.started_at.replace(tzinfo=timezone.utc)
        entries_by_date.setdefault(started.date(), []).append(e)
    tacho_by_date = {r.record_date: r for r in tacho_records}
    holiday_dates = {h.holiday_date for h in holidays}

    days = []
    current = start
    while current <= end:
        is_holiday = current in holiday_dates
        day_entries = entries_by_date.get(current, [])
        clock_in = clock_out = None
        hours_worked = 0.0
        entry_id = None
        is_manual = False
        if day_entries and not is_holiday:
            day_entries_sorted = sorted(day_entries, key=lambda e: e.started_at)
            clock_in = day_entries_sorted[0].started_at
            with_end = [e for e in day_entries_sorted if e.ended_at]
            clock_out = with_end[-1].ended_at if with_end else None
            hours_worked = hours_summary(day_entries).get("On Shift", 0)
            if len(day_entries_sorted) == 1:
                entry_id = day_entries_sorted[0].entry_id
                is_manual = day_entries_sorted[0].source == "manual_office"
        tacho = tacho_by_date.get(current)
        driving_hours = 0.0 if is_holiday else (float(tacho.driving_hours) if tacho else 0.0)
        days.append({
            "date": current, "is_holiday": is_holiday, "clock_in": clock_in, "clock_out": clock_out,
            "hours_worked": hours_worked, "driving_hours": driving_hours, "entry_id": entry_id, "is_manual": is_manual,
            "worked": bool(day_entries) and not is_holiday,
        })
        current += timedelta(days=1)
    return days


def daily_timesheet_totals(days: list[dict]) -> dict:
    return {
        "total_hours_worked": round(sum(d["hours_worked"] for d in days), 2),
        "total_driving_hours": round(sum(d["driving_hours"] for d in days), 2),
        "holiday_days": sum(1 for d in days if d["is_holiday"]),
    }

