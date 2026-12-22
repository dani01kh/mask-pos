"""Exact decimal calculations at the POS monetary boundary."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_CEILING

CENT = Decimal("0.01")


def decimal_amount(value) -> Decimal:
    try:
        result = Decimal(str(value if value is not None else 0))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Invalid monetary amount") from exc
    if not result.is_finite() or abs(result) > Decimal("1000000000000"):
        raise ValueError("Monetary amount is outside the supported range")
    return result


def cents(value) -> int:
    return int((decimal_amount(value) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def amount(value) -> float:
    return float(decimal_amount(value).quantize(CENT, rounding=ROUND_HALF_UP))


def whole_amount(value) -> float:
    return float(decimal_amount(value).to_integral_value(rounding=ROUND_CEILING))


def format_amount(value) -> str:
    value = amount(value)
    return f"${value:.0f}" if value.is_integer() else f"${value:.2f}"


def allocate_discount(line_totals, discount, *, whole_dollars=False):
    """Allocate currency units proportionally; the sum always equals the discount."""
    scale = 1 if whole_dollars else 100
    to_units = (lambda value: int(decimal_amount(value))) if whole_dollars else cents
    totals = [max(0, to_units(value)) for value in line_totals]
    total = sum(totals)
    remaining = min(total, max(0, to_units(discount)))
    shares = []
    remaining_base = total
    for base in totals:
        share = min(base, remaining) if base == remaining_base else min(base, int(
            (Decimal(remaining) * base / remaining_base).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )) if remaining_base else 0
        shares.append(share / scale)
        remaining -= share
        remaining_base -= base
    return shares


def refund_amount(total, sold_qty, previously_returned, requested_qty, already_refunded=0):
    """Allocate the recorded net line amount cumulatively across partial returns."""
    sold = int(sold_qty)
    previous = int(previously_returned)
    requested = int(requested_qty)
    if sold <= 0 or requested <= 0 or previous < 0 or previous + requested > sold:
        raise ValueError("Invalid return quantity")
    total_cents = cents(total)
    refunded_cents = cents(already_refunded)
    target = int((Decimal(total_cents) * (previous + requested) / sold).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(0, min(total_cents - refunded_cents, target - refunded_cents)) / 100
