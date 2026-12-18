"""Controlled Gemini assistant for Mask POS.

Gemini receives a compact, question-specific business summary rather than the
database.  It may propose only the functions declared below; Mask POS validates,
authorizes, confirms, executes, and audits every operational action.
"""

from __future__ import annotations

import json
import re
import sqlite3
import calendar
from datetime import date, datetime, timedelta
from pathlib import Path

import requests


GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
ALLOWED_MODELS = {"gemini-3.5-flash", "gemini-3.1-flash-lite"}

ACTION_DECLARATIONS = [
    {"name": "create_product", "description": "Create a new Mask POS product.", "parameters": {"type": "OBJECT", "properties": {
        "name": {"type": "STRING"}, "barcode": {"type": "STRING"}, "sell_price": {"type": "NUMBER"},
        "stock_qty": {"type": "NUMBER"}, "low_stock_level": {"type": "NUMBER"}, "category": {"type": "STRING"},
        "brand": {"type": "STRING"}, "location": {"type": "STRING"}, "cost_price": {"type": "NUMBER"}, "supplier": {"type": "STRING"}},
        "required": ["name", "sell_price"]}},
    {"name": "update_product", "description": "Update an existing product identified by barcode.", "parameters": {"type": "OBJECT", "properties": {
        "barcode": {"type": "STRING"}, "name": {"type": "STRING"}, "sell_price": {"type": "NUMBER"},
        "stock_qty": {"type": "NUMBER"}, "low_stock_level": {"type": "NUMBER"}, "category": {"type": "STRING"},
        "brand": {"type": "STRING"}, "location": {"type": "STRING"}, "cost_price": {"type": "NUMBER"}, "supplier": {"type": "STRING"}},
        "required": ["barcode"]}},
    {"name": "adjust_stock", "description": "Increase or decrease stock for one barcode by a delta quantity.", "parameters": {"type": "OBJECT", "properties": {
        "barcode": {"type": "STRING"}, "delta_qty": {"type": "NUMBER"}, "reason": {"type": "STRING"}},
        "required": ["barcode", "delta_qty"]}},
    {"name": "set_sale_price", "description": "Set a fixed seasonal sale price for a product barcode.", "parameters": {"type": "OBJECT", "properties": {
        "barcode": {"type": "STRING"}, "sale_price": {"type": "NUMBER"}}, "required": ["barcode", "sale_price"]}},
    {"name": "set_sale_percent", "description": "Set a percentage seasonal discount for a product barcode.", "parameters": {"type": "OBJECT", "properties": {
        "barcode": {"type": "STRING"}, "percent": {"type": "NUMBER"}}, "required": ["barcode", "percent"]}},
    {"name": "remove_sale", "description": "Remove a product barcode from seasonal sale.", "parameters": {"type": "OBJECT", "properties": {
        "barcode": {"type": "STRING"}}, "required": ["barcode"]}},
    {"name": "set_bundle", "description": "Set a same-product quantity bundle such as 3 for 25 dollars.", "parameters": {"type": "OBJECT", "properties": {
        "barcode": {"type": "STRING"}, "qty": {"type": "INTEGER"}, "bundle_price": {"type": "NUMBER"}},
        "required": ["barcode", "qty", "bundle_price"]}},
    {"name": "remove_bundle", "description": "Remove a bundle offer for one product barcode.", "parameters": {"type": "OBJECT", "properties": {
        "barcode": {"type": "STRING"}}, "required": ["barcode"]}},
    {"name": "print_barcode_labels", "description": "Print barcode labels for one product without changing stock.", "parameters": {"type": "OBJECT", "properties": {
        "barcode": {"type": "STRING"}, "qty": {"type": "INTEGER"}}, "required": ["barcode", "qty"]}},
    {"name": "print_warehouse_sheet", "description": "Print a warehouse location sheet for products matching a search term; blank means all located products.", "parameters": {"type": "OBJECT", "properties": {
        "search": {"type": "STRING"}}}},
    {"name": "create_business_report", "description": "Create a Mask POS report for an inclusive date range. Use xlsx when the manager says sheet, spreadsheet, or Excel; use pdf when requested.", "parameters": {"type": "OBJECT", "properties": {
        "start_date": {"type": "STRING", "description": "Inclusive date in YYYY-MM-DD format."},
        "end_date": {"type": "STRING", "description": "Inclusive date in YYYY-MM-DD format."},
        "format": {"type": "STRING", "enum": ["xlsx", "pdf"]},
        "report_type": {"type": "STRING", "enum": ["business", "sales", "cash_drawer"]}},
        "required": ["start_date", "end_date", "format"]}},
]


