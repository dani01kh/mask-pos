"""
server.py - MaskPOS local network server (FastAPI)

This is the "host" process. All PCs connect to this server so they share ONE database (pos.db).

Run manually:
  python server.py --host 0.0.0.0 --port 8000

Or use Host mode inside the app (backend.py starts this server automatically).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import hashlib
import hmac
import secrets
import time

# Ensure server uses a persistent working directory (next to EXE when frozen)
# Allow parent to override via MASKPOS_DATA_DIR for consistent host/shared DB.
from pathlib import Path

def data_dir() -> Path:
    env = os.environ.get("MASKPOS_DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()

    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent

    return Path(__file__).resolve().parent

BASE_DIR = data_dir()
DB_PATH = BASE_DIR / "pos.db"

# Ensure dir exists and start in BASE_DIR; also export MASKPOS_DATA_DIR for child processes
try:
    os.makedirs(BASE_DIR, exist_ok=True)
    os.chdir(BASE_DIR)
    os.environ["MASKPOS_DATA_DIR"] = str(BASE_DIR)
except Exception:
    pass

from typing import List
from return_policy import normalize_return_window_days

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import pos_security as security
import pos_storage
import pos_offers

import pos_logic as L  # single source of truth for DB schema + logic
try:
    import supabase_sync
except Exception:
    supabase_sync = None

# Force pos_logic to use the same DB file as the server (pos.db next to the EXE).
# Different builds of pos_logic may look for different knobs, so we try several safely.
try:
    os.environ["MASKPOS_DB_PATH"] = str(DB_PATH)
except Exception:
    pass

try:
    if hasattr(L, "set_db_path"):
        L.set_db_path(str(DB_PATH))
except Exception:
    pass

for _attr in ("DB_PATH", "DB_FILE", "DB_FILENAME", "DB", "DBNAME", "DB_NAME", "SQLITE_PATH"):
    try:
        if hasattr(L, _attr):
            setattr(L, _attr, str(DB_PATH))
    except Exception:
        pass


app = FastAPI(title="MaskPOS Server", version="1.0")

_AUTH_LOCK = threading.Lock()
_CHALLENGES = {}
_MANAGER_SESSIONS = {}
_CASHIER_WRITES = {
    "/sales/create", "/returns/create", "/bons/create", "/customers/upsert",
    "/products/quick/resolve",
    "/partial-payments/collect", "/partial-payments/reverse",
    "/shifts/open", "/shifts/close", "/shifts/close_with_takeout", "/cash_movements/record",
    "/employees/verify_pin", "/auth/challenge", "/auth/manager",
    "/analytics/send_daily_report_whatsapp", "/analytics/send_daily_report_email",
    "/inventory/tools/save_view", "/inventory/tools/delete_view", "/inventory/tools/save_count_draft", "/assistant/report",
}


@app.middleware("http")
async def authorize_request(request: Request, call_next):
    if request.url.path == "/health" and request.method == "GET":
        return await call_next(request)
    acknowledgment = os.environ.get("MASKPOS_UPDATE_ACK_PATH", "")
    if acknowledgment and request.method not in {"GET", "HEAD"}:
        try:
            state = json.loads((Path(acknowledgment).parent / "result.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            state = {}
        if state.get("state") != "success":
            return JSONResponse({"detail": "The Host update is completing. Retry shortly."}, status_code=503)
    expected = security.device_token(BASE_DIR, create=True)
    supplied = request.headers.get("authorization", "")
    if not hmac.compare_digest(supplied, "Bearer " + expected):
        return JSONResponse({"detail": "Host access key is missing or invalid. Pair this terminal in Settings."}, status_code=401)
    if ((request.method not in {"GET", "HEAD"} and request.url.path not in _CASHIER_WRITES)
            or request.url.path == "/debug/db_test"):
        session = request.headers.get("x-maskpos-manager", "")
        with _AUTH_LOCK:
            now = time.monotonic()
            expired = [key for key, value in _MANAGER_SESSIONS.items() if value[0] <= now]
            for key in expired:
                _MANAGER_SESSIONS.pop(key, None)
            entry = _MANAGER_SESSIONS.get(session)
        if not entry or entry[1] != security.manager_material(BASE_DIR)[1]:
            return JSONResponse({"detail": "Manager authorization is required. Reopen the manager screen."}, status_code=403)
    return await call_next(request)


@app.post("/auth/challenge")
def manager_challenge():
    salt, digest = security.manager_material(BASE_DIR)
    if not salt or not digest:
        raise HTTPException(503, "Set up the manager password on the Host PC first.")
    if not security.attempt_allowed("manager"):
        raise HTTPException(429, "Too many failed manager attempts. Try again in five minutes.")
    challenge = secrets.token_urlsafe(32)
    with _AUTH_LOCK:
        now = time.monotonic()
        for key in list(_CHALLENGES):
            if _CHALLENGES[key] <= now:
                _CHALLENGES.pop(key, None)
        if len(_CHALLENGES) >= 100:
            raise HTTPException(429, "Too many pending authorizations.")
        _CHALLENGES[challenge] = now + 30
    return {"challenge": challenge, "salt": salt, "rounds": security.ROUNDS}


class ManagerProofIn(BaseModel):
    challenge: str
    proof: str


@app.post("/auth/manager")
def manager_authorize(proof: ManagerProofIn):
    if not security.attempt_allowed("manager"):
        raise HTTPException(429, "Too many failed manager attempts.")
    with _AUTH_LOCK:
        expires = _CHALLENGES.pop(proof.challenge, 0)
    _, digest = security.manager_material(BASE_DIR)
    expected = hmac.new(digest.encode(), proof.challenge.encode(), hashlib.sha256).hexdigest()
    ok = expires > time.monotonic() and bool(digest) and hmac.compare_digest(expected, proof.proof)
    security.record_attempt("manager", ok)
    if not ok:
        raise HTTPException(403, "Manager authorization failed.")
    session = secrets.token_urlsafe(32)
    with _AUTH_LOCK:
        _MANAGER_SESSIONS[session] = (time.monotonic() + 900, digest)
    return {"ok": True, "session": session, "expires_in": 900}


@app.get("/health")
def health():
    # Extra fields help JOIN PCs discover/verify the correct host.
    import socket
    return {
        "ok": True,
        "service": "maskpos",
        "auth_required": True,
        "api_version": 1,
        "name": os.environ.get("MASKPOS_HOSTNAME") or socket.gethostname() or "Host",
    }

@app.get('/debug/base_dir')
def debug_base_dir():
    # Helps the desktop app confirm it is talking to the correct host instance.
    return {
        'base_dir': str(BASE_DIR),
        'db_path': str(DB_PATH),
        'cwd': os.getcwd(),
        'frozen': bool(getattr(sys, 'frozen', False)),
    }



# ---------------- Pydantic models ----------------

class ProductAddIn(BaseModel):
    name: str
    category: str | None = ""
    brand: str | None = ""
    location: str | None = ""
    sell_price: float = 0.0
    stock_qty: int = 0
    low_stock_level: int = 0
    barcode: str | None = None
    cost_price: float = 0.0
    supplier: str | None = ""

class ProductUpdateIn(BaseModel):
    product_id: int
    name: str
    sell_price: float
    stock_qty: int
    low_stock_level: int
    location: str | None = ""
    category: str | None = ""
    brand: str | None = ""

class QuickProductIn(BaseModel):
    name: str
    sell_price: float
    barcode: str | None = None

class StockAdjustIn(BaseModel):
    product_id: int
    delta_qty: int
    reason: str = "Stock adjustment"
    movement_type: str = "ADJUSTMENT"
    reference_type: str = ""
    reference_id: str = ""
    employee_name: str = ""

class ProductDetailsIn(BaseModel):
    product_id: int
    cost_price: float = 0.0
    supplier: str = ""

class ProductDeleteIn(BaseModel):
    product_id: int

class ProductBarcodeIn(BaseModel):
    product_id: int
    barcode: str

class SaleCreateIn(BaseModel):
    cart_lines: List[dict]
    payment_method: str = "CASH"
    customer_name: str = ""
    order_discount_total: float = 0.0
    notes: str = ""
    customer_id: int | None = None
    customer_phone: str = ""
    loyalty_benefit_id: int | None = None
    loyalty_discount_pct: float = 0.0
    loyalty_discount_amount: float = 0.0
    loyalty_points_redeemed: int = 0
    loyalty_points_discount_amount: float = 0.0
    request_id: str | None = None
    partial_payment: dict | None = None


class BalancePaymentIn(BaseModel):
    sale_uid: str
    amount: float
    method: str
    request_id: str

class BalancePaymentReverseIn(BaseModel):
    sale_uid: str
    payment_request_id: str


class SaleDeleteIn(BaseModel):
    sale_id: int
    restore_stock: bool = True

class SaleVoidIn(BaseModel):
    sale_id: int
    reason: str
    voided_by: str = ""
    restore_stock: bool = True

class SalePaymentUpdateIn(BaseModel):
    sale_id: int
    payment_method: str = ""
    cash_amount: float | None = None
    whish_amount: float | None = None
    card_amount: float | None = None
    reason: str
    changed_by: str = ""

class CashMovementReverseIn(BaseModel):
    movement_id: int
    reason: str
    changed_by: str = ""

class ReturnCreateIn(BaseModel):
    original_sale_id: int
    returned_lines: List[dict]
    notes: str = ""

class CustomerUpsertIn(BaseModel):
    phone: str
    name: str = ""

class LoyaltyProgramIn(BaseModel):
    enrollment_enabled: bool = False
    spend_threshold: float = 100.0
    discount_pct: float = 10.0
    benefit_uses: int = 3
    benefit_days: int = 30
    program_type: str = "DISCOUNT"
    points_per_dollar: float = 1.0
    points_threshold: int = 100
    points_reward_value: float = 5.0
    points_min_purchase: float = 20.0
    points_max_redemption: float = 10.0
    points_expiry_days: int = 365
    points_spend_per_point: float = 1.0
    points_reward_uses: int = 1

class ReturnVoidIn(BaseModel):
    return_id: int
    notes: str = ""

class ReturnResetSaleIn(BaseModel):
    original_sale_id: int
    notes: str = ""

class BonCreateIn(BaseModel):
    return_id: int | None = None
    amount: float | None = None
    issued_by_name: str | None = ""
    signature_text: str | None = ""
    notes: str | None = ""

class BonVoidIn(BaseModel):
    code: str
    notes: str | None = ""

class EnsureEmployeeIn(BaseModel):
    name: str
    pin: str | None = ""

class DeactivateEmployeeIn(BaseModel):
    name: str

class EmployeePinIn(BaseModel):
    name: str
    pin: str | None = ""

class OpenShiftIn(BaseModel):
    opening_cash: float = 0.0
    notes: str | None = ""
    employee_name: str | None = ""
    opening_usd: float | None = None
    opening_lbp: float = 0.0
    lbp_per_usd: float | None = None

class CloseShiftIn(BaseModel):
    shift_id: int
    closing_cash: float = 0.0
    notes: str | None = ""
    closing_usd: float | None = None
    closing_lbp: float = 0.0
    lbp_per_usd: float | None = None


class CloseShiftWithTakeoutIn(CloseShiftIn):
    takeout_usd: float = 0.0
    takeout_lbp: float = 0.0
    employee_name: str | None = ""
    takeout_reason: str | None = "End of day close cash removed"
    takeout_notes: str | None = ""


class CashMovementIn(BaseModel):
    shift_id: int
    movement_type: str = "OUT"
    amount_usd: float = 0.0
    amount_lbp: float = 0.0
    reason: str
    employee_name: str | None = ""
    notes: str | None = ""
    lbp_per_usd: float | None = None

class OffersConfigIn(BaseModel):
    seasonal_sale_enabled: bool | None = None
    seasonal_sales_map: dict | None = None
    bundle_offers_enabled: bool | None = None
    bundle_offers_map: dict | None = None
    spin_wheel_prizes: list | None = None
    return_exchange_days: int | None = None


class OfferDefinitionIn(BaseModel):
    field: str
    key: str
    record: dict | None = None

class SendDailyReportEmailIn(BaseModel):
    day: str
    source: str = "manual"
    force: bool = False



# ---------------- Helpers ----------------

def _as_dict_row(x):
    if x is None:
        return None
    try:
        return dict(x)
    except Exception:
        return x

def _as_list(rows):
    return [dict(r) for r in (rows or [])]


def _config_path() -> Path:
    return BASE_DIR / "pos_config.json"


def _load_config() -> dict:
    return security.ConfigSnapshot(security.read_config(BASE_DIR))


def _save_config(cfg: dict) -> None:
    security.save_snapshot(BASE_DIR, cfg)


def _offers_config_payload() -> dict:
    cfg = _load_config()
    return {
        "seasonal_sale_enabled": bool(cfg.get("seasonal_sale_enabled", False)),
        "seasonal_sales_map": cfg.get("seasonal_sales_map") or {},
        "bundle_offers_enabled": bool(cfg.get("bundle_offers_enabled", True)),
        "bundle_offers_map": cfg.get("bundle_offers_map") or {},
        "mixed_bundle_offers": cfg.get("mixed_bundle_offers") or {},
        "catalog_groups": cfg.get("catalog_groups") or {},
        "spin_wheel_prizes": cfg.get("spin_wheel_prizes") or [],
        "return_exchange_days": normalize_return_window_days(cfg.get("return_exchange_days", 0)),
    }


def _cloud_enqueue(event_type: str, entity_type: str, entity_id=None, payload=None) -> None:
    if supabase_sync is None:
        return
    if os.environ.get("MASKPOS_DISABLE_HOST_CLOUD_SYNC", "").strip() == "1":
        return
    try:
        if not supabase_sync.cloud_configured():
            return
    except Exception:
        return
    try:
        supabase_sync.enqueue_event(BASE_DIR, event_type, entity_type, entity_id, payload or {})
    except Exception:
        pass


def _product_snapshot(product_id=None, barcode=None):
    try:
        row = None
        if barcode:
            row = L.find_product_by_barcode(str(barcode))
        elif product_id is not None:
            for r in L.list_products(""):
                try:
                    if int(r["id"]) == int(product_id):
                        row = r
                        break
                except Exception:
                    continue
        return dict(row) if row is not None else None
    except Exception:
        return None


def _sale_payload(sale_id, cart_lines=None, **extra):
    payload = {"sale_id": int(sale_id or 0)}
    payload.update(extra)
    if cart_lines is not None:
        payload["cart_lines"] = _cart_lines_with_product_barcodes(cart_lines)
    try:
        sale, items = L.get_sale_receipt_data(sale_id)
        payload["sale"] = dict(sale) if sale is not None else None
        payload["items"] = [dict(x) for x in (items or [])]
    except Exception:
        pass
    return payload


def _cart_lines_with_product_barcodes(cart_lines):
    """Add stable product identity before a LAN Host uploads sale events."""
    out = []
    for raw in cart_lines or []:
        line = dict(raw) if isinstance(raw, dict) else {}
        if line.get("product_id") and not line.get("barcode"):
            snap = _product_snapshot(product_id=line.get("product_id")) or {}
            if snap.get("barcode"):
                line["barcode"] = str(snap["barcode"])
        out.append(line)
    return out


def _employee_snapshot(employee_id=None, name=None):
    try:
        for r in L.list_employees(active_only=False):
            d = dict(r)
            if employee_id is not None and int(d.get("id") or 0) == int(employee_id):
                return d
            if name and str(d.get("name") or "").strip().lower() == str(name).strip().lower():
                return d
    except Exception:
        pass
    return None


def _shift_snapshot(shift_id):
    try:
        for r in L.list_shifts(500):
            d = dict(r)
            if int(d.get("id") or 0) == int(shift_id):
                return d
    except Exception:
        pass
    return None


def _cash_movement_snapshot(movement_id):
    try:
        rows = L.list_cash_movements(limit=1000) or []
        for r in rows:
            d = dict(r)
            if int(d.get("id") or 0) == int(movement_id):
                return d
    except Exception:
        pass
    return None


# ---------------- Shared config / offers ----------------

@app.get("/config/offers")
def api_get_offers_config():
    return _offers_config_payload()


@app.post("/config/offer-definition")
def api_save_offer_definition(offer: OfferDefinitionIn):
    try:
        records = pos_offers.save_definition(BASE_DIR, offer.field, offer.key, offer.record)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _cloud_enqueue("update", "config", "pos_config", _offers_config_payload())
    return {"items": records}


@app.post("/config/offers")
def api_set_offers_config(c: OffersConfigIn):
    cfg = _load_config()
    if c.seasonal_sale_enabled is not None:
        cfg["seasonal_sale_enabled"] = bool(c.seasonal_sale_enabled)
    if c.seasonal_sales_map is not None:
        cfg["seasonal_sales_map"] = c.seasonal_sales_map if isinstance(c.seasonal_sales_map, dict) else {}
    if c.bundle_offers_enabled is not None:
        cfg["bundle_offers_enabled"] = bool(c.bundle_offers_enabled)
    if c.bundle_offers_map is not None:
        cfg["bundle_offers_map"] = c.bundle_offers_map if isinstance(c.bundle_offers_map, dict) else {}
    if c.spin_wheel_prizes is not None:
        cfg["spin_wheel_prizes"] = c.spin_wheel_prizes if isinstance(c.spin_wheel_prizes, list) else []
    if c.return_exchange_days is not None:
        cfg["return_exchange_days"] = normalize_return_window_days(c.return_exchange_days, strict=True)
    _save_config(cfg)
    payload = _offers_config_payload()
    _cloud_enqueue("update", "config", "pos_config", payload)
    return {"ok": True, "config": payload}


# ---------------- Products ----------------

@app.post("/products/add")
def api_add_product(p: ProductAddIn):
    barcode = L.add_product(
        p.name,
        p.category or "",
        p.brand or "",
        p.sell_price,
        p.stock_qty,
        p.low_stock_level,
        p.barcode,
        p.location or "",
        p.cost_price,
        p.supplier or "",
    )
    snap = _product_snapshot(barcode=barcode)
    _cloud_enqueue("create", "product", (snap or {}).get("barcode") or barcode, snap or {
        "barcode": barcode,
        "name": p.name,
        "category": p.category or "",
        "brand": p.brand or "",
        "location": p.location or "",
        "sell_price": p.sell_price,
        "stock_qty": p.stock_qty,
        "low_stock_level": p.low_stock_level,
        "cost_price": p.cost_price,
        "supplier": p.supplier or "",
    })
    return {"barcode": barcode}

@app.get("/products/list")
def api_list_products(query: str = ""):
    rows = L.list_products(query)
    return {"items": _as_list(rows)}

@app.get("/products/by_barcode/{barcode}")
def api_find_by_barcode(barcode: str):
    row = L.find_product_by_barcode(barcode)
    return {"item": _as_dict_row(row)}

@app.get("/products/by_barcode_any/{barcode}")
def api_find_by_barcode_any(barcode: str):
    row = L.find_product_by_barcode_any(barcode)
    return {"item": _as_dict_row(row)}

@app.get("/products/quick")
def api_list_quick_products(query: str = "", include_deleted: int = 1):
    return {"items": _as_list(L.list_quick_products(query, bool(include_deleted)))}


@app.post("/products/quick/resolve")
def api_resolve_quick_product(p: QuickProductIn):
    try:
        product, created = L.add_product(
            p.name, category="Quick", sell_price=p.sell_price, barcode=p.barcode, reuse_quick=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if created:
        _cloud_enqueue("create", "product", product["barcode"], product)
    return {"item": product}

@app.get("/products/reorder-suggestions")
def api_reorder_suggestions(days: int = 30, target_days: int = 14, supplier: str = "", limit: int = 1000):
    return {"items": _as_list(L.reorder_suggestions(days, target_days, supplier, limit))}

@app.get("/products/{product_id}/sales")
def api_product_sales(product_id: int, limit: int = 200, include_voided: int = 1):
    return {"items": _as_list(L.list_product_sales(product_id, limit, bool(include_voided)))}

@app.get("/products/{product_id}/price-history")
def api_product_price_history(product_id: int, limit: int = 200):
    return {"items": _as_list(L.list_product_price_history(product_id, limit))}

@app.post("/products/update")
def api_update_product(p: ProductUpdateIn):
    L.update_product(p.product_id, p.name, p.sell_price, p.stock_qty, p.low_stock_level, p.location or "", p.category or "", p.brand or "")
    snap = _product_snapshot(product_id=p.product_id)
    _cloud_enqueue("update", "product", (snap or {}).get("barcode") or p.product_id, snap or {
        "product_id": p.product_id,
        "name": p.name,
        "sell_price": p.sell_price,
        "stock_qty": p.stock_qty,
        "low_stock_level": p.low_stock_level,
        "location": p.location or "",
        "category": p.category or "",
        "brand": p.brand or "",
    })
    return {"ok": True}

@app.post("/products/adjust_stock")
def api_adjust_stock(p: StockAdjustIn):
    ok = L.adjust_stock(
        p.product_id, p.delta_qty, p.reason, p.movement_type,
        p.reference_type, p.reference_id, p.employee_name,
    )
    if ok:
        snap = _product_snapshot(product_id=p.product_id) or {"product_id": p.product_id}
        snap["delta_qty"] = int(p.delta_qty or 0)
        _cloud_enqueue("adjust_stock", "product", snap.get("barcode") or p.product_id, snap)
    return {"ok": bool(ok)}

@app.post("/products/update_details")
def api_update_product_details(p: ProductDetailsIn):
    ok = L.update_product_details(p.product_id, p.cost_price, p.supplier)
    snap = _product_snapshot(product_id=p.product_id)
    if ok and snap:
        _cloud_enqueue("update", "product", snap.get("barcode") or p.product_id, snap)
    return {"ok": bool(ok)}

@app.get("/inventory/movements")
def api_inventory_movements(product_id: int | None = None, limit: int = 500):
    return {"items": _as_list(L.list_inventory_movements(product_id, limit))}

@app.post("/products/delete")
def api_delete_product(p: ProductDeleteIn):
    snap = _product_snapshot(product_id=p.product_id) or {"product_id": p.product_id}
    L.delete_product(p.product_id)
    snap["is_deleted"] = 1
    _cloud_enqueue("delete", "product", snap.get("barcode") or p.product_id, snap)
    return {"ok": True}

@app.post("/products/update_barcode")
def api_update_product_barcode(p: ProductBarcodeIn):
    before = _product_snapshot(product_id=p.product_id)
    try:
        ok = L.update_product_barcode(p.product_id, p.barcode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    snap = _product_snapshot(product_id=p.product_id)
    if ok and snap:
        old_barcode = str((before or {}).get("barcode") or "")
        new_barcode = str((snap or {}).get("barcode") or "")
        if old_barcode and new_barcode and old_barcode != new_barcode:
            retired = dict(before or {})
            retired["is_deleted"] = 1
            _cloud_enqueue("delete", "product", old_barcode, retired)
        _cloud_enqueue("update", "product", snap.get("barcode") or p.product_id, snap)
    return {"ok": bool(ok)}

@app.post("/products/restore")
def api_restore_product(p: ProductDeleteIn):
    try:
        ok = L.restore_product(p.product_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    snap = _product_snapshot(product_id=p.product_id)
    if ok and snap:
        _cloud_enqueue("update", "product", snap.get("barcode") or p.product_id, snap)
    return {"ok": bool(ok)}


# ---------------- Customers + loyalty ----------------

@app.get("/loyalty/program")
def api_get_loyalty_program():
    return L.get_loyalty_program()

@app.post("/loyalty/program")
def api_set_loyalty_program(p: LoyaltyProgramIn):
    try:
        program = L.set_loyalty_program(
            p.enrollment_enabled, p.spend_threshold, p.discount_pct,
            p.benefit_uses, p.benefit_days,
            p.program_type, p.points_per_dollar, p.points_threshold,
            p.points_reward_value, p.points_min_purchase,
            p.points_max_redemption, p.points_expiry_days,
            p.points_spend_per_point,
            p.points_reward_uses,
        )
        _cloud_enqueue("update", "loyalty_program", "1", program)
        return program
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@app.get("/customers/by-phone")
def api_customer_by_phone(phone: str):
    try:
        return {"customer": L.get_customer_by_phone(phone)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@app.post("/customers/upsert")
def api_upsert_customer(p: CustomerUpsertIn):
    try:
        customer = L.upsert_customer(p.phone, p.name)
        if supabase_sync is not None and supabase_sync.cloud_configured():
            supabase_sync.enqueue_customer_snapshot(pos_storage.current_connection(), BASE_DIR, customer["id"])
        return {"customer": customer}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@app.get("/customers")
def api_list_customers(query: str = "", active_only: int = 0, limit: int = 500):
    return {"items": L.list_customers(query, bool(active_only), limit)}

@app.get("/customers/{customer_id}/loyalty")
def api_customer_loyalty(customer_id: int):
    return L.get_customer_loyalty_status(customer_id)

@app.get("/customers/{customer_id}/analytics")
def api_customer_analytics(customer_id: int, sale_limit: int = 500):
    try:
        return L.get_customer_analytics(customer_id, sale_limit)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


class InventoryToolIn(BaseModel):
    args: list = []
    kwargs: dict = {}


class ReceiveStockIn(BaseModel):
    product_id: int
    quantity: int
    new_cost: float | None = None
    new_price: float | None = None
    note: str = "Stock received"
    employee_name: str = ""


@app.get("/inventory/tools/{operation}")
def inventory_tool_read(operation: str, arguments: str = "{}"):
    import inventory_tools
    if operation not in inventory_tools.READ_OPERATIONS:
        raise HTTPException(404, "Unsupported inventory operation")
    try:
        payload = InventoryToolIn(**json.loads(arguments))
        result = inventory_tools.call_on_host(operation, DB_PATH, payload.args, payload.kwargs)
        return {"result": result}
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc))


@app.post("/inventory/tools/{operation}")
def inventory_tool_write(operation: str, payload: InventoryToolIn):
    import inventory_tools
    if operation not in inventory_tools.WRITE_OPERATIONS:
        raise HTTPException(404, "Unsupported inventory operation")
    try:
        return {"result": inventory_tools.call_on_host(operation, DB_PATH, payload.args, payload.kwargs)}
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc))


@app.post("/inventory/receive")
def inventory_receive(payload: ReceiveStockIn):
    try:
        product = L.receive_stock(**payload.model_dump())
        _cloud_enqueue("update", "product", product["barcode"], product)
        return {"product": product}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/assistant/context")
def assistant_context(question: str):
    import ai_assistant
    import inventory_tools
    if len(question) > 8000:
        raise HTTPException(400, "The question is too long")
    with inventory_tools.host_execution():
        return {"context": ai_assistant.build_business_context(DB_PATH, question)}


class AssistantReportIn(BaseModel):
    args: dict


@app.post("/assistant/report")
def assistant_report(payload: AssistantReportIn):
    from ai_assistant import build_assistant_report
    import base64
    try:
        result = build_assistant_report(payload.args, DB_PATH, BASE_DIR / "reports")
        path = Path(result.pop("path"))
        if path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError("The report is too large to transfer. Use a shorter date range.")
        return result | {"filename": path.name, "content": base64.b64encode(path.read_bytes()).decode("ascii")}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


# ---------------- Sales ----------------

@app.post("/sales/create")
def api_create_sale(s: SaleCreateIn):
    try:
        sale_id = L.create_sale(
            s.cart_lines,
            s.payment_method,
            s.customer_name,
            s.order_discount_total,
            s.notes,
            s.customer_id,
            s.customer_phone,
            s.loyalty_benefit_id,
            s.loyalty_discount_pct,
            s.loyalty_discount_amount,
            s.loyalty_points_redeemed,
            s.loyalty_points_discount_amount,
            request_id=s.request_id, partial_payment=s.partial_payment,
        )
        _cloud_enqueue("create", "sale", sale_id, _sale_payload(
            sale_id,
            cart_lines=s.cart_lines,
            payment_method=s.payment_method,
            customer_name=s.customer_name,
            order_discount_total=s.order_discount_total,
            notes=s.notes,
            customer_id=s.customer_id,
            customer_phone=s.customer_phone,
            loyalty_benefit_id=s.loyalty_benefit_id,
            loyalty_discount_pct=s.loyalty_discount_pct,
            loyalty_discount_amount=s.loyalty_discount_amount,
            loyalty_points_redeemed=s.loyalty_points_redeemed,
            loyalty_points_discount_amount=s.loyalty_points_discount_amount,
        ))
        return {"sale_id": int(sale_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/sales/search")
def api_search_sales(query: str = "", include_voided: int = 1, limit: int = 200):
    return {"items": _as_list(L.search_sales(query, bool(include_voided), limit))}


@app.get("/checkout/{request_id}")
def api_checkout_result(request_id: str):
    return {"checkout": L.checkout_result(request_id), "partial_payments": True}


@app.get("/partial-payments")
def api_list_partial_payments(query: str = "", include_settled: bool = False):
    return {"items": L.list_partial_payments(query, include_settled)}


@app.post("/partial-payments/collect")
def api_collect_partial_payment(p: BalancePaymentIn):
    try:
        account, payment = L.collect_partial_payment(p.sale_uid, p.amount, p.method, p.request_id)
        if payment:
            _cloud_enqueue("create", "cash_movement", payment["id"], payment)
        return {"account": account}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@app.post("/partial-payments/reverse")
def api_reverse_partial_payment(p: BalancePaymentReverseIn):
    try:
        account, reversal = L.reverse_partial_payment(p.sale_uid, p.payment_request_id)
        if reversal:
            _cloud_enqueue("create", "cash_movement", reversal["id"], reversal)
        return {"account": account}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/sales/{sale_id}/receipt")
def api_sale_receipt(sale_id: int):
    sale, items = L.get_sale_receipt_data(sale_id)
    return {"sale": sale, "items": items}

@app.get("/sales/day")
def api_sales_day(day: str, limit: int = 500, include_voided: int = 0):
    rows = L.list_sales_for_day(day, limit, bool(include_voided))
    return {"items": _as_list(rows)}

@app.get("/sales/{sale_id}/detail")
def api_sale_detail(sale_id: int):
    sale, items = L.get_sale_detail(sale_id)
    return {"sale": sale, "items": items}

@app.get("/sales/{sale_id}/detail_with_returns")
def api_sale_detail_wr(sale_id: int):
    sale, items = L.get_sale_detail_with_returns(sale_id)
    return {"sale": sale, "items": items}

@app.get("/sales/by_receipt_scan")
def api_by_receipt_scan(scan: str):
    try:
        sale, items = L.get_sale_by_receipt_scan(scan)
        return {"sale": sale, "items": items}
    except ValueError as exc:
        raise HTTPException(409, str(exc))

@app.post("/sales/delete")
def api_delete_sale(d: SaleDeleteIn):
    sale_snapshot = None
    item_snapshot = []
    try:
        sale_snapshot, item_snapshot = L.get_sale_detail(d.sale_id)
        sale_snapshot = dict(sale_snapshot) if sale_snapshot is not None else None
        item_snapshot = [dict(x) for x in (item_snapshot or [])]
    except Exception:
        pass
    ok = L.delete_sale(d.sale_id, d.restore_stock)
    if ok:
        _cloud_enqueue("delete", "sale", d.sale_id, {
            "sale_id": int(d.sale_id or 0),
            "restore_stock": bool(d.restore_stock),
            "sale": sale_snapshot,
            "items": item_snapshot,
        })
    return {"ok": bool(ok)}

@app.post("/sales/void")
def api_void_sale(d: SaleVoidIn):
    try:
        ok = L.void_sale(d.sale_id, d.reason, d.voided_by, d.restore_stock)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if ok:
        sale, items = L.get_sale_detail(d.sale_id)
        _cloud_enqueue("void", "sale", d.sale_id, {
            "sale_id": int(d.sale_id), "reason": d.reason,
            "voided_by": d.voided_by, "restore_stock": bool(d.restore_stock),
            "sale": dict(sale) if sale else None,
            "items": [dict(x) for x in (items or [])],
        })
    return {"ok": bool(ok)}


@app.post("/sales/update_payment")
def api_update_sale_payment(d: SalePaymentUpdateIn):
    try:
        if d.cash_amount is not None or d.whish_amount is not None or d.card_amount is not None:
            result = L.update_sale_payment_split(
                d.sale_id,
                d.cash_amount or 0.0,
                d.whish_amount or 0.0,
                d.card_amount or 0.0,
                d.reason,
                d.changed_by,
            )
        else:
            result = L.update_sale_payment_method(
                d.sale_id,
                d.payment_method,
                d.reason,
                d.changed_by,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    sale, _items = L.get_sale_detail(d.sale_id)
    _cloud_enqueue("update_payment", "sale", d.sale_id, {
        "sale_id": int(d.sale_id),
        "payment_method": str((result or {}).get("new_payment_method") or d.payment_method or "").strip().upper(),
        "cash_amount": d.cash_amount,
        "whish_amount": d.whish_amount,
        "card_amount": d.card_amount,
        "reason": str(d.reason or ""),
        "changed_by": str(d.changed_by or ""),
        "sale": dict(sale) if sale else None,
        "result": dict(result or {}),
    })
    return {"ok": True, "result": result}


# ---------------- Returns ----------------

@app.post("/returns/create")
def api_create_return(r: ReturnCreateIn):
    try:
        rid, total = L.create_return(r.original_sale_id, r.returned_lines, r.notes or "")
        validated_lines = r.returned_lines
        saved_return = {}
        try:
            saved_return, validated_lines = L.get_return_detail(rid)
        except Exception:
            pass
        credit_amount = float(saved_return.get("credit_refund", total) or 0.0)
        _cloud_enqueue("create", "return", rid, {
            "return_id": int(rid or 0),
            "original_sale_id": int(r.original_sale_id or 0),
            "original_sale": dict(L.get_sale_receipt_data(r.original_sale_id)[0]),
            "returned_lines": validated_lines,
            "notes": saved_return.get("notes", r.notes or ""),
            "expected_total": float(total or 0.0),
            "credit_refund": credit_amount,
        })
        return {"return_id": int(rid), "total_return_amount": float(total), "credit_refund": credit_amount}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/sales/{sale_id}/returns")
def api_sale_returns(sale_id: int, include_voided: int = 0):
    return {"items": _as_list(L.list_returns_for_sale(sale_id, bool(include_voided)))}

@app.get("/returns/recent")
def api_recent_returns(limit: int = 20, include_voided: int = 0):
    return {"items": _as_list(L.list_recent_returns(limit, bool(include_voided)))}

@app.post("/returns/void")
def api_void_return(r: ReturnVoidIn):
    try:
        out = L.void_return(r.return_id, r.notes or "")
        _cloud_enqueue("void", "return", r.return_id, {
            "return_id": int(r.return_id or 0),
            "notes": r.notes or "",
        })
        return out
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/returns/reset_for_sale")
def api_reset_returns_for_sale(r: ReturnResetSaleIn):
    try:
        out = L.reset_returns_for_sale(r.original_sale_id, r.notes or "")
        _cloud_enqueue("reset_for_sale", "return", r.original_sale_id, {
            "original_sale_id": int(r.original_sale_id or 0),
            "notes": r.notes or "",
        })
        return out
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------------- Bons ----------------

@app.post("/bons/create")
def api_create_bon(b: BonCreateIn):
    try:
        bon = L.create_bon(
            b.return_id,
            b.issued_by_name or "",
            b.signature_text or "",
            b.notes or "",
            b.amount,
        )
        _cloud_enqueue("create", "bon", (bon or {}).get("code") or b.return_id, bon or {
            "return_id": int(b.return_id) if b.return_id not in (None, "") else None,
            "amount": b.amount,
            "issued_by_name": b.issued_by_name or "",
            "signature_text": b.signature_text or "",
            "notes": b.notes or "",
        })
        return {"bon": _as_dict_row(bon)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/bons/by_code")
def api_bon_by_code(code: str):
    return {"bon": _as_dict_row(L.get_bon_by_code(code))}

@app.get("/bons/list")
def api_bons_list(query: str = "", active_only: int = 0, limit: int = 200):
    return {"items": _as_list(L.list_bons(query, bool(active_only), limit))}

@app.post("/bons/void")
def api_void_bon(b: BonVoidIn):
    try:
        bon = L.void_bon(b.code, b.notes or "")
        _cloud_enqueue("void", "bon", (bon or {}).get("code") or b.code, {
            "code": (bon or {}).get("code") or b.code,
            "notes": b.notes or "",
            "bon": bon,
        })
        return {"bon": _as_dict_row(bon)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------------- Employees ----------------

@app.get("/employees/list")
def api_list_employees(active_only: int = 1):
    rows = L.list_employees(bool(active_only))
    return {"items": [{key: value for key, value in dict(row).items() if key != "pin"} for row in rows]}

@app.post("/employees/ensure")
def api_ensure_employee(e: EnsureEmployeeIn):
    emp_id = L.ensure_employee(e.name, e.pin or "")
    _cloud_enqueue("upsert", "employee", emp_id, _employee_snapshot(employee_id=emp_id) or {
        "id": int(emp_id or 0),
        "name": e.name,
        "pin": e.pin or "",
        "is_active": 1,
    })
    return {"employee_id": int(emp_id)}

@app.get("/employees/has_pin")
def api_employee_has_pin(name: str):
    conn = L.get_conn()
    try:
        row = conn.execute(
            "SELECT pin FROM employees WHERE name = ? LIMIT 1",
            (str(name or "").strip(),),
        ).fetchone()
        return {"has_pin": bool(row and str(row["pin"] or "").strip())}
    finally:
        conn.close()

@app.post("/employees/verify_pin")
def api_verify_employee_pin(e: EmployeePinIn):
    conn = L.get_conn()
    try:
        return {"ok": security.verify_employee(conn, e.name, str(e.pin or ""))}
    finally:
        conn.close()

@app.post("/employees/deactivate")
def api_deactivate_employee(d: DeactivateEmployeeIn):
    ok = L.deactivate_employee(d.name)
    if ok:
        snap = _employee_snapshot(name=d.name) or {"name": d.name, "is_active": 0}
        snap["is_active"] = 0
        _cloud_enqueue("deactivate", "employee", d.name, snap)
    return {"ok": bool(ok)}


# ---------------- Shifts ----------------

@app.get("/shifts/open")
def api_get_open_shift():
    s = L.get_open_shift()
    return {"shift": _as_dict_row(s)}

@app.get("/shifts/last_closed")
def api_get_last_closed_shift():
    s = L.get_last_closed_shift()
    return {"shift": _as_dict_row(s)}

@app.post("/shifts/open")
def api_open_shift(s: OpenShiftIn):
    try:
        cfg = _load_config()
        next_num = int(cfg.get("next_shift_number", 1) or 1)
        shift_code = str(next_num)

        sid = L.open_shift(s.opening_cash, s.notes or "", s.employee_name or "", s.opening_usd, s.opening_lbp, s.lbp_per_usd, shift_code=shift_code)

        cfg["next_shift_number"] = next_num + 1
        _save_config(cfg)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    _cloud_enqueue("open", "shift", sid, _shift_snapshot(sid) or {
        "id": int(sid or 0),
        "opening_cash": s.opening_cash,
        "notes": s.notes or "",
        "employee_name": s.employee_name or "",
    })
    import threading
    import backend
    threading.Thread(target=backend.send_shift_open_email, args=(sid,), daemon=True).start()
    return {"shift_id": int(sid)}


@app.post("/config/reset_shift_number")
def api_reset_shift_number():
    try:
        cfg = _load_config()
        cfg["next_shift_number"] = 1
        _save_config(cfg)
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/shifts/close")
def api_close_shift(s: CloseShiftIn):
    try:
        ok = L.close_shift(s.shift_id, s.closing_cash, s.notes or "", s.closing_usd, s.closing_lbp, s.lbp_per_usd)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if ok:
        _cloud_enqueue("close", "shift", s.shift_id, _shift_snapshot(s.shift_id) or {
            "id": int(s.shift_id or 0),
            "closing_cash": s.closing_cash,
            "notes": s.notes or "",
        })
    return {"ok": bool(ok)}


@app.post("/shifts/close_with_takeout")
def api_close_shift_with_takeout(s: CloseShiftWithTakeoutIn):
    try:
        result = L.close_shift_with_cash_takeout(
            s.shift_id,
            s.closing_cash,
            s.notes or "",
            s.closing_usd,
            s.closing_lbp,
            s.lbp_per_usd,
            s.takeout_usd,
            s.takeout_lbp,
            s.employee_name or "",
            s.takeout_reason or "End of day close cash removed",
            s.takeout_notes or "",
        ) or {}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    movement_id = result.get("movement_id")
    if movement_id:
        _cloud_enqueue("create", "cash_movement", movement_id, _cash_movement_snapshot(movement_id) or {
            "id": int(movement_id or 0),
            "movement_id": int(movement_id or 0),
            "shift_id": int(s.shift_id or 0),
            "movement_type": "OUT",
            "amount_usd": s.takeout_usd,
            "amount_lbp": s.takeout_lbp,
            "reason": s.takeout_reason or "End of day close cash removed",
            "employee_name": s.employee_name or "",
            "notes": s.takeout_notes or "",
            "lbp_per_usd": s.lbp_per_usd,
        })
    _cloud_enqueue("close", "shift", s.shift_id, _shift_snapshot(s.shift_id) or {
        "id": int(s.shift_id or 0),
        "shift_id": int(s.shift_id or 0),
        "closing_cash": s.closing_cash,
        "notes": s.notes or "",
        "closing_usd": s.closing_usd,
        "closing_lbp": s.closing_lbp,
        "lbp_per_usd": s.lbp_per_usd,
    })
    return {"ok": True, "movement_id": movement_id}

@app.get("/shifts/list")
def api_list_shifts(limit: int = 60):
    rows = L.list_shifts(limit)
    return {"items": _as_list(rows)}

@app.get("/shifts/summary")
def api_shift_summary(shift_id: int):
    summ = L.shift_summary(shift_id)
    return {"summary": summ}


@app.post("/cash_movements/record")
def api_record_cash_movement(m: CashMovementIn):
    try:
        movement_id = L.record_cash_movement(
            m.shift_id,
            m.movement_type,
            m.amount_usd,
            m.amount_lbp,
            m.reason,
            m.employee_name or "",
            m.notes or "",
            m.lbp_per_usd,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _cloud_enqueue("create", "cash_movement", movement_id, _cash_movement_snapshot(movement_id) or {
        "id": int(movement_id or 0),
        "movement_id": int(movement_id or 0),
        "shift_id": int(m.shift_id or 0),
        "movement_type": m.movement_type,
        "amount_usd": m.amount_usd,
        "amount_lbp": m.amount_lbp,
        "reason": m.reason,
        "employee_name": m.employee_name or "",
        "notes": m.notes or "",
        "lbp_per_usd": m.lbp_per_usd,
    })
    return {"movement_id": int(movement_id)}


@app.get("/cash_movements/list")
def api_list_cash_movements(shift_id: int | None = None, day_str: str = "", limit: int = 500):
    rows = L.list_cash_movements(shift_id=shift_id, day_str=day_str or None, limit=limit)
    return {"items": _as_list(rows)}


@app.post("/cash_movements/reverse")
def api_reverse_cash_movement(d: CashMovementReverseIn):
    try:
        result = L.reverse_cash_movement(d.movement_id, d.reason, d.changed_by)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    reversal_id = int((result or {}).get("reversal_movement_id") or 0)
    snapshot = _cash_movement_snapshot(reversal_id)
    if snapshot:
        snapshot["movement_id"] = reversal_id
        snapshot["reversal_result"] = dict(result or {})
        _cloud_enqueue("create", "cash_movement", reversal_id, snapshot)
    return {"ok": True, "result": result}


# ---------------- Diagnostics ----------------

@app.get("/debug/db_test")
def api_db_test():
    if os.environ.get("MASKPOS_ENABLE_DB_TEST", "").strip() != "1":
        raise HTTPException(status_code=404, detail="Not found")
    return L.db_self_test()


# ---------------- Analytics ----------------

@app.get("/analytics/kpis")
def api_kpis(start: str, end: str):
    return {"kpis": L.analytics_kpis_range(start, end)}

@app.get("/analytics/breakdown")
def api_breakdown(start: str, end: str):
    return {"breakdown": L.analytics_breakdown_range(start, end)}

@app.get("/analytics/series")
def api_series(start: str, end: str, group: str = "day"):
    return {"items": L.analytics_series_in_range(start, end, group)}

@app.get("/analytics/top_products")
def api_top_products(start: str, end: str, limit: int = 12):
    rows = L.analytics_top_products_range(start, end, limit)
    return {"items": _as_list(rows)}

@app.get("/analytics/low_stock")
def api_low_stock(limit: int = 50):
    rows = L.analytics_low_stock(limit)
    return {"items": _as_list(rows)}

@app.get("/analytics/data_health")
def api_data_health(sample_limit: int = 8):
    return {"health": L.data_health_summary(sample_limit)}

@app.get("/analytics/discount-impact")
def api_discount_impact(start_date: str, end_date: str, limit: int = 100):
    return L.analytics_discount_impact(start_date, end_date, limit)

@app.post("/analytics/send_daily_report_email")
@app.post("/analytics/send_daily_report_whatsapp")
def api_send_daily_report_email(p: SendDailyReportEmailIn):
    day = p.day
    source = p.source
    force = p.force

    import backend
    import daily_report
    from datetime import datetime

    day = str(day or "").strip() or datetime.now().strftime("%Y-%m-%d")
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except Exception:
        return {"ok": False, "message": "Invalid report date."}

    cfg = backend.get_whatsapp_config()
    if not bool(cfg.get("enabled", False)):
        return {"ok": False, "message": "Daily report WhatsApp is disabled in Settings."}

    if (not force) and source == "schedule" and str(cfg.get("last_auto_sent_date") or "") == day:
        return {"ok": True, "message": "Already sent today."}
    if (not force) and source not in ("close", "schedule") and str(cfg.get("last_sent_date") or "") == day:
        return {"ok": True, "message": f"The daily report for {day} was already sent on WhatsApp."}

    missing = []
    if not str(cfg.get("phone_number_id") or "").strip():
        missing.append("Phone Number ID")
    if not str(cfg.get("access_token") or "").strip():
        missing.append("access token")
    if not (cfg.get("recipients") or []):
        missing.append("recipient phone number")
    if missing:
        return {"ok": False, "message": "WhatsApp settings are incomplete on the host: " + ", ".join(missing)}

    try:
        d = datetime.strptime(day, "%Y-%m-%d")
        reports_folder = os.path.join(str(backend.BASE_DIR), "reports")
        result = daily_report.build_sales_report_excel(str(backend.BASE_DIR / "pos.db"), reports_folder, d.year, d.month, str(d.day))
        drawer_pdf = daily_report.build_cash_drawer_pdf(str(backend.BASE_DIR / "pos.db"), reports_folder, d.year, d.month, str(d.day))
    except Exception as ex:
        return {"ok": False, "message": f"Could not generate the daily reports on host: {ex}"}

    try:
        summary = result.get("summary", {}) or {}
        drawer_summary = drawer_pdf.get("summary", {}) or {}
        
        def _money(x):
            try:
                return f"${float(x):.2f}"
            except Exception:
                return "$0.00"

        drawer_net = float(summary.get("drawer_net_change", 0.0) or 0.0)
        subject = f"Mask POS Daily Sales Report - {day}"
        body = (
            f"Mask POS Daily Report - {day}\n\n"
            f"Total sales / new money: {_money(summary.get('merchandise_sales', 0.0))}\n"
            f"Cash collected: {_money(summary.get('cash_collected', 0.0))}\n"
            f"Returns / refunds: {_money(summary.get('returns', 0.0))} total, {_money(summary.get('cash_refunds', 0.0))} cash\n"
            f"Drawer movement: +{_money(summary.get('cash_added', 0.0))} in, -{_money(summary.get('cash_removed', 0.0))} out\n"
            f"Cash movement after sales, refunds, cash in/out (not variance): {_money(drawer_net)}\n"
            f"Orders: {int(summary.get('orders', 0) or 0)}\n\n"
            "Attached: Excel details + PDF with sales list and drawer summary."
        )

        attachments = [result.get("path", ""), drawer_pdf.get("path", "")]
        ok, msg = backend.send_daily_report_whatsapp(subject, body, attachments, cfg.get("recipients"))
        if ok:
            try:
                backend.mark_daily_report_whatsapp_sent(day, source=source)
            except Exception:
                pass
            return {"ok": True, "message": msg}
        return {"ok": False, "message": msg}
    except Exception as exc:
        return {"ok": False, "message": f"WhatsApp sending failed on host: {exc}"}


class BulkEditIn(BaseModel):
    product_ids: list[int]
    category: str | None = None
    location: str | None = None
    low_stock: int | None = None
    brand: str | None = None

class RepairLinksIn(BaseModel):
    sale_item_ids: list[int]
    target_product_id: int

class RecreateRepairIn(BaseModel):
    name: str
    barcode: str
    sell_price: float
    cost_price: float
    supplier: str | None = ""
    category: str | None = ""
    brand: str | None = ""
    location: str | None = ""
    sale_item_ids: list[int]

@app.get("/products/categories")
def api_get_distinct_categories():
    return {"items": L.get_distinct_categories()}

@app.get("/health/stats")
def api_get_data_health_stats():
    return {"stats": L.get_data_health_stats()}

@app.get("/health/issues")
def api_list_health_issues(type: str):
    return {"items": _as_list(L.list_health_issues(type))}

@app.post("/products/bulk_edit")
def api_bulk_edit_products(p: BulkEditIn):
    ok = L.bulk_update_products(p.product_ids, p.category, p.location, p.low_stock, p.brand)
    if ok:
        for pid in p.product_ids:
            snap = _product_snapshot(product_id=pid)
            if snap:
                _cloud_enqueue("update", "product", snap.get("barcode") or pid, snap)
    return {"ok": ok}

@app.post("/sales/repair_links")
def api_repair_broken_links(p: RepairLinksIn):
    ok = L.repair_broken_product_links(p.sale_item_ids, p.target_product_id)
    return {"ok": ok}

@app.post("/sales/recreate_repair")
def api_recreate_repair(p: RecreateRepairIn):
    ok = L.recreate_and_repair_product(
        p.name, p.barcode, p.sell_price, p.cost_price, p.supplier or "",
        p.category or "", p.brand or "", p.location or "", p.sale_item_ids
    )
    if ok:
        snap = _product_snapshot(barcode=p.barcode)
        if snap:
            _cloud_enqueue("create", "product", p.barcode, snap)
    return {"ok": ok}


def _atomic_server_mutation(function):
    from functools import wraps
    import inspect
    @wraps(function)
    def wrapped(*args, **kwargs):
        if supabase_sync is not None and supabase_sync.cloud_configured():
            supabase_sync.init_sync(DB_PATH)
        with pos_storage.operation(function.__name__):
            return function(*args, **kwargs)
    wrapped.__signature__ = inspect.signature(function, eval_str=True)
    return wrapped


for _route in app.routes:
    if "POST" in getattr(_route, "methods", set()) and not _route.path.startswith("/auth/"):
        _route.endpoint = _atomic_server_mutation(_route.endpoint)
        _route.dependant.call = _route.endpoint


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()

    import uvicorn
    # run the app object directly so filename never matters
    uvicorn.run(app, host=args.host, port=args.port, reload=False)


if __name__ == "__main__":
    main()
