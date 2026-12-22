# barcodes_pdf.py
# Label size: 5.9 cm (W) x 2.7 cm (H)
# EAN-13 barcode (scanner-friendly)
# Polished layout:
# - Bigger product name
# - Bigger, clearer price
# - NO barcode numbers printed under the bars

from __future__ import annotations

from pathlib import Path
import math
import tempfile
from uuid import uuid4

from reportlab.pdfgen import canvas
from reportlab.lib.units import cm, mm
from reportlab.graphics.shapes import Drawing
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.eanbc import Ean13BarcodeWidget


DEFAULT_LABEL_WIDTH_CM = 5.9
DEFAULT_LABEL_HEIGHT_CM = 2.7
LABEL_W = DEFAULT_LABEL_WIDTH_CM * cm
LABEL_H = DEFAULT_LABEL_HEIGHT_CM * cm


def label_geometry(width_cm=DEFAULT_LABEL_WIDTH_CM, height_cm=DEFAULT_LABEL_HEIGHT_CM, rotation=0):
    try:
        width, height = float(width_cm), float(height_cm)
        angle = float(rotation)
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter valid label width and height in centimeters.") from exc
    if not all(math.isfinite(value) and 0.5 <= value <= 30 for value in (width, height)):
        raise ValueError("Label width and height must be between 0.5 and 30 cm.")
    if angle not in (0, 90, 180, 270):
        raise ValueError("Select a label rotation of 0, 90, 180 or 270 degrees.")
    return width, height, int(angle)


def _digits_only(s: str) -> str:
    return "".join(ch for ch in str(s) if ch.isdigit())


def _ean13_check_digit(num12: str) -> str:
    digits = [int(c) for c in num12]
    odd_sum = sum(digits[0::2])
    even_sum = sum(digits[1::2])
    total = odd_sum + 3 * even_sum
    return str((10 - (total % 10)) % 10)


def to_ean13(code: str) -> str:
    d = _digits_only(code)
    if len(d) == 13:
        return d
    base12 = d.zfill(12)[:12]
    return base12 + _ean13_check_digit(base12)


def make_labels_pdf(labels, title="Mask POS Labels", *, width_cm=DEFAULT_LABEL_WIDTH_CM,
                    height_cm=DEFAULT_LABEL_HEIGHT_CM, rotation=0):
    width_cm, height_cm, rotation = label_geometry(width_cm, height_cm, rotation)
    label_w, label_h = width_cm * cm, height_cm * cm
    paper_size = (label_h, label_w) if rotation in (90, 270) else (label_w, label_h)
    out_dir = Path(tempfile.gettempdir()) / "mask_pos_pdfs"
    out_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = out_dir / f"labels_{uuid4().hex}.pdf"

    c = canvas.Canvas(str(pdf_path), pagesize=paper_size)
    c.setTitle(title)

    # Margins
    layout_scale = min(label_w / LABEL_W, label_h / LABEL_H)
    margin_x = 0.18 * cm * layout_scale
    margin_top = 0.15 * cm * layout_scale
    margin_bottom = 0.12 * cm * layout_scale

    # Typography (tuned for readability)
    name_font = 11 * layout_scale
    price_font = 16 * layout_scale

    for item in labels:
        name = str(item.get("name", "")).strip()
        try:
            price = float(item.get("price", 0.0))
        except Exception:
            price = 0.0

        raw_code = str(item.get("barcode", "")).strip()
        ean13 = to_ean13(raw_code)

        try:
            qty = int(item.get("qty", 1))
        except Exception:
            qty = 1
        if qty < 1:
            qty = 1

        for _ in range(qty):
            c.saveState()
            if rotation == 90:
                c.translate(label_h, 0)
            elif rotation == 180:
                c.translate(label_w, label_h)
            elif rotation == 270:
                c.translate(0, label_w)
            c.rotate(rotation)
            # -------- TOP: PRODUCT NAME --------
            top_y = label_h - margin_top

            name_text = name[:30]
            name_size = min(name_font, name_font * (label_w - 2 * margin_x) / max(1, c.stringWidth(name_text, "Helvetica-Bold", name_font)))
            c.setFont("Helvetica-Bold", name_size)
            c.drawCentredString(
                label_w / 2.0,
                top_y - name_font,
                name_text
            )

            # -------- PRICE (BIG & CLEAR) --------
            c.setFont("Helvetica-Bold", price_font)
            c.drawCentredString(
                label_w / 2.0,
                top_y - name_font - price_font - layout_scale,
                f"${price:.2f}"
            )

            # -------- BARCODE AREA --------
            barcode_top = top_y - name_font - price_font - 6 * layout_scale
            barcode_bottom = margin_bottom
            box_h = max(1, barcode_top - barcode_bottom)
            box_w = label_w - 2 * margin_x

            widget = Ean13BarcodeWidget(ean13)
            widget.barHeight = min(14 * mm * layout_scale, box_h)
            widget.barWidth = 0.35 * mm

            x0, y0, x1, y1 = widget.getBounds()
            w = (x1 - x0) or 1
            h = (y1 - y0) or 1

            scale = min(box_w / w, box_h / h)
            draw_w = w * scale
            draw_h = h * scale

            x = (label_w - draw_w) / 2.0
            y = barcode_bottom + (box_h - draw_h) / 2.0

            d = Drawing(draw_w, draw_h)
            widget.x = -x0
            widget.y = -y0
            d.add(widget)
            d.scale(scale, scale)
            renderPDF.draw(d, c, x, y)

            # ❌ NO barcode numbers printed

            c.restoreState()
            c.showPage()

    c.save()
    return pdf_path
