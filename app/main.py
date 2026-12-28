from __future__ import annotations

import hmac
import os
import asyncio
import json
import io
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Optional

import requests
from fastapi import BackgroundTasks, Body, Depends, FastAPI, Form, HTTPException, Request, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, FileResponse, Response
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeSerializer
from pydantic import BaseModel
from sqlalchemy.orm import Session

from . import backup, crud, models
from . import invoice_pdf, pod_pdf, xero_client, report_pdf, quote_pdf, timesheet_pdf
from . import tz
from . import push_client
from . import google_client
from .database import engine, get_session, init_db

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", BASE_DIR.parent / "uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
LOGO_PATH = BASE_DIR / "branding" / "tiger_concrete_logo.jpg"
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-change-me")
signer = URLSafeSerializer(SECRET_KEY, salt="tiger-one-session")
XERO_CLIENT_ID = os.environ.get("XERO_CLIENT_ID", "")
XERO_CLIENT_SECRET = os.environ.get("XERO_CLIENT_SECRET", "")
XERO_REDIRECT_URI = os.environ.get("XERO_REDIRECT_URI", "http://127.0.0.1:8000/xero/callback")
TRACCAR_URL = os.environ.get("TRACCAR_URL", "")
TRACCAR_USERNAME = os.environ.get("TRACCAR_USERNAME", "")
TRACCAR_PASSWORD = os.environ.get("TRACCAR_PASSWORD", "")

app = FastAPI(title="Tiger One")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["uk_time"] = tz.uk_time_str
# Phased roll-out: the driver-app daily vehicle check is switched off for the
# first live testing. Set VEHICLE_CHECKS_ENABLED=1 in Render to bring it back.
VEHICLE_CHECKS_ENABLED = os.environ.get("VEHICLE_CHECKS_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
templates.env.globals["vehicle_checks_enabled"] = VEHICLE_CHECKS_ENABLED
templates.env.globals["vapid_public_key"] = push_client.VAPID_PUBLIC_KEY if push_client.is_configured() else ""
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.on_event("startup")
def on_startup():
    init_db()
    with get_session() as db:
        crud.ensure_admin_user(db)
    if TRACCAR_URL and TRACCAR_USERNAME and TRACCAR_PASSWORD:
        asyncio.create_task(_traccar_poll_loop())


async def _traccar_poll_loop():
    """Pulls positions from Traccar every 30s and updates the matching
    vehicles, then recomputes ETAs for active deliveries from those fresh
    positions — same cycle, so ETA calculation never happens on a
    dashboard page load. Runs for the lifetime of the app; only starts at
    all if TRACCAR_URL/USERNAME/PASSWORD are set, so it's a complete
    no-op — not even a background task — until Traccar's configured."""
    while True:
        try:
            def _sync():
                with get_session() as db:
                    crud.sync_driver_positions(db, TRACCAR_URL, TRACCAR_USERNAME, TRACCAR_PASSWORD)
                    crud.refresh_etas_for_active_deliveries(db)
            await asyncio.to_thread(_sync)
        except Exception:
            pass  # never let a bad poll cycle kill the loop
        await asyncio.sleep(30)


def db_dependency():
    with get_session() as db:
        yield db


def current_user(request: Request, db: Session = Depends(db_dependency)) -> models.AppUser:
    cookie = request.cookies.get("session")
    if not cookie:
        raise HTTPException(status_code=401, detail="Not signed in")
    try:
        data = signer.loads(cookie)
    except BadSignature:
        raise HTTPException(status_code=401, detail="Invalid session")
    user = db.get(models.AppUser, data.get("user_id"))
    if not user or not user.active:
        raise HTTPException(status_code=401, detail="Not signed in")
    return user


def get_user_or_none(request: Request, db: Session) -> models.AppUser | None:
    """Same check as current_user, but for page routes that want to redirect
    to /login instead of returning a JSON 401."""
    cookie = request.cookies.get("session")
    if not cookie:
        return None
    try:
        data = signer.loads(cookie)
    except BadSignature:
        return None
    user = db.get(models.AppUser, data.get("user_id"))
    return user if (user and user.active) else None


def products_json(db: Session) -> str:
    import json
    products = db.query(models.Product).filter(models.Product.active.is_(True)).all()
    return json.dumps([
        {"product_id": p.product_id, "name": p.name, "default_unit_price": float(p.default_unit_price),
         "sell_unit": p.sell_unit} for p in products
    ])


def materials_json(db: Session) -> str:
    import json
    materials = db.query(models.Material).filter(models.Material.active.is_(True)).all()
    return json.dumps([
        {"material_id": m.material_id, "name": m.name, "unit": m.unit} for m in materials
    ])


# --- auth ---------------------------------------------------------------------------

class LoginPayload(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def login(payload: LoginPayload, db: Session = Depends(db_dependency)):
    user = crud.authenticate(db, payload.username, payload.password)
    if not user:
        raise HTTPException(status_code=401, detail="Incorrect username or password")
    token = signer.dumps({"user_id": user.user_id})
    response = JSONResponse({"user": user.full_name, "role": user.role})
    response.set_cookie("session", token, httponly=True, samesite="lax")
    return response


@app.post("/api/logout")
def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie("session")
    return response


# --- customers ------------------------------------------------------------------------

@app.get("/api/customers")
def list_customers(db: Session = Depends(db_dependency), user=Depends(current_user)):
    customers = db.query(models.Customer).filter(models.Customer.active.is_(True)).all()
    return [{"customer_id": c.customer_id, "display_name": c.display_name,
             "customer_type": c.customer_type} for c in customers]


@app.post("/api/customers")
def create_customer(values: dict, db: Session = Depends(db_dependency), user=Depends(current_user)):
    customer = crud.save_customer(db, values)
    return {"customer_id": customer.customer_id}


# --- materials -------------------------------------------------------------------------

@app.get("/api/materials")
def list_materials(db: Session = Depends(db_dependency), user=Depends(current_user)):
    return crud.material_balances(db)


@app.post("/api/materials/{material_id}/receive")
def receive_stock(material_id: int, quantity: float, db: Session = Depends(db_dependency), user=Depends(current_user)):
    crud.receive_stock(db, material_id, quantity)
    return {"ok": True}


# --- quotes ----------------------------------------------------------------------------

@app.post("/api/quotes")
def create_quote(payload: dict, db: Session = Depends(db_dependency), user=Depends(current_user)):
    quote = crud.save_quote(db, payload["header"], payload["items"], user.full_name)
    return {"quote_id": quote.quote_id, "quote_number": quote.quote_number, "total": str(quote.total)}


@app.post("/api/quotes/{quote_id}/status")
def update_quote_status(quote_id: int, status: str, db: Session = Depends(db_dependency), user=Depends(current_user)):
    quote = crud.set_quote_status(db, quote_id, status)
    return {"quote_id": quote.quote_id, "status": quote.status}


@app.get("/api/quotes/{quote_id}")
def get_quote(quote_id: int, db: Session = Depends(db_dependency), user=Depends(current_user)):
    return crud.quote_payload(db, quote_id)


@app.post("/api/quotes/{quote_id}/allocate-stock")
def set_quote_allocate_stock(quote_id: int, allocate: bool, db: Session = Depends(db_dependency), user=Depends(current_user)):
    """The 'allocate stock: yes/no' failsafe toggle for an Accepted quote."""
    quote = crud.set_quote_allocate_stock(db, quote_id, allocate)
    return {"quote_id": quote.quote_id, "allocate_stock": quote.allocate_stock}


# --- orders + deliveries ----------------------------------------------------------------

@app.post("/api/orders")
def create_order(payload: dict, db: Session = Depends(db_dependency), user=Depends(current_user)):
    order = crud.save_order(db, payload["header"], payload["items"], user.full_name)
    return {"order_id": order.order_id, "order_number": order.order_number, "total": str(order.total)}


@app.post("/api/orders/{order_id}/status")
def update_order_status(order_id: int, status: str, db: Session = Depends(db_dependency), user=Depends(current_user)):
    order = crud.set_order_status(db, order_id, status)
    return {"order_id": order.order_id, "status": order.status}


@app.post("/api/orders/{order_id}/allocate-stock")
def set_order_allocate_stock(order_id: int, allocate: bool, db: Session = Depends(db_dependency), user=Depends(current_user)):
    """The 'allocate stock: yes/no' failsafe toggle for a Confirmed order."""
    order = crud.set_order_allocate_stock(db, order_id, allocate)
    return {"order_id": order.order_id, "allocate_stock": order.allocate_stock}


@app.post("/api/orders/{order_id}/deliveries")
def schedule_delivery(order_id: int, driver_name: str, vehicle: str,
                       db: Session = Depends(db_dependency), user=Depends(current_user)):
    delivery = crud.create_delivery(db, order_id, driver_name=driver_name, vehicle=vehicle)
    return {"delivery_id": delivery.delivery_id, "driver_link": f"/d/{delivery.access_token}"}


@app.get("/api/dashboard")
def dashboard(db: Session = Depends(db_dependency), user=Depends(current_user)):
    return crud.database_summary(db)


# --- Web UI (office screens) ------------------------------------------------------------

@app.get("/sw.js")
def service_worker():
    """Served from the root (not /static/) so its scope covers /driver/*
    — a service worker can only control pages under the path it's served
    from. This is what makes 'Add to Home Screen' produce a real
    standalone app on Android instead of just a bookmark shortcut."""
    sw_path = BASE_DIR / "static" / "sw.js"
    return Response(content=sw_path.read_text(), media_type="application/javascript")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(db_dependency)):
    if get_user_or_none(request, db):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"user": None})


@app.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...),
                  db: Session = Depends(db_dependency)):
    user = crud.authenticate(db, username, password)
    if not user:
        return templates.TemplateResponse(request, "login.html", {
            "user": None, "error": "Incorrect username or password",
        }, status_code=401)
    token = signer.dumps({"user_id": user.user_id})
    response = RedirectResponse("/driver" if user.role == "Driver" else "/", status_code=303)
    response.set_cookie("session", token, httponly=True, samesite="lax")
    return response


@app.post("/web-logout")
def web_logout(request: Request, db: Session = Depends(db_dependency)):
    user = get_user_or_none(request, db)
    destination = "/driver/login" if (user and user.role == "Driver") else "/login"
    response = RedirectResponse(destination, status_code=303)
    response.delete_cookie("session")
    return response


def require_office_user(request: Request, db: Session):
    """Office pages: signed-in AND not a Driver account (drivers get their own
    dashboard). Returns the user, or a RedirectResponse to send back instead."""
    user = get_user_or_none(request, db)
    if not user:
        return RedirectResponse("/login", status_code=303)
    if user.role == "Driver":
        return RedirectResponse("/driver", status_code=303)
    return user