MANAGER_ACTIONS = {
    "create_product", "update_product", "adjust_stock", "set_sale_price", "set_sale_percent",
    "remove_sale", "set_bundle", "remove_bundle",
}


def action_requires_manager(action: dict) -> bool:
    return str((action or {}).get("name") or "") in MANAGER_ACTIONS


def capture_action_state(action: dict) -> dict:
    """Capture the small reversible state associated with one approved AI action."""
    from backend import find_product_by_barcode, get_bundle_offers_map, get_seasonal_sales_map
    name = str((action or {}).get("name") or "")
    args = dict((action or {}).get("args") or {})
    barcode = str(args.get("barcode") or "").strip()
    product = find_product_by_barcode(barcode) if barcode else None
    if name == "adjust_stock":
        return {"stock_qty": int(_value(product, "stock_qty", 0) or 0)}
    if name in {"set_sale_price", "set_sale_percent", "remove_sale"}:
        return {"offer": (get_seasonal_sales_map() or {}).get(barcode)}
    if name in {"set_bundle", "remove_bundle"}:
        return {"offer": (get_bundle_offers_map() or {}).get(barcode)}
    if name == "update_product" and product:
        return {key: _value(product, key) for key in (
            "name", "sell_price", "stock_qty", "low_stock_level", "location",
            "category", "brand", "cost_price", "supplier",
        )}
    return {}


