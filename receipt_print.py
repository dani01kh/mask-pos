import win32print
from reportlab.graphics.barcode.qrencoder import QRCode, QRErrorCorrectLevel

from backend import get_receipt_social_links, get_store_subtitle, receipt_social_caption
from money import format_amount
from return_policy import return_policy_receipt_lines


def _masked_phone(value) -> str:
    phone = str(value or "").strip()
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 6:
        return phone
    return f"{'+' if phone.startswith('+') else ''}{digits[:3]} *** {digits[-3:]}"


def _split_legacy(name: str) -> tuple[str, str]:
    s = str(name or "")
    if "\\n" in s:
        parts = [p.strip() for p in s.split("\\n")]
    else:
        parts = [p.strip() for p in s.replace("\r", "\n").split("\n")]
    parts = [p for p in parts if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:]).strip()


def _wheel_prize_for_sale(sale) -> str:
    notes = str(sale.get("notes", "") or "")
    for part in notes.split(";"):
        part = part.strip()
        if part.startswith("WHEEL_PRIZE="):
            return part.split("=", 1)[1].strip()
    return ""


def _payment_label(value) -> str:
    pm = str(value or "CASH").strip().upper()
    labels = {
        "CASH": "Cash",
        "WHISH": "Whish",
        "CREDIT_CARD": "Credit Card",
        "CARD": "Credit Card",
        "DEBIT": "Debit Card",
        "EXCHANGE": "Exchange / Store Credit",
        "STORE_CREDIT": "Store Credit",
        "PARTIAL": "Partial payment",
        "CASH+WHISH": "Cash + Whish",
        "CASH+CARD": "Cash + Credit Card",
        "CASH+CREDIT_CARD": "Cash + Credit Card",
    }
    if pm in labels:
        return labels[pm]
    if "+" in pm:
        return " + ".join(labels.get(part, part.replace("_", " ").title()) for part in pm.split("+"))
    return pm.replace("_", " ").title()


def _note_float(notes: str, key: str) -> float:
    prefix = f"{key}="
    try:
        for part in str(notes or "").split(";"):
            part = part.strip()
            if part.startswith(prefix):
                return max(0.0, float(part.split("=", 1)[1] or 0.0))
    except Exception:
        pass
    return 0.0


def _payment_breakdown(sale) -> list[tuple[str, float]]:
    notes = str(sale.get("notes", "") or "")
    parts = [
        ("Cash", _note_float(notes, "PAYMENT_CASH")),
        ("Whish", _note_float(notes, "PAYMENT_WHISH")),
        ("Credit Card", _note_float(notes, "PAYMENT_CARD")),
    ]
    return [(label, amount) for label, amount in parts if amount > 0.005]