def require_admin_user(request: Request, db: Session):
    """Admin-only actions — staff management and deleting quotes/orders.
    Returns the user, or a RedirectResponse to send back instead."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    if user.role != "Admin":
        return RedirectResponse("/", status_code=303)
    return user


@app.get("/", response_class=HTMLResponse)
def dashboard_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    today = datetime.now().strftime("%Y-%m-%d")
    return templates.TemplateResponse(request, "dashboard.html", {
        "user": user, "active": "dashboard", "summary": crud.database_summary(db),
        "jobs_today": crud.todays_jobs(db, today),
        "today_label": datetime.now().strftime("%A %d %B %Y"),
        "calendar_embed": crud.calendar_embed_url(db),
        "google_configured": google_client.is_configured(),
        "google_connected": crud.get_google_connection(db, user.user_id) is not None,
        "calendar_flash": request.query_params.get("calendar", ""),
    })


# --- Google Calendar on the Home screen -------------------------------------------------

def _google_redirect_uri(request: Request) -> str:
    configured = os.environ.get("GOOGLE_REDIRECT_URI", "").strip()
    if configured:
        return configured
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://") and not any(h in base for h in ("localhost", "127.0.0.1")):
        base = "https://" + base[len("http://"):]
    return base + "/google/callback"


@app.get("/google/connect")
def google_connect(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    if not google_client.is_configured():
        return RedirectResponse("/?calendar=not_configured", status_code=303)
    state = URLSafeSerializer(SECRET_KEY, salt="google-oauth-state").dumps({"u": user.user_id})
    return RedirectResponse(google_client.auth_url(state, _google_redirect_uri(request)), status_code=303)


@app.get("/google/callback")
def google_callback(request: Request, code: str = "", state: str = "", error: str = "",
                    db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        data = URLSafeSerializer(SECRET_KEY, salt="google-oauth-state").loads(state)
        if data.get("u") != user.user_id:
            raise BadSignature("wrong user")
    except BadSignature:
        return RedirectResponse("/?calendar=failed", status_code=303)
    if error or not code:
        return RedirectResponse("/?calendar=denied", status_code=303)
    try:
        tokens = google_client.exchange_code(code, _google_redirect_uri(request))
    except ValueError:
        return RedirectResponse("/?calendar=failed", status_code=303)
    crud.save_google_connection(db, user.user_id, tokens["refresh_token"], tokens.get("email", ""))
    return RedirectResponse("/?calendar=connected", status_code=303)


@app.post("/google/disconnect")
def google_disconnect(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.delete_google_connection(db, user.user_id)
    return RedirectResponse("/", status_code=303)


@app.get("/api/calendar/events")
def calendar_events(request: Request, start: str, end: str, db: Session = Depends(db_dependency)):
    """Events for the Home calendar (RFC3339 start/end of the visible range)."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return JSONResponse({"state": "login"}, status_code=401)
    if not google_client.is_configured():
        return {"state": "not_configured"}
    conn = crud.get_google_connection(db, user.user_id)
    if not conn:
        return {"state": "not_connected"}
    try:
        data = google_client.fetch_calendar(conn.refresh_token, start, end)
    except google_client.GoogleAuthError:
        crud.delete_google_connection(db, user.user_id)
        return {"state": "not_connected", "expired": True}
    except (ConnectionError, requests.RequestException):
        return JSONResponse({"state": "error"}, status_code=502)
    return {"state": "ok", "email": conn.email, **data}


