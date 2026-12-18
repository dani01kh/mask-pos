"""Shared settings and cent-accurate pricing for product groups and mixed bundles."""

from collections import defaultdict
from contextlib import closing
from pathlib import Path
import re

from money import allocate_discount, cents, whole_amount


DEFINITION_FIELDS = {"catalog_groups", "mixed_bundle_offers"}


def merge_match_key(name, price):
    return " ".join(str(name or "").split()).casefold(), cents(price)


def normalize_definition(field, record):
    if field not in DEFINITION_FIELDS or not isinstance(record, dict):
        raise ValueError("Choose a valid product group or mixed bundle.")
    name = " ".join(str(record.get("name") or "").split())[:100]
    price = cents(record.get("price"))
    if not name or record.get("price") is None or price < 0:
        raise ValueError("Enter a name and a valid price.")
    raw_items = record.get("items")
    if not isinstance(raw_items, dict) or not 2 <= len(raw_items) <= 100:
        raise ValueError("Add at least two different barcodes.")
    items = {}
    for barcode, quantity in raw_items.items():
        if not re.fullmatch(r"[0-9]{1,13}", str(barcode)):
            raise ValueError("Each product needs a valid barcode.")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 999:
            raise ValueError("Each quantity must be a whole number from 1 to 999.")
        items[str(barcode)] = quantity if field == "mixed_bundle_offers" else 1
    definition = {"name": name, "price": price / 100, "items": items}
    if field == "catalog_groups":
        primary = str(record.get("primary_barcode") or next(iter(items)))
        if not re.fullmatch(r"[0-9]{1,13}", primary):
            raise ValueError("Enter a primary barcode of up to 13 digits.")
        definition["primary_barcode"] = primary
    return definition


def get_definitions(config, field):
    records = config.get(field) or {}
    if not isinstance(records, dict):
        return {}
    valid = {}
    for key, record in records.items():
        try:
            valid[key] = normalize_definition(field, record)
        except ValueError:
            continue
    return valid


def save_definition(base_dir, field, key, record):
    from pos_security import update_config

    if field not in DEFINITION_FIELDS or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(key)):
        raise ValueError("Select a valid product group or mixed bundle.")
    definition = normalize_definition(field, record) if record is not None else None

    def change(config):
        records = get_definitions(config, field)
        if definition is None:
            records.pop(key, None)
        else:
            if field == "catalog_groups":
                codes = set(definition["items"]) | {definition["primary_barcode"]}
                for other_key, other in records.items():
                    other_codes = set(other["items"]) | {other["primary_barcode"]}
                    if other_key != key and other_codes & codes:
                        raise ValueError(f"A selected barcode is already in '{other['name']}'. Edit that group first.")
            records[key] = definition
        return {field: records}

    if field == "catalog_groups" and definition is not None:
        import pos_storage

        barcodes = list(definition["items"])
        placeholders = ",".join("?" for _ in barcodes)
        with pos_storage.operation("save_catalog_group"):
            with closing(pos_storage.connect(Path(base_dir) / "pos.db", timeout=5)) as conn:
                rows = conn.execute(f"""
                    SELECT name, sell_price FROM products
                    WHERE barcode IN ({placeholders}) AND COALESCE(is_deleted, 0) = 0
                      AND LOWER(TRIM(COALESCE(category, ''))) <> 'quick'
                """, barcodes).fetchall()
                if len(rows) != len(barcodes):
                    raise ValueError("Select active catalog products to merge.")
                if len({merge_match_key(row[0], row[1]) for row in rows}) != 1:
                    raise ValueError("Only products with the same name and selling price can be merged.")
                primary = definition["primary_barcode"]
                if primary not in definition["items"] and conn.execute(
                    "SELECT 1 FROM products WHERE barcode = ?", (primary,)
                ).fetchone():
                    raise ValueError("Choose a barcode in this set or enter a new barcode.")
                return get_definitions(update_config(base_dir, change), field)
    return get_definitions(update_config(base_dir, change), field)


def barcode_groups(groups):
    return {barcode: (key, group) for key, group in groups.items()
            for barcode in (*group["items"], group["primary_barcode"])}


def mixed_bundle_discounts(lines, bundles, *, whole_dollars=False):
    """Use each unit once and allocate each complete bundle's savings."""
    scale = 1 if whole_dollars else 100
    to_units = (lambda value: int(whole_amount(value))) if whole_dollars else cents
    available = defaultdict(list)
    base_totals = [to_units(line.get("line_total")) for line in lines]
    quantities = [int(line.get("qty") or 0) for line in lines]
    used = [0] * len(lines)
    discounts = [0] * len(lines)
    names = [[] for _ in lines]
    for index, line in enumerate(lines):
        if line.get("barcode") and line.get("product_id") and not line.get("manual_override") and quantities[index] > 0:
            available[line["barcode"]].append(index)

    def match(bundle):
        portions = []
        for barcode, needed in bundle["items"].items():
            for index in available[barcode]:
                take = min(needed, quantities[index] - used[index])
                if take:
                    total = base_totals[index]
                    qty = quantities[index]
                    before = (2 * total * used[index] + qty) // (2 * qty)
                    after = (2 * total * (used[index] + take) + qty) // (2 * qty)
                    portions.append((index, take, after - before))
                    needed -= take
                if not needed:
                    break
            if needed:
                return [], 0
        return portions, sum(part[2] for part in portions) - to_units(bundle["price"])

    while True:
        best_portions, best_saving, best_name = [], 0, ""
        for bundle in bundles.values():
            portions, saving = match(bundle)
            if saving > best_saving:
                best_portions, best_saving, best_name = portions, saving, bundle["name"]
        if not best_portions:
            break
        shares = allocate_discount([part[2] / scale for part in best_portions], best_saving / scale,
                                   whole_dollars=whole_dollars)
        for (index, quantity, _), share in zip(best_portions, shares):
            used[index] += quantity
            discounts[index] += to_units(share)
            if best_name not in names[index]:
                names[index].append(best_name)
    return [(discount / scale, labels) for discount, labels in zip(discounts, names)]