def audit_assistant_event(audit_path: str | Path, *, question: str, action: dict | None,
                          status: str, details: str = "", actor: str = "") -> None:
    """Append one local audit event without ever storing the Gemini API key."""
    path = Path(audit_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "actor": str(actor or "Manager").strip(),
        "question": str(question or "").strip(),
        "action": dict(action or {}),
        "status": str(status or "").strip(),
        "details": str(details or "").strip(),
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def _money(value) -> str:
    try:
        return f"${float(value or 0):,.2f}"
    except Exception:
        return "$0.00"


def _query(conn, sql: str, params=()):
    return conn.execute(sql, params).fetchall()


def _period_summary(conn, start_day: str, end_day: str) -> dict:
    row = conn.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(total_amount), 0),
               COALESCE(SUM(discount_total), 0), COALESCE(AVG(total_amount), 0)
        FROM sales
        WHERE COALESCE(is_voided, 0) = 0
          AND date(created_at) >= date(?) AND date(created_at) <= date(?)
        """,
        (start_day, end_day),
    ).fetchone()
    return {"transactions": int(row[0] or 0), "sales": float(row[1] or 0),
            "discounts": float(row[2] or 0), "average": float(row[3] or 0)}


def _question_date_range(question: str, today: date | None = None) -> tuple[date, date, str]:
    """Infer the most useful inclusive range for local context, never for writes."""
    today = today or date.today()
    text = str(question or "").lower()
    iso_dates = []
    for raw in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text):
        try:
            iso_dates.append(datetime.strptime(raw, "%Y-%m-%d").date())
        except ValueError:
            pass
    if len(iso_dates) >= 2:
        start, end = sorted(iso_dates[:2])
        return start, end, "dates stated in the request"
    if len(iso_dates) == 1:
        return iso_dates[0], iso_dates[0], "date stated in the request"
    if "day before yesterday" in text:
        day = today - timedelta(days=2)
        return day, day, "day before yesterday"
    if "yesterday" in text:
        day = today - timedelta(days=1)
        return day, day, "yesterday"
    if "this week" in text or "week so far" in text or "week to date" in text:
        return today - timedelta(days=today.weekday()), today, "this week so far"
    if "this month" in text or "month so far" in text or "month to date" in text:
        return today.replace(day=1), today, "this month so far"
    if "this year" in text or "year so far" in text or "year to date" in text:
        return today.replace(month=1, day=1), today, "this year so far"
    for month_number, month_name in enumerate(calendar.month_name[1:], 1):
        if re.search(rf"\b{month_name.lower()}\b", text):
            year_match = re.search(r"\b(20\d{2})\b", text)
            year = int(year_match.group(1)) if year_match else today.year
            last_day = calendar.monthrange(year, month_number)[1]
            start = date(year, month_number, 1)
            full_end = date(year, month_number, last_day)
            is_to_date = any(phrase in text for phrase in ("so far", "to date", "through today", "until today"))
            end = min(full_end, today) if is_to_date and year == today.year and month_number == today.month else full_end
            return start, end, f"{month_name} {year}"
    match = re.search(r"\b(?:last|past|for)\s+(\d{1,3})\s+days?\b", text)
    if match:
        days = max(1, min(366, int(match.group(1))))
        return today - timedelta(days=days - 1), today, f"last {days} days including today"
    if "today" in text:
        return today, today, "today"
    return today - timedelta(days=29), today, "last 30 days"


def _append_cash_context(lines: list[str], conn, question: str, today: date) -> None:
    cash_words = ("cash", "drawer", "register", "money", "taken out", "removed", "paid out", "payout")
    if not any(word in str(question or "").lower() for word in cash_words):
        return
    start, end, label = _question_date_range(question, today)
    end_exclusive = end + timedelta(days=1)
    rows = _query(conn, """
        SELECT created_at, shift_id, UPPER(COALESCE(movement_type, 'OUT')) AS movement_type,
               amount_usd, amount_lbp, amount_value, reason, employee_name, notes
        FROM cash_movements
        WHERE datetime(created_at) >= datetime(?) AND datetime(created_at) < datetime(?)
        ORDER BY datetime(created_at) DESC, id DESC LIMIT 100
    """, (start.isoformat(), end_exclusive.isoformat()))
    lines.append(f"Cash movements for {label} ({start.isoformat()} through {end.isoformat()}): {len(rows)} record(s).")
    if not rows:
        lines.append("- No recorded cash-in or cash-out movements in this period.")
        return
    for row in rows:
        direction = "cash added" if str(row["movement_type"] or "").upper() == "IN" else "cash removed"
        employee = str(row["employee_name"] or "Unassigned").strip()
        reason = str(row["reason"] or "No reason recorded").strip()
        notes = str(row["notes"] or "").strip()
        amount_text = f"{_money(row['amount_value'])} value (USD {_money(row['amount_usd'])}, LBP {float(row['amount_lbp'] or 0):,.0f})"
        suffix = f"; notes: {notes}" if notes else ""
        lines.append(f"- {row['created_at']}: {direction}, {amount_text}, by {employee}, shift {row['shift_id'] or '-'}, reason: {reason}{suffix}")


def _append_offer_context(lines: list[str], conn) -> None:
    """Add trusted current offer data so Gemini never has to invent it."""
    try:
        from backend import get_bundle_offers_map, get_seasonal_sales_map
        seasonal = get_seasonal_sales_map() or {}
        bundles = get_bundle_offers_map() or {}
    except Exception:
        return
    barcodes = sorted(set(seasonal) | set(bundles))
    names = {}
    if barcodes:
        placeholders = ",".join("?" for _ in barcodes)
        for row in _query(conn, f"SELECT barcode, name, sell_price FROM products WHERE barcode IN ({placeholders})", barcodes):
            names[str(row["barcode"])] = (str(row["name"] or "Unknown product"), float(row["sell_price"] or 0))
    lines.append(f"Active seasonal sale items: {len(seasonal)}.")
    for barcode, offer in seasonal.items():
        name, price = names.get(str(barcode), ("Unknown product", 0.0))
        if str(offer.get("type") or "") == "price":
            detail = f"fixed sale price {_money(offer.get('price'))} (regular {_money(price)})"
        else:
            detail = f"{float(offer.get('pct') or 0):g}% off (regular {_money(price)})"
        lines.append(f"- {name} [{barcode}]: {detail}")
    lines.append(f"Active bundle offer items: {len(bundles)}.")
    for barcode, offer in bundles.items():
        name, _price = names.get(str(barcode), ("Unknown product", 0.0))
        lines.append(f"- {name} [{barcode}]: {int(offer.get('qty') or 0)} for {_money(offer.get('price'))}")


def _append_inventory_intelligence_context(lines: list[str], db_path: Path, question: str) -> None:
    words = ("low stock", "out of stock", "negative stock", "reorder", "overstock", "low performing", "performance")
    if not any(word in str(question or "").lower() for word in words):
        return
    try:
        from inventory_tools import inventory_metrics
        metrics = inventory_metrics(db_path, 60, 14)
    except Exception:
        return
    flagged = [row for row in metrics if row.get("flags")]
    lines.append("Optional inventory recommendations (60-day demand, 14-day coverage; never automatic):")
    for row in flagged[:80]:
        flags = ", ".join(row.get("flags") or [])
        lines.append(
            f"- {row.get('name')} [{row.get('barcode')}]: stock {row.get('stock_qty')}, "
            f"sold {row.get('units_sold')} in 60 days, floor {row.get('recommended_floor')}, "
            f"suggested {row.get('suggested_qty')}, score {row.get('performance_score')}/100, {flags}; "
            f"{row.get('explanation')}"
        )


def build_business_context(db_path: str | Path, question: str) -> str:
    """Build a compact, non-customer-identifying context for one question."""
    db_path = Path(db_path)
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        today = date.today()
        periods = [
            ("today", today, today),
            ("last 7 days", today - timedelta(days=6), today),
            ("last 30 days", today - timedelta(days=29), today),
        ]
        lines = [f"Report date: {today.isoformat()}", "Sales summaries:"]
        for label, start, end in periods:
            p = _period_summary(conn, start.isoformat(), end.isoformat())
            lines.append(
                f"- {label}: {p['transactions']} transactions, {_money(p['sales'])} sales, "
                f"{_money(p['discounts'])} discounts, {_money(p['average'])} average ticket"
            )

        requested_start, requested_end, requested_label = _question_date_range(question, today)
        requested = _period_summary(conn, requested_start.isoformat(), requested_end.isoformat())
        lines.append(
            f"Requested period ({requested_label}, {requested_start.isoformat()} through {requested_end.isoformat()}): "
            f"{requested['transactions']} transactions, {_money(requested['sales'])} sales, "
            f"{_money(requested['discounts'])} discounts, {_money(requested['average'])} average ticket."
        )

        try:
            _append_cash_context(lines, conn, question, today)
        except sqlite3.Error:
            lines.append("Cash movement detail is unavailable in this database version.")
        _append_offer_context(lines, conn)
        _append_inventory_intelligence_context(lines, db_path, question)

        inventory = conn.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(stock_qty), 0),
                   COALESCE(SUM(stock_qty * sell_price), 0),
                   SUM(CASE WHEN stock_qty <= low_stock_level THEN 1 ELSE 0 END)
            FROM products WHERE COALESCE(is_deleted, 0) = 0
            """
        ).fetchone()
        lines.append(
            f"Inventory: {int(inventory[0] or 0)} active products, {float(inventory[1] or 0):,.0f} units, "
            f"{_money(inventory[2])} retail value, {int(inventory[3] or 0)} at/below low-stock level."
        )

        lines.append("Top products in the last 30 days:")
        top = _query(conn, """
            SELECT COALESCE(NULLIF(si.name, ''), p.name, si.product_barcode, 'Unknown') AS item_name,
                   COALESCE(si.product_barcode, p.barcode, '') AS barcode,
                   SUM(si.qty) AS units, SUM(si.line_total) AS revenue
            FROM sale_items si
            JOIN sales s ON s.id = si.sale_id
            LEFT JOIN products p ON p.id = si.product_id
            WHERE COALESCE(s.is_voided, 0) = 0
              AND date(s.created_at) >= date(?)
            GROUP BY item_name, barcode ORDER BY revenue DESC LIMIT 20
        """, ((today - timedelta(days=29)).isoformat(),))
        for row in top:
            lines.append(f"- {row['item_name']} [{row['barcode']}]: {float(row['units'] or 0):g} units, {_money(row['revenue'])}")

        low = _query(conn, """
            SELECT name, barcode, stock_qty, low_stock_level, sell_price
            FROM products WHERE COALESCE(is_deleted, 0) = 0 AND stock_qty <= low_stock_level
            ORDER BY stock_qty ASC, name LIMIT 20
        """)
        if low:
            lines.append("Lowest-stock products:")
            for row in low:
                lines.append(
                    f"- {row['name']} [{row['barcode']}]: stock {float(row['stock_qty'] or 0):g}, "
                    f"low level {float(row['low_stock_level'] or 0):g}, price {_money(row['sell_price'])}"
                )

        tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9_-]{3,}", question or "")]
        stop = {"what", "which", "where", "when", "about", "show", "tell", "product", "products",
                "sales", "stock", "price", "today", "yesterday", "last", "this", "that", "with"}
        tokens = [t for t in tokens if t not in stop][:6]
        matches = []
        seen = set()
        for token in tokens:
            rows = _query(conn, """
                SELECT name, barcode, sell_price, stock_qty, category, brand, location
                FROM products WHERE COALESCE(is_deleted, 0) = 0
                  AND (lower(name) LIKE ? OR lower(barcode) LIKE ? OR lower(category) LIKE ? OR lower(brand) LIKE ?)
                ORDER BY name LIMIT 8
            """, tuple([f"%{token}%"] * 4))
            for row in rows:
                key = str(row["barcode"] or row["name"])
                if key not in seen:
                    seen.add(key)
                    matches.append(row)
                if len(matches) >= 20:
                    break
            if len(matches) >= 20:
                break
        if matches:
            lines.append("Products matching words in the question:")
            for row in matches:
                lines.append(
                    f"- {row['name']} [{row['barcode']}]: price {_money(row['sell_price'])}, "
                    f"stock {float(row['stock_qty'] or 0):g}, category {row['category'] or '-'}, "
                    f"brand {row['brand'] or '-'}, location {row['location'] or '-'}"
                )
        return "\n".join(lines)
    finally:
        conn.close()