@app.get("/api/dashboard/live")
def dashboard_live(request: Request, db: Session = Depends(db_dependency)):
    """Polled by the dashboard page so today's jobs and the KPI counts stay
    current without a manual refresh — e.g. the moment a driver signs off
    a delivery, its status updates here on its own."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    today = datetime.now().strftime("%Y-%m-%d")
    return {"summary": crud.database_summary(db), "jobs_today": crud.todays_jobs(db, today)}


@app.get("/customers", response_class=HTMLResponse)
def customers_page(request: Request, q: str = "", page: int = 1, partial: int = 0,
                   db: Session = Depends(db_dependency)):
    """Searchable, paged customer list — only one page of customers is ever
    loaded, however big the customer base gets. `partial=1` returns just the
    results block, which the page's search box swaps in as you type."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    requested = max(1, page)
    customers, total = crud.search_customers(db, q, requested)
    pages = max(1, -(-total // crud.CUSTOMERS_PER_PAGE))
    page = min(requested, pages)
    if page != requested:  # asked for a page past the end — show the last one
        customers, total = crud.search_customers(db, q, page)
    context = {
        "user": user, "active": "customers", "customers": customers, "total": total,
        "q": q, "page": page, "pages": pages, "per_page": crud.CUSTOMERS_PER_PAGE,
        "impacts": crud.customer_delete_impacts(db, [c.customer_id for c in customers]),
        "payment_terms_options": crud.payment_terms_options(db),
        "customer_group_options": crud.customer_group_options(db),
    }
    template = "customers_results.html" if partial else "customers.html"
    return templates.TemplateResponse(request, template, context)


@app.post("/customers/{customer_id}/delete")
def customers_delete(request: Request, customer_id: int, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.delete_customer(db, customer_id)
    return RedirectResponse("/customers", status_code=303)


@app.post("/customers/new")
def customers_new(
    request: Request, customer_type: str = Form(...), display_name: str = Form(...),
    contact_name: str = Form(""), mobile: str = Form(""), email: str = Form(""),
    payment_terms: str = Form(""), customer_group: str = Form(""), address_1: str = Form(""),
    db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.save_customer(db, {
        "customer_type": customer_type, "display_name": display_name, "contact_name": contact_name,
        "mobile": mobile, "email": email, "payment_terms": payment_terms,
        "customer_group": customer_group, "address_1": address_1,
    })
    return RedirectResponse("/customers", status_code=303)


@app.post("/customers/{customer_id}/edit")
def customers_edit(
    request: Request, customer_id: int, customer_type: str = Form(...), display_name: str = Form(...),
    contact_name: str = Form(""), telephone: str = Form(""), mobile: str = Form(""), email: str = Form(""),
    payment_terms: str = Form(""), customer_group: str = Form(""), address_1: str = Form(""),
    address_2: str = Form(""), town: str = Form(""), postcode: str = Form(""), notes: str = Form(""),
    db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.save_customer(db, {
        "customer_type": customer_type, "display_name": display_name, "contact_name": contact_name,
        "telephone": telephone, "mobile": mobile, "email": email, "payment_terms": payment_terms,
        "customer_group": customer_group, "address_1": address_1, "address_2": address_2,
        "town": town, "postcode": postcode, "notes": notes,
    }, customer_id=customer_id)
    return RedirectResponse("/customers", status_code=303)


@app.get("/customers/import", response_class=HTMLResponse)
def customers_import_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "customers_import.html", {
        "user": user, "active": "customers",
    })


@app.post("/customers/import")
async def customers_import_submit(request: Request, file: UploadFile = File(...), db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    raw = await file.read()
    if raw[:2] == b"PK":  # .xlsx files are zip archives
        try:
            csv_text = crud.xlsx_to_csv_text(raw)
        except Exception:
            return templates.TemplateResponse(request, "customers_import.html", {
                "user": user, "active": "customers",
                "result": {"created": 0, "skipped": 0, "duplicates": 0,
                           "errors": ["Couldn't read that Excel file — is it a genuine .xlsx workbook?"]},
            })
    else:
        try:
            csv_text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            csv_text = raw.decode("latin-1")
    result = crud.import_customers_csv(db, csv_text)
    return templates.TemplateResponse(request, "customers_import.html", {
        "user": user, "active": "customers", "result": result,
    })


@app.get("/materials", response_class=HTMLResponse)
def materials_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    materials = crud.material_balances(db)
    impacts = {m["material_id"]: crud.material_delete_impact(db, m["material_id"]) for m in materials}
    return templates.TemplateResponse(request, "materials.html", {
        "user": user, "active": "materials", "materials": materials, "impacts": impacts,
    })


@app.post("/materials/{material_id}/delete")
def materials_delete(request: Request, material_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.deactivate_material(db, material_id)
    return RedirectResponse("/materials", status_code=303)


@app.post("/materials/new")
def materials_new(
    request: Request, code: str = Form(...), name: str = Form(...), unit: str = Form(...),
    reorder_level: float = Form(0), reorder_quantity: float = Form(0), unit_cost: float = Form(0),
    supplier: str = Form(""), db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.save_material(db, {
        "code": code, "name": name, "unit": unit, "on_hand": 0, "reorder_level": reorder_level,
        "reorder_quantity": reorder_quantity, "unit_cost": unit_cost, "supplier": supplier,
    })
    return RedirectResponse("/materials", status_code=303)


@app.post("/materials/{material_id}/edit")
def materials_edit(
    request: Request, material_id: int, code: str = Form(...), name: str = Form(...), unit: str = Form(...),
    reorder_level: float = Form(0), reorder_quantity: float = Form(0), unit_cost: float = Form(0),
    supplier: str = Form(""), db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.save_material(db, {
        "code": code, "name": name, "unit": unit, "reorder_level": reorder_level,
        "reorder_quantity": reorder_quantity, "unit_cost": unit_cost, "supplier": supplier,
    }, material_id=material_id)
    return RedirectResponse("/materials", status_code=303)


@app.post("/materials/{material_id}/receive")
def materials_receive(request: Request, material_id: int, quantity: float = Form(...), db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.receive_stock(db, material_id, quantity)
    return RedirectResponse("/materials", status_code=303)


@app.get("/suppliers", response_class=HTMLResponse)
def suppliers_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "suppliers.html", {
        "user": user, "active": "suppliers", "suppliers": crud.list_suppliers(db),
        "supplier_group_options": crud.supplier_group_options(db),
    })


@app.post("/suppliers/new")
def suppliers_new(
    request: Request, name: str = Form(...), group: str = Form(""), contact_name: str = Form(""),
    telephone: str = Form(""), email: str = Form(""), address: str = Form(""), notes: str = Form(""),
    db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.save_supplier(db, {
        "name": name, "group": group, "contact_name": contact_name, "telephone": telephone,
        "email": email, "address": address, "notes": notes,
    })
    return RedirectResponse("/suppliers", status_code=303)


@app.post("/suppliers/{supplier_id}/edit")
def suppliers_edit(
    request: Request, supplier_id: int, name: str = Form(...), group: str = Form(""),
    contact_name: str = Form(""), telephone: str = Form(""), email: str = Form(""),
    address: str = Form(""), notes: str = Form(""), db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.save_supplier(db, {
        "name": name, "group": group, "contact_name": contact_name, "telephone": telephone,
        "email": email, "address": address, "notes": notes,
    }, supplier_id=supplier_id)
    return RedirectResponse("/suppliers", status_code=303)


@app.post("/suppliers/{supplier_id}/delete")
def suppliers_delete(request: Request, supplier_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.deactivate_supplier(db, supplier_id)
    return RedirectResponse("/suppliers", status_code=303)


@app.get("/products", response_class=HTMLResponse)
def products_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    products = db.query(models.Product).filter(models.Product.active.is_(True)).order_by(models.Product.name).all()
    return templates.TemplateResponse(request, "products.html", {
        "user": user, "active": "products", "products": products, "materials_json": materials_json(db),
    })


@app.post("/products/new")
async def products_new(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    material_ids = form.getlist("material_id")
    quantities = form.getlist("quantity_per_unit")
    wastes = form.getlist("waste_percent")
    recipe_lines = [
        {"material_id": mid, "quantity_per_unit": qty, "waste_percent": waste or 0}
        for mid, qty, waste in zip(material_ids, quantities, wastes) if mid and qty
    ]
    crud.save_product(db, {
        "code": form["code"], "name": form["name"], "description": "",
        "sell_unit": form.get("sell_unit") or "m³",
        "default_unit_price": float(form.get("default_unit_price") or 0),
    }, recipe_lines)
    return RedirectResponse("/products", status_code=303)


@app.post("/products/{product_id}/delete")
def products_delete(request: Request, product_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.deactivate_product(db, product_id)
    return RedirectResponse("/products", status_code=303)


@app.post("/products/{product_id}/edit")
async def products_edit(request: Request, product_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    material_ids = form.getlist("material_id")
    quantities = form.getlist("quantity_per_unit")
    wastes = form.getlist("waste_percent")
    recipe_lines = [
        {"material_id": mid, "quantity_per_unit": qty, "waste_percent": waste or 0}
        for mid, qty, waste in zip(material_ids, quantities, wastes) if mid and qty
    ]
    crud.save_product(db, {
        "code": form["code"], "name": form["name"], "description": "",
        "sell_unit": form.get("sell_unit") or "m³",
        "default_unit_price": float(form.get("default_unit_price") or 0),
    }, recipe_lines, product_id=product_id)
    return RedirectResponse("/products", status_code=303)


@app.get("/quotes", response_class=HTMLResponse)
def quotes_page(request: Request, q: str = "", status: str = "", page: int = 1, partial: int = 0,
                db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    quotes, total, page, pages = _paged(crud.search_quotes, db, q, status, page)
    context = {
        "user": user, "active": "quotes", "quotes": quotes, "total": total, "q": q, "status": status,
        "page": page, "pages": pages, "per_page": crud.CUSTOMERS_PER_PAGE,
        "statuses": ["Draft", "Issued", "Accepted", "Lost", "Cancelled"],
    }
    if partial:
        return templates.TemplateResponse(request, "quotes_results.html", context)
    context["products_json"] = products_json(db)
    return templates.TemplateResponse(request, "quotes.html", context)


@app.post("/quotes/new")
async def quotes_new(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    product_ids = form.getlist("product_id")
    descriptions = form.getlist("description")
    quantities = form.getlist("quantity")
    units = form.getlist("unit")
    unit_prices = form.getlist("unit_price")
    items = [
        {"product_id": pid or None, "description": desc, "quantity": qty, "unit": unit, "unit_price": price}
        for pid, desc, qty, unit, price in zip(product_ids, descriptions, quantities, units, unit_prices)
        if desc and qty
    ]
    try:
        if not form.get("customer_id"):
            raise ValueError("Pick a customer from the list before saving")
        crud.save_quote(db, {
            "customer_id": form["customer_id"], "project": form.get("project", ""),
            "site_address": form.get("site_address", ""), "requested_date": form.get("requested_date", ""),
            "status": form.get("status", "Draft"), "tax_rate": float(form.get("tax_rate") or 20),
            "allocate_stock": form.get("allocate_stock") == "true",
        }, items, user.full_name)
    except ValueError as exc:
        db.rollback()
        return _form_error_page("quote", str(exc), "/quotes")
    return RedirectResponse("/quotes", status_code=303)


@app.post("/quotes/{quote_id}/edit-details")
def quotes_edit_details(request: Request, quote_id: int, project: str = Form(""), site_address: str = Form(""),
                         db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.update_quote_details(db, quote_id, project, site_address)
    return RedirectResponse("/quotes", status_code=303)


@app.post("/quotes/{quote_id}/status")
def quotes_status(request: Request, quote_id: int, status: str = Form(...), db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.set_quote_status(db, quote_id, status)
    return RedirectResponse("/quotes", status_code=303)


@app.post("/quotes/{quote_id}/allocate")
def quotes_allocate(request: Request, quote_id: int, allocate: str = Form(...), db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.set_quote_allocate_stock(db, quote_id, allocate == "true")
    return RedirectResponse("/quotes", status_code=303)


@app.post("/quotes/{quote_id}/delete")
def quotes_delete(request: Request, quote_id: int, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.delete_quote(db, quote_id)
    return RedirectResponse("/quotes", status_code=303)


@app.get("/quotes/{quote_id}/pdf")
def quote_pdf_route(quote_id: int, request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    payload = crud.quote_payload(db, quote_id)
    pdf_bytes = quote_pdf.generate_quote_or_order_pdf(payload, LOGO_PATH, is_order=False)
    filename = f"Quotation_{payload['quote_number'].replace(' ', '_')}_Rev_{payload['revision']}.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf",
                     headers={"Content-Disposition": f'inline; filename="{filename}"'})


@app.get("/kanban", response_class=HTMLResponse)
def kanban_page(request: Request, board_date: str = "", db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    board_date = board_date or date.today().isoformat()
    drivers = crud.list_drivers(db)
    unassigned_orders = crud.unscheduled_confirmed_orders(db, board_date)
    deliveries = crud.deliveries_for_date(db, date.fromisoformat(board_date))
    by_driver: dict = {d.user_id: [] for d in drivers}
    unassigned_deliveries = []
    for delivery in deliveries:
        if delivery.driver_user_id is None:
            unassigned_deliveries.append(delivery)
        else:
            by_driver.setdefault(delivery.driver_user_id, []).append(delivery)
    for driver_id in by_driver:
        by_driver[driver_id].sort(key=lambda d: d.sequence)
    return templates.TemplateResponse(request, "kanban.html", {
        "user": user, "active": "kanban", "board_date": board_date,
        "drivers": drivers, "unassigned_orders": unassigned_orders,
        "unassigned_deliveries": unassigned_deliveries, "by_driver": by_driver,
        "vehicles": crud.list_vehicles(db),
    })


@app.post("/kanban/schedule")
def kanban_schedule(request: Request, order_id: int = Form(...), driver_id: int = Form(...),
                     board_date: str = Form(...), db: Session = Depends(db_dependency)):
    """Dragging an unassigned order into a driver's column — schedules it
    for that driver on that date. No vehicle picked here on purpose, to
    keep the drag-and-drop quick; a vehicle can be added on the Orders
    page afterwards if needed."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.create_delivery(db, order_id, driver_user_id=driver_id, scheduled_date=date.fromisoformat(board_date))
    return {"ok": True}


@app.post("/kanban/reassign")
def kanban_reassign(request: Request, delivery_id: int = Form(...), driver_id: int = Form(...),
                     db: Session = Depends(db_dependency)):
    """Dragging a card from one driver's column to another."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        crud.reassign_delivery(db, delivery_id, driver_user_id=driver_id, vehicle_id=None)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    return {"ok": True}


@app.post("/kanban/unassign")
def kanban_unassign(request: Request, delivery_id: int = Form(...), db: Session = Depends(db_dependency)):
    """Dragging a card from a driver's column back to Unassigned — for
    when a job needs to move but it's not yet known who'll do it."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        crud.unassign_delivery(db, delivery_id)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    return {"ok": True}


@app.post("/kanban/set-vehicle")
def kanban_set_vehicle(request: Request, delivery_id: int = Form(...), vehicle_id: str = Form(""),
                        db: Session = Depends(db_dependency)):
    """The vehicle picker directly on a card — doesn't touch the driver,
    only the truck."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        crud.reassign_delivery(db, delivery_id, driver_user_id=None, vehicle_id=int(vehicle_id) if vehicle_id else None)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    return {"ok": True}


@app.post("/kanban/reorder")
def kanban_reorder(request: Request, delivery_ids: str = Form(...), db: Session = Depends(db_dependency)):
    """Dragging cards up/down within a driver's column — delivery_ids is
    a comma-separated list in the new order."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    ids = [int(x) for x in delivery_ids.split(",") if x.strip()]
    crud.reorder_deliveries(db, ids)
    return {"ok": True}


@app.get("/timetable", response_class=HTMLResponse)
def timetable_page(request: Request, board_date: str = "", db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    board_date = board_date or date.today().isoformat()
    drivers = crud.list_drivers(db)
    unassigned_orders = crud.unscheduled_confirmed_orders(db, board_date)
    deliveries = crud.deliveries_for_date(db, date.fromisoformat(board_date))
    timed: dict = {d.user_id: [] for d in drivers}
    waiting = []  # scheduled for the day but not yet given a driver and/or a time
    for delivery in deliveries:
        if delivery.driver_user_id in timed and delivery.start_minutes is not None:
            timed[delivery.driver_user_id].append(delivery)
        else:
            waiting.append(delivery)
    return templates.TemplateResponse(request, "timetable.html", {
        "user": user, "active": "kanban", "board_date": board_date,
        "drivers": drivers, "unassigned_orders": unassigned_orders,
        "waiting": waiting, "timed": timed,
        "entries": crud.entries_for_date(db, date.fromisoformat(board_date)),
        "entry_categories": crud.ENTRY_CATEGORIES,
        "day_start": crud.TIMETABLE_START_MIN, "day_end": crud.TIMETABLE_END_MIN,
        "slot": crud.TIMETABLE_SLOT_MIN, "default_minutes": crud.DEFAULT_JOB_MINUTES,
        "fmt": crud.fmt_minutes,
    })


@app.get("/timetable/range", response_class=HTMLResponse)
def timetable_range_page(request: Request, view: str = "week", board_date: str = "",
                         db: Session = Depends(db_dependency)):
    """Read-only week / month overview of the timetable; clicking a day opens the day view."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    view = "month" if view == "month" else "week"
    try:
        anchor = date.fromisoformat(board_date) if board_date else date.today()
    except ValueError:
        anchor = date.today()
    first, last = crud.range_for_view(view, anchor)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    by_day: dict = {d: {"jobs": [], "tasks": [], "unscheduled": []} for d in days}
    for dl in crud.deliveries_between(db, first, last):
        by_day[dl.scheduled_date]["jobs"].append(dl)
    for e in crud.entries_between(db, first, last):
        by_day[e.entry_date]["tasks"].append(e)
    for o in crud.unscheduled_confirmed_orders_between(db, first, last):
        try:
            by_day[date.fromisoformat(o.requested_date)]["unscheduled"].append(o)
        except (KeyError, ValueError):
            pass
    if view == "month":
        shift_prev = (anchor.replace(day=1) - timedelta(days=1)).replace(day=1)
        shift_next = (anchor.replace(day=28) + timedelta(days=4)).replace(day=1)
        title = anchor.strftime("%B %Y")
    else:
        shift_prev, shift_next = anchor - timedelta(days=7), anchor + timedelta(days=7)
        title = f"{first.strftime('%d %b')} – {last.strftime('%d %b %Y')}"
    return templates.TemplateResponse(request, "timetable_range.html", {
        "user": user, "active": "kanban", "view": view, "board_date": anchor.isoformat(),
        "days": days, "by_day": by_day, "drivers": crud.list_drivers(db), "today": date.today(),
        "month": anchor.month, "title": title, "prev": shift_prev.isoformat(), "next": shift_next.isoformat(),
        "fmt": crud.fmt_minutes,
    })


@app.post("/timetable/place")
def timetable_place(request: Request, driver_id: int = Form(...), start_minutes: int = Form(...),
                    duration_minutes: int = Form(0), delivery_id: int = Form(0), order_id: int = Form(0),
                    board_date: str = Form(""), db: Session = Depends(db_dependency)):
    """Drop an existing job (delivery_id) or a not-yet-scheduled order
    (order_id) into a driver's slot, or move/resize one already there.
    Overlapping the same driver's other jobs is refused."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        if delivery_id:
            delivery = crud.place_delivery(db, delivery_id, driver_id, start_minutes, duration_minutes or None)
        elif order_id:
            delivery = crud.schedule_order_at_slot(
                db, order_id, driver_id, date.fromisoformat(board_date), start_minutes,
                duration_minutes or crud.DEFAULT_JOB_MINUTES)
        else:
            return JSONResponse({"ok": False, "error": "Nothing to place"}, status_code=400)
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    return {"ok": True, "delivery_id": delivery.delivery_id}


@app.post("/timetable/entry/save")
def timetable_entry_save(request: Request, driver_id: int = Form(...), board_date: str = Form(...),
                         start_minutes: int = Form(...), duration_minutes: int = Form(...),
                         title: str = Form(""), category: str = Form("Other"), notes: str = Form(""),
                         entry_id: int = Form(0), db: Session = Depends(db_dependency)):
    """Add or edit a non-delivery task (yard work, maintenance...) in a
    driver's day."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        entry = crud.save_schedule_entry(db, driver_id, date.fromisoformat(board_date), start_minutes,
                                         duration_minutes, title, category, notes, entry_id=entry_id or None)
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    return {"ok": True, "entry_id": entry.entry_id}


@app.post("/timetable/entry/place")
def timetable_entry_place(request: Request, entry_id: int = Form(...), driver_id: int = Form(...),
                          start_minutes: int = Form(...), duration_minutes: int = Form(...),
                          db: Session = Depends(db_dependency)):
    """Drag-move or resize of an existing task."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        crud.move_schedule_entry(db, entry_id, driver_id, start_minutes, duration_minutes)
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    return {"ok": True}


@app.post("/timetable/entry/delete")
def timetable_entry_delete(request: Request, entry_id: int = Form(...), db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.delete_schedule_entry(db, entry_id)
    return {"ok": True}


@app.get("/api/driver/jobs-snapshot")
def driver_jobs_snapshot(request: Request, db: Session = Depends(db_dependency)):
    """Polled by the driver's own dashboard to notice its job list has
    changed (reassigned, newly scheduled) without a manual refresh."""
    user = get_user_or_none(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="Not signed in")
    return {"delivery_ids": crud.active_delivery_ids_for_driver(db, user.user_id)}


def _form_error_page(what: str, message: str, back_url: str) -> HTMLResponse:
    """A readable 'couldn't save' page instead of a bare Internal Server
    Error when the form's contents are the problem."""
    from html import escape
    return HTMLResponse(
        f"<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<body style='font-family:system-ui,sans-serif;max-width:520px;margin:60px auto;padding:0 20px;'>"
        f"<h2>Couldn't save the {what}</h2><p>{escape(message)}</p>"
        f"<p><a href='javascript:history.back()'>← Go back and fix it</a> (your entries are kept) · "
        f"<a href='{back_url}'>Back to the list</a></p></body>",
        status_code=400,
    )


def _paged(search_fn, db, q, status, page):
    requested = max(1, page)
    rows, total = search_fn(db, q, status, requested)
    pages = max(1, -(-total // crud.CUSTOMERS_PER_PAGE))
    page = min(requested, pages)
    if page != requested:  # asked for a page past the end — show the last one
        rows, total = search_fn(db, q, status, page)
    return rows, total, page, pages


@app.get("/api/customers/search")
def customers_search_api(request: Request, q: str = "", db: Session = Depends(db_dependency)):
    """Type-to-search customer picker used on the new quote / new order
    forms — returns at most 20 matches instead of loading everyone."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return JSONResponse({"error": "Not signed in"}, status_code=401)
    rows, total = crud.search_customers(db, q, 1, 20)
    return {"results": [
        {"id": c.customer_id, "name": c.display_name,
         "detail": " · ".join(x for x in (c.contact_name, c.town or c.postcode) if x)}
        for c in rows], "total": total}


@app.get("/orders", response_class=HTMLResponse)
def orders_page(request: Request, q: str = "", status: str = "", page: int = 1, partial: int = 0,
                db: Session = Depends(db_dependency)):
    """Searchable, filterable, paged order list; partial=1 returns just the
    results block for the live search box to swap in."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    orders, total, page, pages = _paged(crud.search_orders, db, q, status, page)
    context = {
        "user": user, "active": "orders", "orders": orders, "total": total, "q": q, "status": status,
        "page": page, "pages": pages, "per_page": crud.CUSTOMERS_PER_PAGE,
        "statuses": ["Draft", "Confirmed", "Completed", "Cancelled"],
        "drivers": crud.list_drivers(db), "vehicles": crud.list_vehicles(db),
    }
    if partial:
        return templates.TemplateResponse(request, "orders_results.html", context)
    context["products_json"] = products_json(db)
    return templates.TemplateResponse(request, "orders.html", context)


@app.post("/orders/new")
async def orders_new(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    product_ids = form.getlist("product_id")
    descriptions = form.getlist("description")
    quantities = form.getlist("quantity")
    units = form.getlist("unit")
    unit_prices = form.getlist("unit_price")
    items = [
        {"product_id": pid or None, "description": desc, "quantity": qty, "unit": unit, "unit_price": price}
        for pid, desc, qty, unit, price in zip(product_ids, descriptions, quantities, units, unit_prices)
        if desc and qty
    ]
    try:
        if not form.get("customer_id"):
            raise ValueError("Pick a customer from the list before saving")
        crud.save_order(db, {
            "customer_id": form["customer_id"], "project": form.get("project", ""),
            "site_address": form.get("site_address", ""), "requested_date": form.get("requested_date", ""),
            "status": form.get("status", "Draft"), "tax_rate": float(form.get("tax_rate") or 20),
            "allocate_stock": form.get("allocate_stock") == "true",
        }, items, user.full_name)
    except ValueError as exc:
        db.rollback()
        return _form_error_page("order", str(exc), "/orders")
    return RedirectResponse("/orders", status_code=303)


@app.post("/orders/{order_id}/edit-details")
def orders_edit_details(request: Request, order_id: int, project: str = Form(""), site_address: str = Form(""),
                         db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.update_order_details(db, order_id, project, site_address)
    return RedirectResponse("/orders", status_code=303)


@app.post("/orders/{order_id}/status")
def orders_status(request: Request, order_id: int, status: str = Form(...), db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.set_order_status(db, order_id, status)
    return RedirectResponse("/orders", status_code=303)


@app.post("/orders/{order_id}/xero-retry")
def orders_xero_retry(request: Request, order_id: int, db: Session = Depends(db_dependency)):
    """Visible retry for when the automatic push to Xero failed (outage,
    Xero temporarily unreachable, etc) — sync_order_to_xero is a no-op if
    it's already succeeded, so this is always safe to click."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    order = db.get(models.Order, order_id)
    if order:
        crud.sync_order_to_xero(db, order, crud.XERO_CLIENT_ID, crud.XERO_CLIENT_SECRET)
    return RedirectResponse("/orders", status_code=303)


@app.post("/orders/{order_id}/allocate")
def orders_allocate(request: Request, order_id: int, allocate: str = Form(...), db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.set_order_allocate_stock(db, order_id, allocate == "true")
    return RedirectResponse("/orders", status_code=303)


@app.post("/orders/{order_id}/delete")
def orders_delete(request: Request, order_id: int, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.delete_order(db, order_id)
    return RedirectResponse("/orders", status_code=303)


@app.get("/orders/{order_id}/pdf")
def order_pdf(order_id: int, request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    payload = crud.order_payload(db, order_id)
    pdf_bytes = quote_pdf.generate_quote_or_order_pdf(payload, LOGO_PATH, is_order=True)
    filename = f"Order_Confirmation_{payload['order_number'].replace(' ', '_')}.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf",
                     headers={"Content-Disposition": f'inline; filename="{filename}"'})


@app.post("/orders/{order_id}/deliveries")
def orders_schedule_delivery_page(
    request: Request, order_id: int,
    driver_user_id: str = Form(""), vehicle_id: str = Form(""), scheduled_date: str = Form(""),
    db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    parsed_date = date.fromisoformat(scheduled_date) if scheduled_date else None
    crud.create_delivery(
        db, order_id,
        driver_user_id=int(driver_user_id) if driver_user_id else None,
        vehicle_id=int(vehicle_id) if vehicle_id else None,
        scheduled_date=parsed_date,
    )
    return RedirectResponse("/orders", status_code=303)


@app.post("/orders/{order_id}/deliveries/{delivery_id}/reassign")
def orders_reassign_delivery(
    request: Request, order_id: int, delivery_id: int,
    driver_user_id: str = Form(""), vehicle_id: str = Form(""),
    db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        crud.reassign_delivery(
            db, delivery_id,
            driver_user_id=int(driver_user_id) if driver_user_id else None,
            vehicle_id=int(vehicle_id) if vehicle_id else None,
        )
    except ValueError:
        pass  # e.g. tried to reassign an already-Delivered run — silently ignored, nothing to do
    return RedirectResponse("/orders", status_code=303)


@app.post("/orders/{order_id}/deliveries/{delivery_id}/unassign")
def orders_unassign_delivery(request: Request, order_id: int, delivery_id: int,
                              db: Session = Depends(db_dependency)):
    """Removes the driver so the job goes back to Unassigned on the
    kanban board, without cancelling it — for when a job needs to move
    but it's not yet known who'll do it."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        crud.unassign_delivery(db, delivery_id)
    except ValueError:
        pass
    return RedirectResponse("/orders", status_code=303)


# --- office staff accounts (Admin only) ---------------------------------------------------

@app.get("/staff", response_class=HTMLResponse)
def staff_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "staff.html", {
        "user": user, "active": "staff", "staff": crud.list_office_users(db),
    })


@app.post("/staff/new")
def staff_new(
    request: Request, full_name: str = Form(...), username: str = Form(...),
    password: str = Form(...), role: str = Form(...), db: Session = Depends(db_dependency),
):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.create_office_user(db, full_name, username, password, role)
    return RedirectResponse("/staff", status_code=303)


@app.post("/staff/{staff_user_id}/edit")
def staff_edit(
    request: Request, staff_user_id: int, full_name: str = Form(...), username: str = Form(...),
    role: str = Form(...), password: str = Form(""), db: Session = Depends(db_dependency),
):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.update_office_user(db, staff_user_id, full_name, username, role, password)
    return RedirectResponse("/staff", status_code=303)


@app.post("/staff/{staff_user_id}/deactivate")
def staff_deactivate(request: Request, staff_user_id: int, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.deactivate_office_user(db, staff_user_id)
    return RedirectResponse("/staff", status_code=303)


# --- admin settings: dropdown option lists (Admin only) ------------------------------------

# --- invoices -----------------------------------------------------------------------------

def _office_or_redirect(request: Request, db: Session):
    return require_office_user(request, db)


def _invoice_or_404(db: Session, invoice_id: int) -> models.Invoice:
    invoice = crud.get_invoice(db, invoice_id)
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    return invoice


def _invoice_back(invoice_id: int, error: str = "") -> RedirectResponse:
    from urllib.parse import quote
    return RedirectResponse(f"/invoices/{invoice_id}" + (f"?error={quote(error)}" if error else ""), status_code=303)


@app.get("/invoices", response_class=HTMLResponse)
def invoices_page(request: Request, status: str = "", not_in_xero: str = "", q: str = "",
                  db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "invoices.html", {
        "user": user, "active": "invoices", "invoices": crud.list_invoices(db, status, bool(not_in_xero), q),
        "status": status, "not_in_xero": bool(not_in_xero), "q": q,
        "to_enter": len(crud.list_invoices(db, "", True)),
    })


@app.post("/orders/{order_id}/invoice")
def order_create_invoice(order_id: int, request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    order = db.get(models.Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    try:
        invoice = crud.create_invoice_for_order(db, order, user.full_name)
    except ValueError as exc:
        db.rollback()
        live = crud.live_invoices(order)
        return RedirectResponse(f"/invoices/{live[-1].invoice_id}" if live else "/invoices", status_code=303)
    return RedirectResponse(f"/invoices/{invoice.invoice_id}", status_code=303)


@app.get("/invoices/{invoice_id}", response_class=HTMLResponse)
def invoice_detail(invoice_id: int, request: Request, error: str = "", db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    invoice = _invoice_or_404(db, invoice_id)
    base = str(request.base_url).rstrip("/")
    if base.startswith("http://") and not any(h in base for h in ("localhost", "127.0.0.1")):
        base = "https://" + base[len("http://"):]
    link = f"{base}/i/{invoice.public_token}"
    settings = crud.invoice_settings(db)
    first = (invoice.customer.contact_name or invoice.customer.display_name).split(" ")[0]
    word = "credit note" if invoice.kind == "Credit note" else "invoice"
    message = (f"Hi {first}, here is your {word} {invoice.invoice_number} from {settings['company_name']} "
               f"for £{abs(invoice.total):,.2f} (job: {invoice.order.project or invoice.order.order_number}). "
               f"View and pay here: {link}")
    from urllib.parse import quote
    wa = crud.whatsapp_number(invoice.customer)
    return templates.TemplateResponse(request, "invoice_detail.html", {
        "user": user, "active": "invoices", "invoice": invoice, "error": error, "link": link,
        "message": message, "wa_url": f"https://wa.me/{wa}?text={quote(message)}" if wa else "",
        "mailto": (f"mailto:{quote(invoice.customer.email)}?subject={quote(settings['company_name'] + ' ' + word + ' ' + invoice.invoice_number)}&body={quote(message)}"
                   if invoice.customer.email else ""),
        "unbilled_extras": [e for e in crud.uninvoiced_extras(invoice.order)] if invoice.status == "Draft" else [],
    })


def _invoice_action(request, db, invoice_id, fn, *args):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    invoice = _invoice_or_404(db, invoice_id)
    try:
        fn(db, invoice, *args)
    except ValueError as exc:
        db.rollback()
        return _invoice_back(invoice_id, str(exc))
    return _invoice_back(invoice_id)


@app.post("/invoices/{invoice_id}/details")
def invoice_details(invoice_id: int, request: Request, issue_date: str = Form(...), due_date: str = Form(...),
                    notes: str = Form(""), db: Session = Depends(db_dependency)):
    return _invoice_action(request, db, invoice_id, crud.update_invoice_details, issue_date, due_date, notes)


@app.post("/invoices/{invoice_id}/lines")
def invoice_line_save(invoice_id: int, request: Request, line_id: int = Form(0), description: str = Form(""),
                      quantity: str = Form("1"), unit: str = Form(""), unit_price: str = Form("0"),
                      db: Session = Depends(db_dependency)):
    return _invoice_action(request, db, invoice_id, crud.save_invoice_line, line_id or None, description, quantity, unit, unit_price)


@app.post("/invoices/{invoice_id}/lines/{line_id}/delete")
def invoice_line_delete(invoice_id: int, line_id: int, request: Request, db: Session = Depends(db_dependency)):
    return _invoice_action(request, db, invoice_id, crud.delete_invoice_line, line_id)


@app.post("/invoices/{invoice_id}/sent")
def invoice_sent(invoice_id: int, request: Request, via: str = Form("manual"), db: Session = Depends(db_dependency)):
    return _invoice_action(request, db, invoice_id, crud.mark_invoice_sent, via)


@app.post("/invoices/{invoice_id}/paid")
def invoice_paid(invoice_id: int, request: Request, db: Session = Depends(db_dependency)):
    return _invoice_action(request, db, invoice_id, crud.mark_invoice_paid)


@app.post("/invoices/{invoice_id}/unpaid")
def invoice_unpaid(invoice_id: int, request: Request, db: Session = Depends(db_dependency)):
    return _invoice_action(request, db, invoice_id, crud.mark_invoice_unpaid)


@app.post("/invoices/{invoice_id}/xero")
def invoice_xero(invoice_id: int, request: Request, in_xero: str = Form("yes"), xero_ref: str = Form(""),
                 db: Session = Depends(db_dependency)):
    return _invoice_action(request, db, invoice_id, crud.set_invoice_in_xero, in_xero == "yes", xero_ref)


@app.post("/invoices/{invoice_id}/revise")
def invoice_revise(invoice_id: int, request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    invoice = _invoice_or_404(db, invoice_id)
    try:
        fresh = crud.revise_invoice(db, invoice, user.full_name)
    except ValueError as exc:
        db.rollback()
        return _invoice_back(invoice_id, str(exc))
    return _invoice_back(fresh.invoice_id)


@app.post("/invoices/{invoice_id}/delete")
def invoice_delete(invoice_id: int, request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    invoice = _invoice_or_404(db, invoice_id)
    try:
        crud.delete_draft_invoice(db, invoice)
    except ValueError as exc:
        db.rollback()
        return _invoice_back(invoice_id, str(exc))
    return RedirectResponse("/invoices", status_code=303)


@app.get("/invoices/{invoice_id}/pdf")
def invoice_pdf_office(invoice_id: int, request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    invoice = _invoice_or_404(db, invoice_id)
    pdf = invoice_pdf.generate_invoice_pdf(invoice, crud.invoice_settings(db), LOGO_PATH)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{invoice.invoice_number}.pdf"'})


# customer-facing: no login, just the private link (like the delivery/POD link). Drafts are invisible.
@app.get("/i/{token}", response_class=HTMLResponse)
def invoice_public(token: str, request: Request, db: Session = Depends(db_dependency)):
    invoice = crud.get_invoice_by_token(db, token)
    if not invoice or invoice.status == "Draft":
        raise HTTPException(status_code=404, detail="Invoice not found")
    return templates.TemplateResponse(request, "invoice_public.html", {
        "invoice": invoice, "settings": crud.invoice_settings(db), "token": token,
    })


@app.get("/i/{token}/pdf")
def invoice_public_pdf(token: str, db: Session = Depends(db_dependency)):
    invoice = crud.get_invoice_by_token(db, token)
    if not invoice or invoice.status == "Draft":
        raise HTTPException(status_code=404, detail="Invoice not found")
    pdf = invoice_pdf.generate_invoice_pdf(invoice, crud.invoice_settings(db), LOGO_PATH)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{invoice.invoice_number}.pdf"'})


@app.post("/admin/settings/calendar")
def admin_calendar_settings(request: Request, calendar_embed: str = Form(""), db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        crud.save_calendar_embed_url(db, calendar_embed)
    except ValueError as exc:
        db.rollback()
        from urllib.parse import quote
        return RedirectResponse(f"/admin/settings?calendar_error={quote(str(exc))}#calendar", status_code=303)
    return RedirectResponse("/admin/settings?calendar_saved=1#calendar", status_code=303)


@app.post("/admin/settings/invoicing")
async def admin_invoicing_settings(request: Request, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    try:
        crud.save_invoice_settings(db, dict(form))
    except ValueError as exc:
        db.rollback()
        return RedirectResponse(f"/admin/settings?invoice_error={str(exc)}", status_code=303)
    return RedirectResponse("/admin/settings?saved=1", status_code=303)


def _backup_response(background: BackgroundTasks, filename_prefix: str = "tiger-one-backup"):
    path = backup.create_backup(engine, UPLOAD_DIR)
    background.add_task(path.unlink, missing_ok=True)   # temp file is removed once it has been sent
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M")
    return FileResponse(path, media_type="application/zip", filename=f"{filename_prefix}-{stamp}.zip", background=background)


@app.get("/admin/backup/download")
def admin_backup_download(request: Request, background: BackgroundTasks, db: Session = Depends(db_dependency)):
    """Admin 'Download a backup now' button (Settings -> Backups)."""
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return _backup_response(background)


@app.get("/backup/download")
def scheduled_backup_download(request: Request, background: BackgroundTasks):
    """For the home Synology's scheduled job: send the BACKUP_TOKEN env var as
    'Authorization: Bearer <token>'. Disabled entirely until BACKUP_TOKEN is set."""
    token = os.environ.get("BACKUP_TOKEN", "").strip()
    sent = request.headers.get("authorization", "")
    if not token or len(token) < 20 or not hmac.compare_digest(sent, f"Bearer {token}"):
        raise HTTPException(status_code=404)   # 404, not 401: don't advertise that the endpoint exists
    return _backup_response(background)


@app.get("/admin/settings", response_class=HTMLResponse)
def admin_settings_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "admin_settings.html", {
        "user": user, "active": "admin-settings",
        "payment_terms_options": crud.payment_terms_options(db),
        "customer_group_options": crud.customer_group_options(db),
        "supplier_group_options": crud.supplier_group_options(db),
        "calendar_embed": crud.calendar_embed_url(db),
        "calendar_error": request.query_params.get("calendar_error", ""),
        "calendar_saved": request.query_params.get("calendar_saved", ""),
        "backup_token_set": len(os.environ.get("BACKUP_TOKEN", "").strip()) >= 20,
        "inv": crud.invoice_settings(db), "invoice_error": request.query_params.get("invoice_error", ""),
        "saved": request.query_params.get("saved", ""),
    })


@app.post("/admin/settings/payment-terms/new")
def admin_add_payment_terms(request: Request, name: str = Form(...), db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.add_payment_terms_option(db, name)
    return RedirectResponse("/admin/settings", status_code=303)


@app.post("/admin/settings/payment-terms/{option_id}/remove")
def admin_remove_payment_terms(request: Request, option_id: int, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.remove_payment_terms_option(db, option_id)
    return RedirectResponse("/admin/settings", status_code=303)


@app.post("/admin/settings/customer-groups/new")
def admin_add_customer_group(request: Request, name: str = Form(...), db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.add_customer_group_option(db, name)
    return RedirectResponse("/admin/settings", status_code=303)


@app.post("/admin/settings/customer-groups/{option_id}/remove")
def admin_remove_customer_group(request: Request, option_id: int, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.remove_customer_group_option(db, option_id)
    return RedirectResponse("/admin/settings", status_code=303)


@app.post("/admin/settings/supplier-groups/new")
def admin_add_supplier_group(request: Request, name: str = Form(...), db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.add_supplier_group_option(db, name)
    return RedirectResponse("/admin/settings", status_code=303)


@app.post("/admin/settings/supplier-groups/{option_id}/remove")
def admin_remove_supplier_group(request: Request, option_id: int, db: Session = Depends(db_dependency)):
    user = require_admin_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.remove_supplier_group_option(db, option_id)
    return RedirectResponse("/admin/settings", status_code=303)


# --- drivers (office admin) ---------------------------------------------------------------


@app.get("/drivers", response_class=HTMLResponse)
def drivers_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "drivers.html", {
        "user": user, "active": "drivers", "drivers": crud.list_drivers(db),
    })


@app.post("/drivers/new")
def drivers_new(
    request: Request, full_name: str = Form(...), username: str = Form(...), pin: str = Form(...),
    traccar_device_id: str = Form(""), phone_number: str = Form(""), db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.create_driver(db, full_name, username, pin, traccar_device_id, phone_number)
    return RedirectResponse("/drivers", status_code=303)


@app.post("/drivers/{driver_user_id}/edit")
def drivers_edit(
    request: Request, driver_user_id: int, full_name: str = Form(...), username: str = Form(...),
    pin: str = Form(""), traccar_device_id: str = Form(""), phone_number: str = Form(""), db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.update_driver(db, driver_user_id, full_name, username, pin, traccar_device_id, phone_number)
    return RedirectResponse("/drivers", status_code=303)


@app.post("/drivers/{driver_user_id}/deactivate")
def drivers_deactivate(request: Request, driver_user_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.deactivate_driver(db, driver_user_id)
    return RedirectResponse("/drivers", status_code=303)


# --- vehicles (office admin) ----------------------------------------------------------------

@app.get("/vehicles", response_class=HTMLResponse)
def vehicles_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "vehicles.html", {
        "user": user, "active": "vehicles", "vehicles": crud.list_vehicles(db),
    })


@app.get("/vehicles/map")
def vehicles_map_redirect():
    return RedirectResponse("/drivers/map", status_code=303)


@app.get("/drivers/map", response_class=HTMLResponse)
def drivers_map_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "vehicles_map.html", {
        "user": user, "active": "drivers",
    })


@app.get("/api/drivers/positions")
def drivers_positions(request: Request, db: Session = Depends(db_dependency)):
    """Feeds the live map — polled every ~20s from the browser so pins move without a reload.
    Each pin is a driver's tablet, labelled with the vehicle and job they're on."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    out = []
    for d in crud.list_drivers(db):
        if d.last_latitude is None or d.last_longitude is None:
            continue
        delivery = crud.driver_current_delivery(db, d.user_id)
        vehicle = ""
        if delivery:
            vehicle = delivery.vehicle_ref.registration if delivery.vehicle_ref else (delivery.vehicle or "")
        out.append({
            "driver_id": d.user_id, "name": d.full_name, "phone": d.phone_number or "", "vehicle": vehicle,
            "job": (f"{delivery.order.order_number} · {delivery.order.project or delivery.order.customer.display_name} ({delivery.status})" if delivery else ""),
            "latitude": float(d.last_latitude), "longitude": float(d.last_longitude),
            "last_position_at": tz.utc_iso(d.last_position_at),
        })
    return out


@app.post("/vehicles/new")
def vehicles_new(request: Request, registration: str = Form(...), description: str = Form(""),
                  db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.save_vehicle(db, registration, description)
    return RedirectResponse("/vehicles", status_code=303)


@app.post("/vehicles/{vehicle_id}/edit")
def vehicles_edit(request: Request, vehicle_id: int, registration: str = Form(...), description: str = Form(""),
                   db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.save_vehicle(db, registration, description, vehicle_id=vehicle_id)
    return RedirectResponse("/vehicles", status_code=303)


@app.post("/vehicles/{vehicle_id}/deactivate")
def vehicles_deactivate(request: Request, vehicle_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.deactivate_vehicle(db, vehicle_id)
    return RedirectResponse("/vehicles", status_code=303)


@app.get("/vehicle-checks", response_class=HTMLResponse)
def vehicle_checks_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    import json
    checks = crud.list_vehicle_checks(db)
    checklist_labels = {key: label for group in crud.WALKAROUND_CHECKLIST for key, label in group["checks"]}
    for check in checks:
        check.parsed_items = json.loads(check.items_json)  # attach for template convenience
    return templates.TemplateResponse(request, "vehicle_checks.html", {
        "user": user, "active": "vehicle-checks", "checks": checks, "checklist_labels": checklist_labels,
    })


# --- clock points + timesheets (office admin) -----------------------------------------------

@app.get("/clock-points", response_class=HTMLResponse)
def clock_points_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "clock_points.html", {
        "user": user, "active": "clock-points", "clock_points": crud.list_clock_points(db),
        "drivers_status": crud.list_all_drivers_time_status(db),
    })


@app.post("/clock-points/new")
def clock_points_new(request: Request, name: str = Form(...), db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.create_clock_point(db, name)
    return RedirectResponse("/clock-points", status_code=303)


@app.post("/clock-points/{clock_point_id}/deactivate")
def clock_points_deactivate(request: Request, clock_point_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.deactivate_clock_point(db, clock_point_id)
    return RedirectResponse("/clock-points", status_code=303)


@app.get("/clock-points/{clock_point_id}/qr.png")
def clock_points_qr(request: Request, clock_point_id: int, db: Session = Depends(db_dependency)):
    """The printable QR code — points at /driver/clock/{token}. A driver's
    phone camera reads this straight into the browser, no app needed."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    point = db.get(models.ClockPoint, clock_point_id)
    if not point:
        raise HTTPException(status_code=404, detail="Clock point not found")
    import qrcode
    clock_url = str(request.base_url).rstrip("/") + f"/driver/clock/{point.token}"
    img = qrcode.make(clock_url, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png")


@app.get("/timesheets", response_class=HTMLResponse)
def timesheets_page(request: Request, driver_id: str = "", date_from: str = "", date_to: str = "",
                     db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    today = date.today()
    date_from = date_from or (today - timedelta(days=7)).isoformat()
    date_to = date_to or today.isoformat()
    drivers = crud.list_drivers(db)
    days, totals, tacho_records, holidays = [], {}, [], []
    selected_driver_id = int(driver_id) if driver_id else (drivers[0].user_id if drivers else None)
    if selected_driver_id:
        days = crud.daily_timesheet(db, selected_driver_id, date_from, date_to)
        totals = crud.daily_timesheet_totals(days)
        tacho_records = crud.tachograph_records_for_driver(db, selected_driver_id, date_from, date_to)
        holidays = crud.holidays_for_driver(db, selected_driver_id, date_from, date_to)
    return templates.TemplateResponse(request, "timesheets.html", {
        "user": user, "active": "timesheets", "drivers": drivers, "selected_driver_id": selected_driver_id,
        "date_from": date_from, "date_to": date_to, "days": days, "totals": totals,
        "tacho_records": tacho_records, "holidays": holidays, "vehicles": crud.list_vehicles(db),
    })


@app.get("/timesheets/export.pdf")
def timesheets_export_pdf(request: Request, driver_id: int, date_from: str, date_to: str,
                           db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    driver = db.get(models.AppUser, driver_id)
    if not driver:
        raise HTTPException(status_code=404, detail="Driver not found")
    days = crud.daily_timesheet(db, driver_id, date_from, date_to)
    totals = crud.daily_timesheet_totals(days)
    pdf_bytes = timesheet_pdf.generate_timesheet_pdf(driver.full_name, date_from, date_to, days, totals, LOGO_PATH)
    filename = f"Timesheet_{driver.full_name.replace(' ', '_')}_{date_from}_to_{date_to}.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf",
                     headers={"Content-Disposition": f'inline; filename="{filename}"'})


@app.post("/timesheets/holiday")
def timesheets_add_holiday(request: Request, driver_id: int = Form(...), holiday_date: str = Form(...),
                            notes: str = Form(""), db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.add_holiday(db, driver_id, date.fromisoformat(holiday_date), user.full_name, notes)
    return RedirectResponse(f"/timesheets?driver_id={driver_id}", status_code=303)


@app.post("/timesheets/manual-entry")
def timesheets_add_manual_entry(
    request: Request, driver_id: int = Form(...), entry_date: str = Form(...),
    clock_in: str = Form(...), clock_out: str = Form(...), db: Session = Depends(db_dependency),
):
    """A correction for a driver who forgot to clock in/out — replaces
    that day's entries entirely (see add_manual_time_entry)."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    from datetime import time as dt_time
    try:
        crud.add_manual_time_entry(
            db, driver_id, date.fromisoformat(entry_date),
            dt_time.fromisoformat(clock_in), dt_time.fromisoformat(clock_out), user.full_name,
        )
    except ValueError:
        pass  # clock-out before clock-in — silently ignored, form validation catches this client-side too
    return RedirectResponse(f"/timesheets?driver_id={driver_id}", status_code=303)


@app.post("/timesheets/entry/{entry_id}/delete")
def timesheets_delete_entry(request: Request, entry_id: int, driver_id: str = Form(""),
                             db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.delete_time_entry(db, entry_id)
    return RedirectResponse(f"/timesheets?driver_id={driver_id}" if driver_id else "/timesheets", status_code=303)


@app.post("/timesheets/holiday/{holiday_id}/delete")
def timesheets_delete_holiday(request: Request, holiday_id: int, driver_id: str = Form(""),
                               db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.remove_holiday(db, holiday_id)
    return RedirectResponse(f"/timesheets?driver_id={driver_id}" if driver_id else "/timesheets", status_code=303)


@app.post("/timesheets/tachograph")
def timesheets_save_tachograph(
    request: Request, driver_id: int = Form(...), record_date: str = Form(...),
    driving_hours: str = Form(...), vehicle_id: str = Form(""), notes: str = Form(""),
    source_reference: str = Form(""), db: Session = Depends(db_dependency),
):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.save_tachograph_record(
        db, driver_id, date.fromisoformat(record_date), Decimal(driving_hours), user.full_name,
        vehicle_id=int(vehicle_id) if vehicle_id else None, notes=notes, source_reference=source_reference,
    )
    return RedirectResponse(f"/timesheets?driver_id={driver_id}", status_code=303)


@app.post("/timesheets/tachograph/{record_id}/delete")
def timesheets_delete_tachograph(request: Request, record_id: int, driver_id: str = Form(""),
                                  db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.delete_tachograph_record(db, record_id)
    return RedirectResponse(f"/timesheets?driver_id={driver_id}" if driver_id else "/timesheets", status_code=303)


# --- office notifications (delivery completed toast) -----------------------------------------

@app.get("/api/notifications/deliveries-since")
def notifications_deliveries_since(request: Request, since: str, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    try:
        since_dt = datetime.fromisoformat(since)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid 'since' timestamp")
    deliveries = crud.deliveries_completed_since(db, since_dt)
    return [{
        "delivery_id": d.delivery_id, "order_number": d.order.order_number,
        "customer_name": d.order.customer.display_name, "driver_name": d.driver_name,
        "signed_at": tz.utc_iso(d.pod_signed_at),
    } for d in deliveries]


def _serialize_messages(db: Session, msgs: list[models.Message], viewer_id: int) -> list[dict]:
    reactions = crud.reactions_for(db, [m.message_id for m in msgs], viewer_id)
    return [{
        "id": m.message_id, "from_office": m.from_office, "sender": m.sender_name, "body": m.body,
        "time": tz.uk_time_str(m.created_at, "%a %d %b %H:%M"),
        "order_number": m.order.order_number if m.order else "",
        "is_broadcast": bool(m.is_broadcast),
        "read": m.read_at is not None,
        "read_time": tz.uk_time_str(m.read_at, "%H:%M") if m.read_at else "",
        "reactions": reactions.get(m.message_id, []),
    } for m in msgs]


def _thread_states(db: Session, driver_user_id: int, viewer_id: int) -> dict:
    """Latest read-ticks and reactions for the visible tail of a thread, so
    an open chat can update messages it already shows."""
    recent = crud.get_thread(db, driver_user_id, limit=100)
    return {str(m["id"]): {"read": m["read"], "read_time": m["read_time"], "reactions": m["reactions"]}
            for m in _serialize_messages(db, recent, viewer_id)}


def _driver_or_none(request: Request, db: Session):
    user = get_user_or_none(request, db)
    return user if (user and user.role == "Driver") else None


def _office_or_none(request: Request, db: Session):
    user = get_user_or_none(request, db)
    return user if (user and user.role != "Driver") else None


@app.get("/driver/messages", response_class=HTMLResponse)
def driver_messages_page(request: Request, order: int = 0, db: Session = Depends(db_dependency)):
    user = _driver_or_none(request, db)
    if not user:
        return RedirectResponse("/driver/login", status_code=303)
    crud.mark_thread_read(db, user.user_id, reader_is_office=False)
    ref = db.get(models.Order, order) if order else None
    return templates.TemplateResponse(request, "driver_messages.html", {
        "user": user, "messages": _serialize_messages(db, crud.get_thread(db, user.user_id), user.user_id),
        "ref_order": ref, "reaction_emojis": crud.REACTION_EMOJIS,
    })


@app.post("/api/driver/messages")
def driver_send_message(request: Request, payload: dict = Body(...), db: Session = Depends(db_dependency)):
    user = _driver_or_none(request, db)
    if not user:
        return JSONResponse({"ok": False, "error": "Please log in again"}, status_code=401)
    try:
        msg = crud.send_message(db, user.user_id, str(payload.get("body") or ""), user.full_name,
                                from_office=False, order_id=int(payload.get("order_id") or 0) or None)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, "message": _serialize_messages(db, [msg], user.user_id)[0]}


@app.get("/api/driver/messages")
def driver_poll_messages(request: Request, after: int = 0, db: Session = Depends(db_dependency)):
    """Called by the open chat page: new messages (marked read) plus the
    latest ticks/reactions for what's already on screen."""
    user = _driver_or_none(request, db)
    if not user:
        return JSONResponse({"messages": [], "states": {}}, status_code=401)
    msgs = crud.get_thread(db, user.user_id, after_id=after)
    crud.mark_thread_read(db, user.user_id, reader_is_office=False)
    return {"messages": _serialize_messages(db, msgs, user.user_id), "states": _thread_states(db, user.user_id, user.user_id)}


@app.post("/api/driver/messages/{message_id}/react")
def driver_react(message_id: int, request: Request, payload: dict = Body(...), db: Session = Depends(db_dependency)):
    user = _driver_or_none(request, db)
    if not user:
        return JSONResponse({"ok": False, "error": "Please log in again"}, status_code=401)
    try:
        crud.toggle_reaction(db, message_id, user.user_id, str(payload.get("emoji") or ""), only_driver_id=user.user_id)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, "states": _thread_states(db, user.user_id, user.user_id)}


@app.get("/api/driver/messages/unread")
def driver_unread_messages(request: Request, db: Session = Depends(db_dependency)):
    user = _driver_or_none(request, db)
    if not user:
        return JSONResponse({"unread": 0}, status_code=401)
    return {"unread": crud.unread_for_driver(db, user.user_id)}


@app.get("/messages", response_class=HTMLResponse)
def office_messages_page(request: Request, driver: int = 0, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    conversations = crud.office_conversations(db)
    if not driver and conversations:
        driver = conversations[0]["driver"].user_id
    selected = next((c["driver"] for c in conversations if c["driver"].user_id == driver), None)
    thread = []
    if selected:
        crud.mark_thread_read(db, selected.user_id, reader_is_office=True)
        thread = _serialize_messages(db, crud.get_thread(db, selected.user_id), user.user_id)
        conversations = crud.office_conversations(db)  # so the just-opened thread no longer shows unread
    return templates.TemplateResponse(request, "messages.html", {
        "user": user, "active": "messages", "conversations": conversations,
        "selected": selected, "messages": thread, "reaction_emojis": crud.REACTION_EMOJIS,
    })


@app.post("/api/office/messages")
def office_send_message(request: Request, payload: dict = Body(...), db: Session = Depends(db_dependency)):
    user = _office_or_none(request, db)
    if not user:
        return JSONResponse({"ok": False, "error": "Please log in again"}, status_code=401)
    try:
        msg = crud.send_message(db, int(payload.get("driver_id") or 0), str(payload.get("body") or ""),
                                user.full_name, from_office=True)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, "message": _serialize_messages(db, [msg], user.user_id)[0]}


@app.post("/api/office/messages/broadcast")
def office_broadcast(request: Request, payload: dict = Body(...), db: Session = Depends(db_dependency)):
    user = _office_or_none(request, db)
    if not user:
        return JSONResponse({"ok": False, "error": "Please log in again"}, status_code=401)
    try:
        sent = crud.send_broadcast(db, str(payload.get("body") or ""), user.full_name)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, "sent": len(sent)}


@app.get("/api/office/messages")
def office_poll_messages(request: Request, driver: int, after: int = 0, db: Session = Depends(db_dependency)):
    user = _office_or_none(request, db)
    if not user:
        return JSONResponse({"messages": [], "states": {}}, status_code=401)
    msgs = crud.get_thread(db, driver, after_id=after)
    crud.mark_thread_read(db, driver, reader_is_office=True)
    return {"messages": _serialize_messages(db, msgs, user.user_id), "states": _thread_states(db, driver, user.user_id)}


@app.post("/api/office/messages/{message_id}/react")
def office_react(message_id: int, request: Request, payload: dict = Body(...), db: Session = Depends(db_dependency)):
    user = _office_or_none(request, db)
    if not user:
        return JSONResponse({"ok": False, "error": "Please log in again"}, status_code=401)
    try:
        crud.toggle_reaction(db, message_id, user.user_id, str(payload.get("emoji") or ""))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    msg = db.get(models.Message, message_id)
    return {"ok": True, "states": _thread_states(db, msg.driver_user_id, user.user_id)}


@app.get("/api/notifications/messages")
def notifications_messages(request: Request, after: int = -1, db: Session = Depends(db_dependency)):
    """Office badge + toast: unread count always; new driver messages since
    `after` (omit it on first call to just learn the latest id)."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return JSONResponse({"unread": 0, "last_id": 0, "new": []}, status_code=401)
    latest = crud.latest_message_id(db)
    new = []
    if after >= 0:
        new = [{"id": m.message_id, "driver_id": m.driver_user_id, "driver": m.sender_name, "body": m.body[:120]}
               for m in crud.driver_messages_after(db, after)]
    per_driver = crud.unread_by_driver(db)
    return {"unread": sum(per_driver.values()), "per_driver": {str(k): v for k, v in per_driver.items()},
            "last_id": latest, "new": new}


# --- drop updates (driver changed the delivered quantity) ----------------------------------

@app.get("/drop-updates", response_class=HTMLResponse)
def drop_updates_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "drop_updates.html", {
        "user": user, "active": "drop-updates",
        "open_items": crud.open_adjustments(db),
        "done_items": crud.recent_acknowledged_adjustments(db),
        "diff": crud.adjustment_difference,
        "extra_open": crud.open_extra_work(db), "extra_done": crud.recent_acknowledged_extra_work(db),
    })


@app.post("/drop-updates/{adjustment_id}/acknowledge")
def drop_updates_acknowledge(request: Request, adjustment_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.acknowledge_adjustment(db, adjustment_id, user.full_name)
    return RedirectResponse("/drop-updates", status_code=303)


@app.post("/drop-updates/{adjustment_id}/retry-invoice")
def drop_updates_retry_invoice(request: Request, adjustment_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.retry_adjustment_invoice(db, adjustment_id)
    return RedirectResponse("/drop-updates", status_code=303)


@app.get("/api/notifications/drop-updates")
def notifications_drop_updates(request: Request, since: str = "", db: Session = Depends(db_dependency)):
    """Powers the sidebar badge (open count) and the pop-up toast for any
    drop update raised since the page loaded."""
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return JSONResponse({"open": 0, "new": []}, status_code=401)
    new = []
    if since:
        try:
            new = crud.adjustments_since(db, datetime.fromisoformat(since))
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid 'since' timestamp")
    return {
        "open": len(crud.open_adjustments(db)),
        "new": [{
            "order_number": a.order.order_number, "customer_name": a.order.customer.display_name,
            "old": str(a.old_quantity), "new": str(a.new_quantity), "unit": a.unit,
            "difference": str(crud.adjustment_difference(a)), "created_at": tz.utc_iso(a.created_at),
        } for a in new],
    }


# --- sales reports -----------------------------------------------------------------------

@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, date_from: str = "", date_to: str = "", db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    today = date.today()
    date_from = date_from or (today - timedelta(days=7)).isoformat()
    date_to = date_to or today.isoformat()
    return templates.TemplateResponse(request, "reports.html", {
        "user": user, "active": "reports",
        "report": crud.sales_report(db, date_from, date_to),
    })


@app.get("/reports/export.csv")
def reports_export_csv(request: Request, date_from: str, date_to: str, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    import csv
    import io
    report = crud.sales_report(db, date_from, date_to)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Order number", "Date", "Customer", "Project", "Subtotal", "Tax", "Total"])
    for o in report["orders"]:
        writer.writerow([o.order_number, o.requested_date, o.customer.display_name, o.project,
                          f"{o.subtotal:.2f}", f"{o.tax_total:.2f}", f"{o.total:.2f}"])
    writer.writerow([])
    writer.writerow(["", "", "", "TOTAL", f"{report['subtotal']:.2f}", f"{report['tax_total']:.2f}", f"{report['total']:.2f}"])
    filename = f"Sales_Report_{date_from}_to_{date_to}.csv"
    return Response(content=buf.getvalue(), media_type="text/csv",
                     headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/reports/export.pdf")
def reports_export_pdf(request: Request, date_from: str, date_to: str, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    report = crud.sales_report(db, date_from, date_to)
    pdf_bytes = report_pdf.generate_sales_report_pdf(report, LOGO_PATH)
    filename = f"Sales_Report_{date_from}_to_{date_to}.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf",
                     headers={"Content-Disposition": f'inline; filename="{filename}"'})


# --- Xero ------------------------------------------------------------------------------

@app.get("/xero", response_class=HTMLResponse)
def xero_page(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(request, "xero.html", {
        "user": user, "active": "xero", "connection": crud.get_xero_connection(db),
        "configured": bool(XERO_CLIENT_ID and XERO_CLIENT_SECRET),
    })


@app.get("/xero/connect")
def xero_connect(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    if not (XERO_CLIENT_ID and XERO_CLIENT_SECRET):
        raise HTTPException(status_code=400, detail="XERO_CLIENT_ID / XERO_CLIENT_SECRET aren't set yet")
    state = signer.dumps({"user_id": user.user_id})
    url = xero_client.build_authorize_url(XERO_CLIENT_ID, XERO_REDIRECT_URI, state)
    return RedirectResponse(url, status_code=303)


@app.get("/xero/callback")
def xero_callback(request: Request, code: str = "", state: str = "", error: str = "",
                   db: Session = Depends(db_dependency)):
    if error:
        return RedirectResponse(f"/xero?error={error}", status_code=303)
    try:
        data = signer.loads(state)
    except BadSignature:
        raise HTTPException(status_code=400, detail="Invalid state — please try connecting again")
    user = db.get(models.AppUser, data.get("user_id"))
    if not user:
        raise HTTPException(status_code=401, detail="Not signed in")

    tokens = xero_client.exchange_code_for_tokens(XERO_CLIENT_ID, XERO_CLIENT_SECRET, code, XERO_REDIRECT_URI)
    tenants = xero_client.get_connected_tenants(tokens["access_token"])
    tenant = tenants[0] if tenants else {"tenantId": "", "tenantName": ""}
    crud.save_xero_connection(
        db, tenant["tenantId"], tenant.get("tenantName", ""),
        xero_client.tokens_to_row_fields(tokens), user.full_name,
    )
    return RedirectResponse("/xero", status_code=303)


@app.post("/xero/disconnect")
def xero_disconnect(request: Request, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.disconnect_xero(db)
    return RedirectResponse("/xero", status_code=303)



@app.get("/driver/login", response_class=HTMLResponse)
def driver_login_page(request: Request, next: str = "", db: Session = Depends(db_dependency)):
    user = get_user_or_none(request, db)
    if user:
        safe_next = next if next.startswith("/driver/") else "/driver"
        return RedirectResponse(safe_next if user.role == "Driver" else "/", status_code=303)
    return templates.TemplateResponse(request, "driver_login.html", {
        "user": None, "drivers": crud.list_drivers(db), "next": next,
    })


@app.post("/driver/login")
def driver_login_submit(request: Request, username: str = Form(...), pin: str = Form(...),
                         next: str = Form(""), db: Session = Depends(db_dependency)):
    user = crud.authenticate(db, username, pin)
    if not user or user.role != "Driver":
        return templates.TemplateResponse(request, "driver_login.html", {
            "user": None, "drivers": crud.list_drivers(db), "error": "Incorrect PIN — try again", "next": next,
        }, status_code=401)
    token = signer.dumps({"user_id": user.user_id})
    # Only ever redirect within our own /driver/... routes — never follow an
    # arbitrary external "next" value from a URL.
    destination = next if next.startswith("/driver/") else "/driver"
    response = RedirectResponse(destination, status_code=303)
    response.set_cookie("session", token, httponly=True, samesite="lax")
    return response


@app.get("/driver", response_class=HTMLResponse)
def driver_dashboard(request: Request, db: Session = Depends(db_dependency)):
    user = get_user_or_none(request, db)
    if not user:
        return RedirectResponse("/driver/login", status_code=303)
    from . import tz as _tz
    uk_today = _tz.to_uk(datetime.now(timezone.utc)).date()
    tomorrow = uk_today + timedelta(days=1)
    all_jobs = crud.deliveries_for_driver(db, user.user_id)
    all_tasks = crud.entries_for_driver(db, user.user_id, uk_today)
    return templates.TemplateResponse(request, "driver_dashboard.html", {
        "user": user, "jobs": all_jobs,
        "now_jobs": [j for j in all_jobs if j.scheduled_date != tomorrow],
        "tomorrow": tomorrow,
        "tomorrow_jobs": [j for j in all_jobs if j.scheduled_date == tomorrow],
        "tomorrow_tasks": [t for t in all_tasks if t.entry_date == tomorrow],
        "checked_in_today": crud.driver_has_checked_in_today(db, user.user_id),
        "vapid_public_key": push_client.VAPID_PUBLIC_KEY if push_client.is_configured() else "",
        "tasks": [t for t in all_tasks if t.entry_date != tomorrow],
    })


# --- driver push notifications ---------------------------------------------------------
# Lets a driver opt in to real OS-level alerts ("New job assigned") on
# whichever device they're using, even when the app isn't open. One
# subscription per device/browser — see models.PushSubscription.

@app.post("/api/driver/push-subscribe")
def driver_push_subscribe(request: Request, payload: dict = Body(...), db: Session = Depends(db_dependency)):
    user = get_user_or_none(request, db)
    if not user:
        return JSONResponse({"error": "Not logged in"}, status_code=401)
    endpoint = payload.get("endpoint", "")
    keys = payload.get("keys", {})
    if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
        return JSONResponse({"error": "Incomplete subscription"}, status_code=400)
    crud.save_push_subscription(db, user.user_id, endpoint, keys["p256dh"], keys["auth"])
    return JSONResponse({"ok": True})


@app.post("/api/push/test")
def push_test(request: Request, db: Session = Depends(db_dependency)):
    """'Send me a test notification' — for checking desktop notifications work."""
    user = get_user_or_none(request, db)
    if not user:
        return JSONResponse({"error": "Not logged in"}, status_code=401)
    return {"devices": crud.send_test_push(db, user.user_id)}


@app.post("/api/driver/push-unsubscribe")
def driver_push_unsubscribe(request: Request, payload: dict = Body(...), db: Session = Depends(db_dependency)):
    user = get_user_or_none(request, db)
    if not user:
        return JSONResponse({"error": "Not logged in"}, status_code=401)
    crud.remove_push_subscription(db, payload.get("endpoint", ""))
    return JSONResponse({"ok": True})


# --- clocking in/out: scan the QR code at base, tap your name, enter your PIN ----------------
# Clocking is ONLY possible through this page, which lives at the clock point's
# secret address (printed as a QR code at the yard) — the driver app itself has
# no clock in/out. Every action re-checks the driver's PIN server-side. Driving
# hours are no longer collected here: they come from the tachograph.

def _kiosk_point_or_404(db: Session, token: str) -> models.ClockPoint:
    point = crud.get_clock_point_by_token(db, token)
    if not point or not point.active:
        raise HTTPException(status_code=404, detail="This clock-in address isn't recognised — check with the office.")
    return point


def _kiosk_status(db: Session, driver_id: int) -> dict:
    shift = crud.get_active_time_entry(db, driver_id)
    return {"state": "on_shift" if shift else "out", "since": crud_uk_time(shift.started_at) if shift else ""}


def crud_uk_time(value) -> str:
    return tz.uk_time_str(value)


@app.get("/driver/clock/{token}", response_class=HTMLResponse)
def driver_clock_page(token: str, request: Request, db: Session = Depends(db_dependency)):
    point = _kiosk_point_or_404(db, token)
    return templates.TemplateResponse(request, "driver_clock.html", {
        "user": None, "clock_point": point, "drivers": crud.list_drivers(db),
        "states": crud.driver_kiosk_states(db),
    })


@app.get("/driver/clock/{token}/manifest.json")
def kiosk_manifest(token: str, db: Session = Depends(db_dependency)):
    """Install manifest for the base-tablet kiosk, so the installed icon opens
    this kiosk page (not the driver login)."""
    point = _kiosk_point_or_404(db, token)
    url = f"/driver/clock/{token}"
    return JSONResponse({
        "name": f"Tiger One Clock — {point.name}",
        "short_name": "Tiger Clock",
        "start_url": url,
        "scope": url,
        "display": "standalone",
        "orientation": "any",
        "background_color": "#17191C",
        "theme_color": "#17191C",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        ],
    }, media_type="application/manifest+json")


@app.get("/driver/clock/{token}/states")
def driver_clock_states(token: str, db: Session = Depends(db_dependency)):
    _kiosk_point_or_404(db, token)
    return {str(k): v for k, v in crud.driver_kiosk_states(db).items()}


@app.post("/driver/clock/{token}/verify")
def driver_clock_verify(token: str, driver_id: int = Form(...), pin: str = Form(""),
                        db: Session = Depends(db_dependency)):
    _kiosk_point_or_404(db, token)
    try:
        driver = crud.verify_kiosk_pin(db, driver_id, pin)
    except (PermissionError, ValueError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
    return {"ok": True, "name": driver.full_name, **_kiosk_status(db, driver_id)}


@app.post("/driver/clock/{token}/action")
def driver_clock_action(token: str, driver_id: int = Form(...), pin: str = Form(""), action: str = Form(...),
                        db: Session = Depends(db_dependency)):
    point = _kiosk_point_or_404(db, token)
    try:
        driver = crud.verify_kiosk_pin(db, driver_id, pin)
        first = driver.full_name.split(" ")[0]
        if action == "clock_in":
            if crud.get_active_time_entry(db, driver_id):
                raise ValueError("You're already clocked in")
            crud.start_activity(db, driver_id, "On Shift", clock_point_id=point.clock_point_id, source="pin_kiosk")
            message = f"Clocked in — have a good one, {first}"
        elif action == "clock_out":
            if not crud.get_active_time_entry(db, driver_id):
                raise ValueError("You're not clocked in")
            crud.clock_out(db, driver_id)
            message = f"Clocked out — see you next time, {first}"
        else:
            raise ValueError("Unknown action")
    except PermissionError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    return {"ok": True, "message": message}


# --- driver vehicle check (daily walkaround, DVSA-style) ---------------------------------

@app.get("/driver/vehicle-check", response_class=HTMLResponse)
def driver_vehicle_check_page(request: Request, db: Session = Depends(db_dependency)):
    if not VEHICLE_CHECKS_ENABLED:
        return RedirectResponse("/driver", status_code=303)
    user = get_user_or_none(request, db)
    if not user:
        return RedirectResponse("/driver/login", status_code=303)
    return templates.TemplateResponse(request, "driver_vehicle_check.html", {
        "user": user, "vehicles": crud.list_vehicles(db), "checklist": crud.WALKAROUND_CHECKLIST,
    })


@app.post("/driver/vehicle-check/submit")
async def driver_vehicle_check_submit(request: Request, db: Session = Depends(db_dependency)):
    if not VEHICLE_CHECKS_ENABLED:
        return RedirectResponse("/driver", status_code=303)
    user = get_user_or_none(request, db)
    if not user:
        return RedirectResponse("/driver/login", status_code=303)
    form = await request.form()
    vehicle_id = int(form["vehicle_id"])
    all_keys = [key for group in crud.WALKAROUND_CHECKLIST for key, _ in group["checks"]]
    items = {key: form.get(key, "defect") for key in all_keys}  # unticked = treated as needing attention

    signature = form.get("signature")
    sig_name = ""
    if signature is not None and hasattr(signature, "file"):
        sig_name = f"{uuid.uuid4().hex}.png"
        (UPLOAD_DIR / sig_name).write_bytes(signature.file.read())

    crud.save_vehicle_check(
        db, user.user_id, vehicle_id, items,
        defect_notes=form.get("defect_notes", ""), signed_by=user.full_name, signature_path=sig_name,
    )
    return RedirectResponse("/driver", status_code=303)


# --- driver-facing page: no login, just the link (POD + tracking) ------------------------

@app.get("/d/{token}", response_class=HTMLResponse)
def driver_page(token: str, request: Request, db: Session = Depends(db_dependency)):
    delivery = crud.get_delivery_by_token(db, token)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery link not found")
    return templates.TemplateResponse(request, "delivery.html", {
        "delivery": delivery, "order": delivery.order, "token": token,
        "extras_json": json.dumps([_extra_json(e) for e in delivery.extras]).replace("<", "\\u003c"), "extra_terms": crud.EXTRA_WORK_TERMS,
        "extra_options": crud.extra_work_options(db), "extra_drops": crud.pending_extra_deliveries(db, delivery),
        "extra_drops_json": json.dumps([{"description": d["description"], "unit": d["unit"], "extra": f"{float(d['extra']):g}"} for d in crud.pending_extra_deliveries(db, delivery)]).replace("<", "\\u003c"),
    })


@app.post("/api/deliveries/{token}/quantities")
def update_drop_quantities(token: str, payload: dict = Body(...), db: Session = Depends(db_dependency)):
    """Driver reports the actual quantity dropped. Updates the order (and
    invoice) automatically and flags it for the office."""
    delivery = crud.get_delivery_by_token(db, token)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery link not found")
    try:
        adjustments = crud.adjust_delivered_quantities(
            db, delivery, payload.get("quantities") or {}, str(payload.get("reason") or ""),
            delivery.driver_name or "Driver",
        )
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    order = delivery.order
    # Deliberately no money figures here — drivers don't see prices.
    return {
        "ok": True, "changed": bool(adjustments),
        "lines": [{"item_id": i.order_item_id, "quantity": str(i.quantity), "unit": i.unit} for i in order.items],
    }


@app.post("/api/deliveries/{token}/extras")
def add_extra(token: str, payload: dict = Body(...), db: Session = Depends(db_dependency)):
    delivery = crud.get_delivery_by_token(db, token)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery link not found")
    try:
        crud.add_extra_work(db, delivery, str(payload.get("description") or ""), payload.get("quantity"),
                            str(payload.get("unit") or ""), payload.get("product_id"), delivery.driver_name or "Driver")
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return _extras_state(db, delivery)


@app.delete("/api/deliveries/{token}/extras/{extra_id}")
def remove_extra(token: str, extra_id: int, db: Session = Depends(db_dependency)):
    delivery = crud.get_delivery_by_token(db, token)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery link not found")
    try:
        crud.remove_extra_work(db, delivery, extra_id)
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return _extras_state(db, delivery)


@app.get("/api/deliveries/{token}/extras-state")
def extras_state(token: str, db: Session = Depends(db_dependency)):
    delivery = crud.get_delivery_by_token(db, token)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery link not found")
    return _extras_state(db, delivery)


def _extras_state(db, delivery) -> dict:
    return {"ok": True, "extras": [_extra_json(e) for e in delivery.extras],
            "drops": [{"description": d["description"], "unit": d["unit"], "extra": f"{float(d['extra']):g}"}
                      for d in crud.pending_extra_deliveries(db, delivery)]}


def _extra_json(e) -> dict:
    return {"id": e.extra_id, "description": e.description,
            "quantity": (f"{float(e.quantity):g}" if e.quantity is not None else ""), "unit": e.unit,
            "accepted": bool(e.accepted_at)}


@app.post("/drop-updates/extra/{extra_id}/acknowledge")
def extra_acknowledge(request: Request, extra_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    crud.acknowledge_extra_work(db, extra_id, user.full_name)
    return RedirectResponse("/drop-updates", status_code=303)


@app.post("/api/deliveries/{token}/ping")
def ping(token: str, latitude: float = Form(...), longitude: float = Form(...),
         db: Session = Depends(db_dependency)):
    delivery = crud.get_delivery_by_token(db, token)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery link not found")
    crud.record_ping(db, delivery, latitude, longitude)
    return {"ok": True}


@app.post("/api/deliveries/{token}/pod")
def submit_pod(
    token: str, signed_by: str = Form(...),
    latitude: Optional[float] = Form(None), longitude: Optional[float] = Form(None),
    signature: UploadFile = File(...), photo: Optional[UploadFile] = File(None),
    accept_extras: str = Form(""),
    db: Session = Depends(db_dependency),
):
    delivery = crud.get_delivery_by_token(db, token)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery link not found")
    if (crud.pending_extra_work(delivery) or crud.pending_extra_deliveries(db, delivery)) and accept_extras != "yes":
        return JSONResponse({"ok": False, "error": "The customer must accept the extra work before signing"}, status_code=400)

    sig_name = f"{uuid.uuid4().hex}.png"
    (UPLOAD_DIR / sig_name).write_bytes(signature.file.read())
    photo_name = ""
    if photo is not None and photo.filename:
        photo_name = f"{uuid.uuid4().hex}_{photo.filename}"
        (UPLOAD_DIR / photo_name).write_bytes(photo.file.read())

    crud.record_pod(db, delivery, signed_by, sig_name, photo_name, latitude, longitude, accepted_extras=(accept_extras == "yes"))
    return {"ok": True}


@app.get("/d/{token}/pod.pdf")
def download_pod_by_token(token: str, db: Session = Depends(db_dependency)):
    """No login needed — same principle as the delivery link itself: whoever
    has the link can view/download that one delivery's signed POD."""
    delivery = crud.get_delivery_by_token(db, token)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery link not found")
    if delivery.status != "Delivered":
        raise HTTPException(status_code=409, detail="This delivery hasn't been signed off yet")
    pdf_bytes = pod_pdf.generate_pod_pdf(delivery, UPLOAD_DIR, LOGO_PATH)
    filename = f"POD_{delivery.order.order_number.replace(' ', '_')}.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf",
                     headers={"Content-Disposition": f'inline; filename="{filename}"'})


@app.get("/api/deliveries/{delivery_id}/pod.pdf")
def download_pod_office(request: Request, delivery_id: int, db: Session = Depends(db_dependency)):
    user = require_office_user(request, db)
    if isinstance(user, RedirectResponse):
        return user
    delivery = crud.get_delivery(db, delivery_id)
    if not delivery:
        raise HTTPException(status_code=404, detail="Delivery not found")
    if delivery.status != "Delivered":
        raise HTTPException(status_code=409, detail="This delivery hasn't been signed off yet")
    pdf_bytes = pod_pdf.generate_pod_pdf(delivery, UPLOAD_DIR, LOGO_PATH)
    filename = f"POD_{delivery.order.order_number.replace(' ', '_')}.pdf"
    return Response(content=pdf_bytes, media_type="application/pdf",
                     headers={"Content-Disposition": f'inline; filename="{filename}"'})
