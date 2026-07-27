"""Return/exchange policy helpers shared by checkout, receipts, and returns."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import re


WINDOW_TAG = "RETURN_WINDOW_DAYS"
DEADLINE_TAG = "RETURN_DEADLINE"
OVERRIDE_TAG = "RETURN_WINDOW_OVERRIDE"


def normalize_return_window_days(value, *, strict: bool = False) -> int:
    """Return 0 for unlimited, otherwise a positive whole number of days."""
    text = str(value if value is not None else "").strip()
    if not text:
        return 0
    try:
        number = float(text)
        days = int(number)
    except Exception as exc:
        if strict:
            raise ValueError("Return/exchange period must be a whole number of days.") from exc
        return 0
    if number != days or days < 0:
        if strict:
            raise ValueError("Return/exchange period must be a whole number of days.")
        return 0
    if days > 3650:
        if strict:
            raise ValueError("Return/exchange period cannot exceed 3,650 days.")
        return 3650
    return days


def _row_get(obj, key, default=None):
    try:
        if isinstance(obj, dict):
            return obj.get(key, default)
        if hasattr(obj, "keys") and key in obj.keys():
            return obj[key]
    except Exception:
        pass
    return default


def _parse_date(value) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    for candidate in (text, text[:19], text[:10]):
        try:
            return datetime.fromisoformat(candidate).date()
        except Exception:
            pass
    return None


def _note_value(notes: str, key: str) -> str:
    prefix = f"{key}="
    for part in str(notes or "").split(";"):
        part = part.strip()
        if part.upper().startswith(prefix):
            return part.split("=", 1)[1].strip()
    return ""


def append_return_policy_snapshot(notes: str, days, sold_at=None) -> str:
    """Snapshot the active policy into sale notes so later setting changes are not retroactive."""
    normalized = normalize_return_window_days(days, strict=True)
    kept = []
    for part in str(notes or "").split(";"):
        clean = part.strip()
        if not clean:
            continue
        upper = clean.upper()
        if upper.startswith(f"{WINDOW_TAG}=") or upper.startswith(f"{DEADLINE_TAG}="):
            continue
        kept.append(clean)

    kept.append(f"{WINDOW_TAG}={normalized}")
    if normalized > 0:
        sale_day = _parse_date(sold_at) or date.today()
        kept.append(f"{DEADLINE_TAG}={(sale_day + timedelta(days=normalized)).isoformat()}")
    return ";".join(kept)


def return_policy_for_sale(sale, *, today=None) -> dict:
    """Describe the policy saved on a sale and whether it is currently expired."""
    notes = str(_row_get(sale, "notes", "") or "")
    raw_days = _note_value(notes, WINDOW_TAG)

    # Receipts created before this feature deliberately retain the old unlimited policy.
    if raw_days == "":
        return {
            "limited": False,
            "legacy": True,
            "days": 0,
            "deadline": None,
            "deadline_iso": "",
            "expired": False,
        }

    days = normalize_return_window_days(raw_days)
    if days <= 0:
        return {
            "limited": False,
            "legacy": False,
            "days": 0,
            "deadline": None,
            "deadline_iso": "",
            "expired": False,
        }

    deadline = _parse_date(_note_value(notes, DEADLINE_TAG))
    if deadline is None:
        sold_day = _parse_date(_row_get(sale, "created_at", ""))
        if sold_day is not None:
            deadline = sold_day + timedelta(days=days)

    check_day = _parse_date(today) if today is not None else date.today()
    check_day = check_day or date.today()
    expired = bool(deadline is not None and check_day > deadline)
    return {
        "limited": True,
        "legacy": False,
        "days": days,
        "deadline": deadline,
        "deadline_iso": deadline.isoformat() if deadline else "",
        "expired": expired,
    }


def return_policy_receipt_lines(sale) -> list[str]:
    policy = return_policy_for_sale(sale)
    if not policy["limited"]:
        return []
    lines = [f"Return / exchange: {policy['days']} days"]
    deadline = policy.get("deadline")
    if deadline:
        lines.append(f"Eligible through: {deadline.strftime('%d %b %Y')}")
    return lines


def return_policy_status_text(sale) -> str:
    policy = return_policy_for_sale(sale)
    if not policy["limited"]:
        return "No return/exchange deadline applies to this receipt."
    deadline = policy.get("deadline")
    deadline_text = deadline.strftime("%d %b %Y") if deadline else "the saved deadline"
    if policy["expired"]:
        return f"Return period expired on {deadline_text}."
    return f"Return/exchange eligible through {deadline_text} ({policy['days']} days)."


def return_window_override_requested(notes: str) -> bool:
    raw = _note_value(notes, OVERRIDE_TAG).strip().lower()
    return raw in {"1", "true", "yes", "approved"}


def add_return_window_override(notes: str, approved_by: str = "Manager") -> str:
    parts = [str(notes or "").strip().strip(";"), f"{OVERRIDE_TAG}=1"]
    approver = re.sub(r"[;\r\n]+", " ", str(approved_by or "Manager")).strip() or "Manager"
    parts.append(f"RETURN_WINDOW_OVERRIDE_BY={approver}")
    return ";".join(part for part in parts if part)