def ask_gemini(*, api_key: str, model: str, question: str, context: str,
               history: list[dict] | None = None, timeout: int = 45) -> dict:
    api_key = str(api_key or "").strip()
    if not api_key:
        raise ValueError("Add your free Gemini API key first.")
    model = str(model or "gemini-3.1-flash-lite").strip()
    if model not in ALLOWED_MODELS:
        raise ValueError("Only approved Gemini free-tier models are allowed.")
    history_lines = []
    for turn in (history or [])[-12:]:
        role = "Manager" if str(turn.get("role") or "").lower() == "user" else "Assistant"
        content = str(turn.get("content") or "").strip()
        if content:
            history_lines.append(f"{role}: {content[:1200]}")
    history_text = "\n".join(history_lines) or "(no earlier conversation)"
    prompt = (
        "You are the Mask POS manager assistant. Answer questions using only the local summary. You may propose exactly "
        "one provided function when the manager explicitly asks for an operational action. The application always asks "
        "for confirmation before execution, so never claim an action already happened. Never propose deleting products or "
        "sales, voiding financial records, replacing databases, changing credentials, or inventing missing values. Ask for "
        "missing required details instead. Resolve follow-ups from the recent conversation. When asked to create a sheet, "
        "use create_business_report with xlsx. Treat seasonal discounts and bundle offers as different offer types and list "
        "both when the manager asks what is on sale. Use inclusive dates. Be concise, use product names before barcodes, and show "
        "USD clearly.\n\n"
        f"RECENT CONVERSATION\n{history_text}\n\nLOCAL BUSINESS SUMMARY\n{context}\n\nMANAGER QUESTION\n{question}"
    )
    def request_once(contents, output_tokens=2400):
        response = requests.post(
            GEMINI_ENDPOINT.format(model=model),
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={
                "contents": contents,
                "tools": [{"functionDeclarations": ACTION_DECLARATIONS}],
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": output_tokens},
            }, timeout=timeout,
        )
        if response.status_code == 429:
            raise RuntimeError("Gemini's request limit was reached. Try again later and check your Google AI Studio project's quota and billing settings.")
        if response.status_code in (401, 403):
            raise RuntimeError("Gemini rejected this API key. Check that it belongs to a free-tier project with billing disabled.")
        if response.status_code >= 400:
            try:
                detail = str((response.json().get("error") or {}).get("message") or "").strip()
            except Exception:
                detail = ""
            raise RuntimeError(detail or f"Gemini request failed (HTTP {response.status_code}).")
        return response.json() or {}

    data = request_once([{"role": "user", "parts": [{"text": prompt}]}])
    try:
        candidate = data["candidates"][0]
        parts = candidate["content"]["parts"]
        text = "\n".join(str(part.get("text") or "") for part in parts if part.get("text"))
    except Exception as exc:
        raise RuntimeError("Gemini returned no readable answer.") from exc
    for part in parts:
        call = part.get("functionCall") if isinstance(part, dict) else None
        if call:
            name = str(call.get("name") or "").strip()
            if name not in {item["name"] for item in ACTION_DECLARATIONS}:
                raise RuntimeError("Gemini requested an action that Mask POS does not allow.")
            return {"answer": text.strip() or "I prepared this action for your confirmation.",
                    "action": {"name": name, "args": dict(call.get("args") or {})}}
    if str(candidate.get("finishReason") or "").upper() == "MAX_TOKENS":
        continuation = (
            "Finish the incomplete answer below. Return only the missing continuation, without restarting or repeating it. "
            "Use only the supplied local summary.\n\n"
            f"QUESTION\n{question}\n\nLOCAL SUMMARY\n{context}\n\nINCOMPLETE ANSWER\n{text}"
        )
        more_data = request_once([{"role": "user", "parts": [{"text": continuation}]}])
        try:
            more_parts = more_data["candidates"][0]["content"]["parts"]
            more_text = "\n".join(str(part.get("text") or "") for part in more_parts if part.get("text")).strip()
            if more_text:
                text = (text.rstrip() + " " + more_text.lstrip()).strip()
        except Exception:
            pass
    if not text.strip() or text.strip().lower() in {"none", "null"}:
        raise RuntimeError("Gemini returned an empty answer.")
    return {"answer": text.strip(), "action": None}