def _qr_raster(url: str) -> bytes:
    """Pack a QR code and its quiet zone as an ESC/POS raster image."""
    qr = QRCode(None, QRErrorCorrectLevel.M)
    qr.addData(url)
    qr.make()
    modules = qr.getModuleCount()
    scale = 4
    border = 4 * scale
    height = modules * scale + 2 * border
    row_bytes = (height + 7) // 8
    pixels = bytearray(row_bytes * height)
    for row, modules_in_row in enumerate(qr.modules):
        raster_row = bytearray(row_bytes)
        for col, dark in enumerate(modules_in_row):
            if dark:
                x = border + col * scale
                raster_row[x // 8] |= 0xF0 >> (x % 8)
        offset = (border + row * scale) * row_bytes
        pixels[offset:offset + scale * row_bytes] = raster_row * scale
    return b"\x1d\x76\x30\x00" + row_bytes.to_bytes(2, "little") + height.to_bytes(2, "little") + bytes(pixels)


def print_receipt(printer_name: str, shop_name: str, sale, items):
    # Header lines
    name1, legacy_sub = _split_legacy(shop_name)
    subtitle = ""
    try:
        subtitle = (get_store_subtitle() or "").strip()
    except Exception:
        subtitle = ""
    if not subtitle:
        subtitle = legacy_sub

    lines: list[str] = []
    if name1:
        lines.append(name1)
    if subtitle:
        lines.append(subtitle)

    lines.append("-" * 32)

    # Sale header
    sid = sale.get("receipt_code") or sale.get("id", "")
    lines.append(f"Receipt #{sid}")
    lines.append(f"Date: {sale.get('created_at', '')}")
    lines.append(f"Pay:  {_payment_label(sale.get('payment_method', 'CASH'))}")
    shift_id = sale.get("shift_id", "")
    if shift_id:
        lines.append(f"Shift:{shift_id}")
    if str(sale.get("customer_phone", "") or "").strip():
        lines.append(f"Customer: {sale.get('customer_name') or 'Customer'}")
        lines.append(f"Phone: {_masked_phone(sale.get('customer_phone'))}")
    lines.append("-" * 32)

    # Items
    total_calc = 0.0
    pre_subtotal = 0.0
    for it in items:
        name = str(it.get("name", ""))[:20]
        try:
            qty = int(it.get("qty", 1))
        except Exception:
            qty = 1
        try:
            unit = float(it.get("price", it.get("unit_price", it.get("sell_price", 0.0))))
        except Exception:
            unit = 0.0
        try:
            line_total = float(it.get("line_total", qty * unit))
        except Exception:
            line_total = qty * unit

        pre_subtotal += qty * unit
        total_calc += line_total
        # format: NAME xQTY ..... $TOTAL
        left = f"{name} x{qty}"
        right = f"{format_amount(line_total)}"
        dots = "." * max(1, 32 - len(left) - len(right))
        lines.append(f"{left}{dots}{right}")

    lines.append("-" * 32)

    # Totals (use sale total if present)
    try:
        sale_total = float(sale.get("total_amount", total_calc))
    except Exception:
        sale_total = total_calc

    discount_amt = round(pre_subtotal - total_calc, 2)
    if discount_amt < 0:
        discount_amt = 0.0

    try:
        credit_amt = float(sale.get("store_credit_used", 0.0) or 0.0)
    except Exception:
        credit_amt = 0.0

    try:
        loyalty_discount = max(0.0, float(sale.get("loyalty_discount_amount", 0.0) or 0.0))
    except Exception:
        loyalty_discount = 0.0
    try:
        points_discount = max(0.0, float(sale.get("loyalty_points_discount_amount", 0.0) or 0.0))
    except Exception:
        points_discount = 0.0
    other_discount = max(0.0, round(discount_amt - loyalty_discount - points_discount, 2))
    if other_discount > 0.009 or loyalty_discount > 0.009 or points_discount > 0.009:
        lines.append(f"SUBTOTAL: {format_amount(pre_subtotal)}")
    if other_discount > 0.009:
        lines.append(f"DISCOUNT: -{format_amount(other_discount)}")
    if loyalty_discount > 0.009:
        lines.append(f"LOYALTY ({float(sale.get('loyalty_discount_pct', 0) or 0):g}%): -{format_amount(loyalty_discount)}")
    if points_discount > 0.009:
        lines.append(f"POINTS REWARD: -{format_amount(points_discount)}")
    if credit_amt > 0.009:
        lines.append(f"EXCHANGE CREDIT: -{format_amount(credit_amt)}")
    lines.append(f"TOTAL: {format_amount(sale_total)}")
    if str(sale.get("payment_method", "")).upper() == "PARTIAL":
        paid = _note_float(sale.get("notes", ""), "BALANCE_INITIAL")
        lines.append(f"FIRST PAYMENT: {format_amount(paid)}")
        lines.append(f"BALANCE AT SALE: {format_amount(max(0, sale_total - paid))}")
    payment_breakdown = _payment_breakdown(sale)
    if len(payment_breakdown) > 1:
        for label, amount in payment_breakdown:
            lines.append(f"{label}: {format_amount(amount)}")
    wheel_prize = _wheel_prize_for_sale(sale)
    if wheel_prize:
        lines.append("")
        lines.append(f"Wheel prize: {wheel_prize}")
    reward_message = str(sale.get("loyalty_reward_message", "") or "").strip()
    if reward_message:
        lines.append("")
        lines.append(reward_message)
    points_redeemed = int(sale.get("loyalty_points_redeemed", 0) or 0)
    if points_redeemed > 0:
        lines.append(f"Used {points_redeemed} loyalty points")
    lines.append("")
    policy_lines = return_policy_receipt_lines(sale)
    lines.extend(policy_lines)
    if policy_lines:
        lines.append("")
    lines.append("Thank you!")
    lines.append("")
    lines.append("")

    data = "\r\n".join(lines).encode("utf-8", errors="ignore")
    social_links = get_receipt_social_links()
    if social_links:
        data += b"\x1b\x61\x01"  # Center the QR codes and captions.
        data += b"Follow us\r\n"
        for platform, url in social_links.items():
            caption, handle = receipt_social_caption(platform, url)
            text_lines = [caption, handle] if handle else [caption]
            data += _qr_raster(url) + b"\r\n" + "\r\n".join(text_lines).encode("ascii") + b"\r\n\r\n"
        data += b"\x1b\x61\x00\r\n"

    hPrinter = win32print.OpenPrinter(printer_name)
    try:
        win32print.StartDocPrinter(hPrinter, 1, ("Receipt", None, "RAW"))
        win32print.StartPagePrinter(hPrinter)
        win32print.WritePrinter(hPrinter, data)
        win32print.EndPagePrinter(hPrinter)
        win32print.EndDocPrinter(hPrinter)
    finally:
        win32print.ClosePrinter(hPrinter)