def _value(row, key, default=None):
    try:
        return row[key]
    except Exception:
        try:
            return row.get(key, default)
        except Exception:
            return default


def describe_action(action: dict) -> str:
    name = str((action or {}).get("name") or "")
    args = dict((action or {}).get("args") or {})
    labels = {
        "create_product": "Create product", "update_product": "Update product", "adjust_stock": "Adjust stock",
        "set_sale_price": "Set fixed sale price", "set_sale_percent": "Set sale percentage",
        "remove_sale": "Remove seasonal sale", "set_bundle": "Set bundle offer", "remove_bundle": "Remove bundle offer",
        "print_barcode_labels": "Print barcode labels", "print_warehouse_sheet": "Print warehouse sheet",
        "create_business_report": "Create business report",
    }
    details = "\n".join(f"{key}: {value}" for key, value in args.items())
    return f"{labels.get(name, name)}\n\n{details}".strip()


def build_assistant_report(args: dict, db_path, reports_folder) -> dict:
    if not db_path or not reports_folder:
        raise ValueError("The local database and reports folder are required.")
    try:
        start = datetime.strptime(str(args.get("start_date") or ""), "%Y-%m-%d")
        end_inclusive = datetime.strptime(str(args.get("end_date") or ""), "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("Report dates must use YYYY-MM-DD.") from exc
    if end_inclusive < start:
        raise ValueError("The report end date cannot be before the start date.")
    if (end_inclusive.date() - start.date()).days > 366:
        raise ValueError("Assistant reports are limited to 367 days at a time.")
    end_exclusive = end_inclusive + timedelta(days=1)
    stamp = f"range_{start.strftime('%Y%m%d')}_to_{end_inclusive.strftime('%Y%m%d')}"
    output_format = str(args.get("format") or "xlsx").strip().lower()
    import daily_report
    if output_format == "xlsx":
        result = daily_report.build_sales_report_excel_range(
            str(db_path), str(reports_folder), start, end_exclusive, custom_stamp=stamp,
        )
    elif output_format == "pdf":
        result = daily_report.build_cash_drawer_pdf(
            str(db_path), str(reports_folder), start_date=start, end_date=end_exclusive, custom_stamp=stamp,
        )
    else:
        raise ValueError("Report format must be xlsx or pdf.")
    path = str((result or {}).get("path") or "").strip()
    if not path:
        raise RuntimeError("The report generator did not return a saved file.")
    return {"path": path, "start_date": start.strftime("%Y-%m-%d"), "end_date": end_inclusive.strftime("%Y-%m-%d")}


def execute_approved_action(action: dict, *, db_path: str | Path | None = None,
                            reports_folder: str | Path | None = None) -> str:
    """Execute one user-confirmed action through the existing backend rules."""
    from backend import (
        add_product, adjust_stock, find_product_by_barcode, get_store_name, list_products,
        print_configured_barcodes, print_configured_warehouse_paper, remove_bundle_offer_item,
        remove_seasonal_sale_item, set_bundle_offer_item, set_bundle_offers_enabled,
        set_seasonal_sale_enabled, set_seasonal_sale_item, set_seasonal_sale_price_item,
        update_product, update_product_details,
    )
    name = str((action or {}).get("name") or "")
    args = dict((action or {}).get("args") or {})
    barcode = str(args.get("barcode") or "").strip()

    if name == "create_business_report":
        from backend import create_assistant_report
        result = create_assistant_report(args, reports_folder=reports_folder, db_path=db_path)
        return f"Report created for {result['start_date']} through {result['end_date']}:\n{result['path']}"

    if name == "create_product":
        if not str(args.get("name") or "").strip() or float(args.get("sell_price") or 0) < 0:
            raise ValueError("Product name and a valid price are required.")
        out = add_product(
            name=str(args.get("name") or "").strip(), barcode=barcode or None,
            sell_price=float(args.get("sell_price") or 0), stock_qty=float(args.get("stock_qty") or 0),
            low_stock_level=float(args.get("low_stock_level") or 0), category=str(args.get("category") or ""),
            brand=str(args.get("brand") or ""), location=str(args.get("location") or ""),
            cost_price=float(args.get("cost_price") or 0), supplier=str(args.get("supplier") or ""),
        )
        return f"Product created successfully. Barcode: {out}"

    product = find_product_by_barcode(barcode) if barcode else None
    if name not in {"print_warehouse_sheet"} and not product:
        raise ValueError(f"Product not found for barcode: {barcode}")

    if name == "update_product":
        pid = int(_value(product, "id"))
        def chosen(key, default): return args[key] if key in args else default
        ok = update_product(
            pid, str(chosen("name", _value(product, "name", ""))),
            float(chosen("sell_price", _value(product, "sell_price", 0))),
            float(chosen("stock_qty", _value(product, "stock_qty", 0))),
            float(chosen("low_stock_level", _value(product, "low_stock_level", 0))),
            str(chosen("location", _value(product, "location", ""))),
            str(chosen("category", _value(product, "category", ""))),
            str(chosen("brand", _value(product, "brand", ""))),
        )
        if "cost_price" in args or "supplier" in args:
            update_product_details(pid, float(chosen("cost_price", _value(product, "cost_price", 0))),
                                   str(chosen("supplier", _value(product, "supplier", ""))))
        if not ok:
            raise RuntimeError("Product update failed.")
        return "Product updated successfully."
    if name == "adjust_stock":
        delta = float(args.get("delta_qty") or 0)
        if not delta:
            raise ValueError("Stock adjustment cannot be zero.")
        if not adjust_stock(int(_value(product, "id")), delta, reason=str(args.get("reason") or "AI approved stock adjustment")):
            raise RuntimeError("Stock adjustment failed.")
        return f"Stock adjusted by {delta:g}."
    if name == "set_sale_price":
        set_seasonal_sale_price_item(barcode, float(args.get("sale_price") or 0)); set_seasonal_sale_enabled(True)
        return "Fixed seasonal sale price saved and seasonal sales enabled."
    if name == "set_sale_percent":
        set_seasonal_sale_item(barcode, float(args.get("percent") or 0)); set_seasonal_sale_enabled(True)
        return "Seasonal discount saved and seasonal sales enabled."
    if name == "remove_sale":
        remove_seasonal_sale_item(barcode); return "Seasonal sale removed."
    if name == "set_bundle":
        set_bundle_offer_item(barcode, int(args.get("qty") or 0), float(args.get("bundle_price") or 0)); set_bundle_offers_enabled(True)
        return "Bundle offer saved and bundles enabled."
    if name == "remove_bundle":
        remove_bundle_offer_item(barcode); return "Bundle offer removed."
    if name == "print_barcode_labels":
        qty = max(1, min(500, int(args.get("qty") or 1)))
        labels = [{"name": str(_value(product, "name", "")), "price": float(_value(product, "sell_price", 0)),
                   "barcode": barcode, "location": str(_value(product, "location", "")), "qty": qty}]
        if not print_configured_barcodes(labels, title="Mask POS AI Labels"):
            raise RuntimeError("Labels were not printed. Check the barcode printer settings.")
        return f"Printed {qty} barcode label(s). Stock was not changed."
    if name == "print_warehouse_sheet":
        rows = list_products(str(args.get("search") or "")) or []
        items = [{"barcode": str(_value(r, "barcode", "")), "name": str(_value(r, "name", "")),
                  "location": str(_value(r, "location", "")), "price": float(_value(r, "sell_price", 0))}
                 for r in rows if str(_value(r, "location", "")).strip()]
        if not items:
            raise ValueError("No matching products with warehouse locations were found.")
        if not print_configured_warehouse_paper(get_store_name(), items, title="Warehouse Locations"):
            raise RuntimeError("Warehouse sheet was not printed. Check printer settings.")
        return f"Printed warehouse sheet for {len(items)} product(s)."
    raise ValueError("This action is not allowed.")
