import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class CashierWorkflowTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows desktop workflow")
    def test_scanned_offers_and_quick_items_through_checkout(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="maskpos-cashier-test-") as directory:
            env = dict(os.environ, MASKPOS_DATA_DIR=directory, MASKPOS_CLOUD_REST_URL="", MASKPOS_CLOUD_API_TOKEN="")
            program = '''
from pathlib import Path
from unittest.mock import patch
import json
import os
import sys
import tkinter as tk
from tkinter import messagebox, ttk
import pos_security

base = Path(sys.argv[1]).resolve()
os.environ["MASKPOS_DATA_DIR"] = str(base)
pos_security.save_manager_password(base, "cashier-test-password")
pos_security.update_config(base, {"mode": "standalone"})
original_init = tk.Tk.__init__
def hidden(self, *args, **kwargs):
    original_init(self, *args, **kwargs)
    self.withdraw()
tk.Tk.__init__ = hidden
def unexpected_error(title, message, **kwargs):
    raise AssertionError(f"{title}: {message}")
messagebox.showerror = unexpected_error
messagebox.showwarning = unexpected_error
messages = []
messagebox.showinfo = lambda *args, **kwargs: messages.append(args)
messagebox.askyesno = lambda *args, **kwargs: True

import app
import backend
import pos_logic
assert backend.BASE_DIR == base, (backend.BASE_DIR, base)
assert Path(pos_logic.DB_PATH).parent == base, (pos_logic.DB_PATH, base)
backend.backend_init(interactive=False)
assert backend.get_open_shift() is None, "The isolated database already has an open shift"
backend.open_shift(20)
legacy = "0123456789012"
other = "2345678901234"
backend.add_product("Same name", sell_price=5, stock_qty=2, barcode=legacy)
backend.add_product("Same name", sell_price=7, stock_qty=1, barcode=other)
backend.update_seasonal_sale_items({legacy: {"type": "price", "price": 4.50}}, enable=True)
(base / "cashier_recovery.json").write_text(json.dumps({"active_cart": {"lines": [
    {"product_id": None, "name": "Recovered item", "qty": 1, "price": 5, "is_quick": True},
]}}), encoding="utf-8")
ui = app.MaskPOS()
app.print_configured_receipt = lambda *args, **kwargs: True
ui.update_idletasks()
cashier = ui.pages["CashierPage"]
assert cashier._cashier_recovery_path.parent == base
assert cashier.cart_lines[0]["name"] == "Recovered item"
assert "Cart recovered" in cashier.cart_count_lbl.cget("text")
cashier.cart_lines.clear()
cashier.refresh_cart()

def quick_item_dialog(typed_name, expected_name, navigate=0):
    bindings = {}
    focused = []
    geometry_requests = []
    original_bind = ttk.Entry.bind
    original_focus = ttk.Entry.focus_set
    original_geometry = tk.Toplevel.geometry

    def capture_binding(widget, sequence=None, callback=None, add=None):
        if callback:
            bindings[widget, sequence] = callback
        return original_bind(widget, sequence, callback, add)

    def capture_focus(widget):
        focused.append(widget)
        return original_focus(widget)

    def capture_geometry(widget, value=None):
        if value is not None:
            geometry_requests.append(value)
        return original_geometry(widget, value)

    def fill_dialog(dialog):
        dialog.update_idletasks()
        width, height = max(560, dialog.winfo_reqwidth()), max(400, dialog.winfo_reqheight())
        x = max(0, (dialog.winfo_screenwidth() - width) // 2)
        y = max(0, (dialog.winfo_screenheight() - height) // 2)
        assert geometry_requests[-1] == f"{width}x{height}+{x}+{y}", geometry_requests
        assert dialog.geometry().endswith(f"+{x}+{y}"), dialog.geometry()
        form = dialog.winfo_children()[0].inner
        price = form.grid_slaves(row=0, column=1)[0]
        name = form.grid_slaves(row=1, column=1)[0]
        assert focused[-1] is price
        price.insert(0, "10")
        if not typed_name:
            bindings[price, "<Return>"](type("Event", (), {"widget": price})())
            return
        name.insert(0, typed_name)
        for _ in range(navigate):
            bindings[name, "<Down>"](None)
        bindings[name, "<Return>"](None)

    with (patch.object(ttk.Entry, "bind", capture_binding),
          patch.object(ttk.Entry, "focus_set", capture_focus),
          patch.object(tk.Toplevel, "geometry", capture_geometry),
          patch.object(cashier, "wait_window", fill_dialog)):
        result = cashier._prompt_quick_item()
    assert result["name"] == expected_name, result
    return result

assert quick_item_dialog("ja", "Jacket") == {"name": "Jacket", "price": 10, "barcode": ""}
assert quick_item_dialog("sh", "Shirt", navigate=1)["name"] == "Shirt"
assert quick_item_dialog("Windbreaker", "Windbreaker")["name"] == "Windbreaker"
assert quick_item_dialog("win", "Windbreaker")["name"] == "Windbreaker"
assert quick_item_dialog("", "Quick item")["name"] == "Quick item"

def scan(code):
    cashier.scan_entry.delete(0, tk.END)
    cashier.scan_entry.insert(0, code)
    cashier._scan_entry_return()

scan("2*")
scan(legacy[1:])
assert len(cashier.cart_lines) == 1, cashier.cart_lines
assert (cashier.cart_lines[0]["barcode"], cashier.cart_lines[0]["line_total"]) == (legacy, 9)
cashier._picker_query.set("Same name")
cashier._add_from_picker_keyboard(None)
assert len(cashier.cart_lines) == 1, "Picked an ambiguous same-name result"
cashier._picker_query.set(other)
cashier._add_from_picker_keyboard(None)
cashier.add_or_increment_quick_item("Manual item", 2)
cashier.add_or_increment_quick_item("  manual   ITEM  ", 2)
cashier.add_or_increment_quick_item("Manual item", 3)
assert len(cashier.cart_lines) == 4, cashier.cart_lines
assert cashier.cart_lines[2]["qty"] == 2, cashier.cart_lines

def descendants(parent):
    for child in parent.winfo_children():
        yield child
        yield from descendants(child)

def press(parent, label):
    next(w for w in descendants(parent) if isinstance(w, tk.Button) and w.cget("text") == label).invoke()

gift_items = [
    {"name": "Jacket (SALE -20%)", "qty": 2, "price": 20},
    {"name": "Shoes", "qty": 1, "price": 30},
    {"name": "Shirt", "qty": 1, "price": 15},
]
def choose_gifts(button, clear=False):
    def choose(dialog, window=None):
        if clear:
            press(dialog, "Clear All")
            next(w for w in descendants(dialog) if isinstance(w, tk.Checkbutton) and w.cget("text") == "Jacket").invoke()
        press(dialog, button)
    with patch.object(tk.Toplevel, "wait_window", choose):
        return cashier._select_gift_receipts(gift_items)

separate = choose_gifts("Print Separately")
assert [(batch[0]["name"], batch[0]["qty"]) for batch in separate] == [("Jacket", 2), ("Shoes", 1), ("Shirt", 1)]
assert all(len(batch) == 1 for batch in separate)
units = choose_gifts("One per Unit", clear=True)
assert len(units) == 2 and all(batch[0]["name"] == "Jacket" and batch[0]["qty"] == 1 for batch in units)
assert len(choose_gifts("Print Together")[0]) == 3
assert choose_gifts("Cancel") is None
def correct_gift_quantity(dialog, window=None):
    spin = next(w for w in descendants(dialog) if isinstance(w, tk.Spinbox))
    spin.delete(0, tk.END)
    spin.insert(0, "1.5")
    press(dialog, "Print Separately")
    assert dialog.winfo_exists()
    spin.delete(0, tk.END)
    spin.insert(0, "1")
    press(dialog, "Print Separately")
with (patch.object(tk.Toplevel, "wait_window", correct_gift_quantity),
      patch.object(messagebox, "showerror") as invalid_quantity):
    corrected = cashier._select_gift_receipts(gift_items)
    assert invalid_quantity.call_count == 1 and corrected[0][0]["qty"] == 1
assert gift_items[0]["name"] == "Jacket (SALE -20%)" and gift_items[0]["qty"] == 2
with (patch.object(app, "print_configured_gift_receipt", side_effect=[True, False]) as gift_printer,
      patch.object(messagebox, "showwarning") as warning):
    assert not cashier._print_gift_receipts({"id": 1}, separate)
    assert gift_printer.call_count == 2 and "Sent 1 of 3" in warning.call_args.args[1]
import receipt_pdf
with patch.object(receipt_pdf.tempfile, "gettempdir", return_value=str(base)):
    pdfs = [receipt_pdf.create_gift_receipt_pdf("Mask POS", {"id": 1, "receipt_code": "123", "created_at": "2026-12-18"}, batch)
            for batch in separate]
    assert len(set(pdfs)) == 3 and all(path.read_bytes().startswith(b"%PDF") for path in pdfs)

cashier.primary_action_btn.invoke()
assert cashier._stage == "cash"
amount = next(w for w in descendants(cashier.cash_frame) if type(w) is tk.Entry)
assert amount.get() == "23.00"
amount.delete(0, tk.END)
amount.insert(0, "30")
press(cashier.cash_frame, "Exact Cash")
assert amount.get() == "23.00"
press(cashier.cash_frame, "Customer & Discounts")
assert cashier._stage == "review"
review = [cashier.review_tree.item(iid, "values") for iid in cashier.review_tree.get_children()]
assert review[0][1] == "$5.00" and review[0][-1] == "$9.00", review
press(cashier.review_frame, "Order Discount")
discount = ui.grab_current()
entry = next(w for w in descendants(discount) if type(w) is tk.Entry)
entry.delete(0, tk.END)
entry.insert(0, "10")
press(discount, "Apply")
discounted_review = [cashier.review_tree.item(iid, "values")[-1] for iid in cashier.review_tree.get_children()]
assert discounted_review == ["$8.22", "$6.39", "$3.65", "$2.74"], discounted_review
cashier.primary_action_btn.invoke()
assert cashier._stage == "cash"
amount = next(w for w in descendants(cashier.cash_frame) if type(w) is tk.Entry)
assert amount.get() == f"{app.whole_money_round_up(23 * 0.9):.2f}"
press(cashier.cash_frame, "Customer & Discounts")
press(cashier.review_frame, "Order Discount")
discount = ui.grab_current()
entry = next(w for w in descendants(discount) if type(w) is tk.Entry)
assert float(entry.get()) == 10
press(discount, "Clear")
cashier.primary_action_btn.invoke()
assert cashier._stage == "cash"
assert not backend.list_quick_products(), "Payment preview created catalog rows"
assert cashier.primary_action_btn.cget("state") == "normal", cashier.primary_action_btn.cget("text")
def choose_three_gifts(dialog, window=None):
    assert dialog.title() == "Gift Receipts", dialog.title()
    checkboxes = [w for w in descendants(dialog) if isinstance(w, tk.Checkbutton)]
    assert len(checkboxes) == 4
    checkboxes[-1].invoke()
    press(dialog, "Print Separately")
cashier.gift_var.set(True)
with (patch.object(tk.Toplevel, "wait_window", choose_three_gifts),
      patch.object(app, "print_configured_gift_receipt", return_value=True) as gift_printer):
    cashier.primary_action_btn.invoke()
    assert gift_printer.call_count == 3
    assert all(len(call.args[2]) == 1 for call in gift_printer.call_args_list)
cashier.gift_var.set(False)
assert not cashier.cart_lines, (cashier._stage, cashier._processing_sale, messages)
assert backend.find_product_by_barcode(legacy)["stock_qty"] == 0
assert backend.find_product_by_barcode(other)["stock_qty"] == 0
assert len(backend.list_quick_products()) == 2
quick = backend.get_or_create_quick_product(" manual item ", 2)
assert len(backend.list_quick_products()) == 2
assert quick["sell_price"] == 2
sales = backend.search_sales()
assert len(sales) == 1, sales
sale, items = backend.get_sale_receipt_data(sales[0]["id"])
assert sale["total_amount"] == 23 and len(items) == 4, (dict(sale), items)

same_code = "9876543212345"
with patch.object(cashier, "_prompt_quick_item", return_value={"name": "Scanned quick", "price": 8, "barcode": same_code}) as prompt:
    scan(same_code)
    scan(same_code)
assert prompt.call_count == 1
assert cashier.cart_lines[0]["qty"] == 2

backend.set_seasonal_sale_enabled(False)
missing_barcode = "9988776655443"
backend.update_seasonal_sale_items({missing_barcode: {"type": "percent", "pct": 30}})
app._seasonal_sale_manager_window(ui)
manager = ui.grab_current()
widgets = list(descendants(manager))
results = next(w for w in widgets if isinstance(w, ttk.Treeview) and "preview" in w["columns"])
offers = next(w for w in widgets if isinstance(w, ttk.Treeview) and "offer" in w["columns"])
assert any(offers.item(iid, "values")[0] == "Barcode needs a product" for iid in offers.get_children())
find = next(w for w in widgets if isinstance(w, tk.Button) and w.cget("text") == "Find by Name or Barcode")
search = next(w for w in find.master.winfo_children() if isinstance(w, ttk.Entry))
search.insert(0, other)
find.invoke()
selected, = results.selection()
assert results.item(selected, "values")[3:] == ("$6", other)
next(w for w in widgets if isinstance(w, tk.Button) and w.cget("text") == "Save & Turn On").invoke()
assert backend.get_seasonal_sale_enabled()
assert backend.get_seasonal_sales_map()[other] == {"type": "percent", "pct": 20}
assert backend.get_seasonal_sales_map()[legacy] == {"type": "price", "price": 4.50}
manager.destroy()
scan(other)
assert cashier.cart_lines[-1]["line_total"] == 6
scan("2*")
scan(other)
assert cashier.cart_lines[-1]["line_total"] == 17
discounted = cashier.tree.item(cashier.tree.get_children()[-1], "values")
assert "WAS $7.00" in discounted[0] and discounted[1] == "$5.67" and discounted[-1] == "$17.00", discounted

cashier.cart_lines.clear()
backend.set_seasonal_sale_enabled(False)
backend.adjust_stock(backend.find_product_by_barcode(legacy)["id"], 2)
backend.adjust_stock(backend.find_product_by_barcode(other)["id"], 5)
third = "1999876543210"
backend.add_product("Bundle partner", sell_price=4, stock_qty=3, barcode=third)
same_price_code = "1999876543211"
backend.add_product("Same name", sell_price=5, stock_qty=5, barcode=same_price_code)
second_group_codes = {"1999876543212", "1999876543213"}
for code in second_group_codes:
    backend.add_product("Another duplicate", sell_price=9, stock_qty=1, barcode=code)
products = ui._get_page("ProductsPage")
legacy_id = backend.find_product_by_barcode(legacy)["id"]
products.prod_tree.selection_set(str(legacy_id))
products.on_select(None)
press(products, "Merge Items")
merge = ui.grab_current()
widgets = list(descendants(merge))
entries = [w for w in widgets if isinstance(w, ttk.Entry)]
group_name, group_price, primary_barcode, group_search = entries
results = next(w for w in widgets if isinstance(w, ttk.Treeview) and "stock" in w["columns"])
assert any(isinstance(w, ttk.Scrollbar) for w in results.master.winfo_children()), "Result table is obscured by its container"
groups = {root: set(results.get_children(root)) for root in results.get_children()}
assert set(map(frozenset, groups.values())) == {frozenset({legacy, same_price_code}), frozenset(second_group_codes)}, groups
assert group_search.get() == ""
assert all(results.item(root, "open") for root in groups)
assert len({results.item(root, "tags") for root in groups}) == 2
matching_root = next(root for root, codes in groups.items() if codes == {legacy, same_price_code})
results.selection_set(matching_root)
results.event_generate("<<TreeviewSelect>>")
components = next(w for w in widgets if isinstance(w, ttk.Treeview) and "quantity" in w["columns"])
assert set(components.get_children()) == {legacy, same_price_code}
assert set(results.selection()) == {legacy, same_price_code}
assert results.item(matching_root, "text").startswith("☑")
assert group_name.get() == "Same name" and group_price.get() == "5" and primary_barcode.get() == same_price_code
results.selection_remove(same_price_code)
results.event_generate("<<TreeviewSelect>>")
assert set(components.get_children()) == {legacy}
assert results.item(matching_root, "text").startswith("◩")
results.selection_add(same_price_code)
results.event_generate("<<TreeviewSelect>>")
assert set(components.get_children()) == {legacy, same_price_code}
press(merge, "All Duplicates")
assert group_search.get() == "" and len(results.get_children()) == 2
second_root = next(root for root in results.get_children() if set(results.get_children(root)) == second_group_codes)
results.selection_set(second_root)
results.event_generate("<<TreeviewSelect>>")
assert set(components.get_children()) == second_group_codes, components.get_children()
assert group_name.get() == "Another duplicate" and group_price.get() == "9"
matching_root = next(root for root in results.get_children() if set(results.get_children(root)) == {legacy, same_price_code})
results.selection_set(matching_root)
results.event_generate("<<TreeviewSelect>>")
assert set(components.get_children()) == {legacy, same_price_code}
group_search.delete(0, tk.END)
group_search.insert(0, other)
assert not results.get_children(), "A product with a different price appeared as a merge candidate"
press(merge, "All Duplicates")
def save_selected_merge():
    group_name.delete(0, tk.END)
    group_name.insert(0, "6602")
    group_price.delete(0, tk.END)
    group_price.insert(0, "7")
    primary_barcode.delete(0, tk.END)
    primary_barcode.insert(0, "6602")
    press(merge, "Merge Selected")
    saved = backend.get_saved_offer_definitions("catalog_groups")
    assert len(saved) == 1 and set(next(iter(saved.values()))["items"]) == {legacy, same_price_code}
save_selected_merge()
assert {code for root in results.get_children() for code in results.get_children(root)} == second_group_codes
press(merge, "Undo Merge")
assert not backend.get_saved_offer_definitions("catalog_groups")
assert {code for root in results.get_children() for code in results.get_children(root)} == second_group_codes | {legacy, same_price_code}
matching_root = next(root for root in results.get_children() if set(results.get_children(root)) == {legacy, same_price_code})
results.selection_set(matching_root)
results.event_generate("<<TreeviewSelect>>")
save_selected_merge()
merge.destroy()
scan(legacy)
scan("6602")
assert [(line["barcode"], line["qty"], line["price"]) for line in cashier.cart_lines] == [("6602", 2, 7)]

backend.set_bundle_offers_enabled(False)
backend.save_offer_definition("mixed_bundle_offers", "test-mix", {
    "name": "Mixed set", "price": 13, "items": {same_price_code: 1, third: 2},
})
scan("2*")
scan(third)
assert sum(line["line_total"] for line in cashier.cart_lines) == 20
assert all(float(line["line_total"]).is_integer() for line in cashier.cart_lines)
cashier.checkout_customer = backend.upsert_customer("+96170123456", "Test Customer")
cashier.primary_action_btn.invoke()
assert cashier._stage == "cash"
widgets = list(descendants(cashier.cash_frame))
next(w for w in widgets if isinstance(w, tk.Radiobutton) and w.cget("text") == "Partial payment").invoke()
payment = next(w for w in widgets if type(w) is tk.Entry)
payment.delete(0, tk.END)
payment.insert(0, "5")
cashier.primary_action_btn.invoke()
assert not cashier.cart_lines, (cashier._stage, messages)
assert backend.find_product_by_barcode(legacy)["stock_qty"] == 2
assert backend.find_product_by_barcode(same_price_code)["stock_qty"] == 3
assert backend.find_product_by_barcode(other)["stock_qty"] == 5
assert "PartialPaymentsPage" not in ui._page_factories
cashier.add_or_increment_quick_item("Catalog item", 3, same_code)
cashier.primary_action_btn.invoke()
assert cashier._stage == "cash"
payment_panel = cashier.cash_frame
cashier.partial_payments_btn.invoke()
accounts = cashier.partial_payments_panel
assert accounts.winfo_toplevel() is ui and accounts.winfo_manager() == "place"
assert cashier.primary_action_btn.cget("state") == "disabled"
assert cashier.cart_lines[0]["name"] == "Catalog item"
accounts.query.insert(0, "Test Customer")
accounts.refresh()
uid, = accounts.table.get_children()
assert accounts.table.item(uid, "values")[-1] == "$15"
accounts.table.selection_set(uid)
accounts._select_account(None)
accounts.amount.set("5")
accounts.method.set("Whish")
accounts.pay.invoke()
assert accounts.table.item(uid, "values")[-1] == "$10"
assert accounts.amount.get() == ""
accounts.amount.set("10")
accounts.method.set("Cash")
accounts.pay.invoke()
assert not accounts.table.get_children()
assert "Remaining balance $0" in accounts.status.get(), accounts.status.get()
assert len(accounts.history.get_children()) == 3
assert accounts.undo.cget("state") == "normal"
accounts.undo.invoke()
assert "Payment undone." in accounts.status.get(), accounts.status.get()
assert accounts.table.item(uid, "values")[-1] == "$10"
assert len(accounts.history.get_children()) == 4
accounts.amount.set("10")
accounts.pay.invoke()
accounts.settled.set(True)
accounts.refresh()
assert accounts.table.item(uid, "values")[-1] == "$0"
press(accounts, "Back to Register")
assert not accounts.winfo_manager()
assert cashier._stage == "cash" and cashier.cash_frame is payment_panel
assert cashier.primary_action_btn.cget("state") == "normal"
cashier.primary_action_btn.invoke()
assert not cashier.cart_lines
assert backend.find_product_by_barcode(same_code)["category"] == "General"
assert [row["barcode"] for row in backend.list_products("Catalog item")] == [same_code]
assert not backend.list_products("Manual item")
stock_code = "8888888888881"
backend.add_product("Restock example", sell_price=5, stock_qty=0, barcode=stock_code)
backend.add_product("Restock example", sell_price=7, stock_qty=0, barcode="8888888888882")
scan(stock_code)
scan(stock_code)
cashier.primary_action_btn.invoke()
cashier.primary_action_btn.invoke()
assert not cashier.cart_lines
assert backend.find_product_by_barcode(stock_code)["stock_qty"] == -2
products = ui._get_page("ProductsPage")
products.name_e.insert(0, "Restock example")
products.price_e.insert(0, "5")
products.stock_e.insert(0, "3")
press(products, "Add Stock to Existing Product")
assert backend.find_product_by_barcode(stock_code)["stock_qty"] == 1
assert backend.find_product_by_barcode("8888888888882")["stock_qty"] == 0
assert len(backend.list_products("Restock example")) == 2
products.prod_tree.selection_set(str(backend.find_product_by_barcode(stock_code)["id"]))
products.on_select(None)
with (patch.object(app.simpledialog, "askinteger", return_value=2),
      patch.object(app, "print_configured_barcodes", return_value=True) as printer):
    press(products, "Print Barcode")
    assert backend.find_product_by_barcode(stock_code)["stock_qty"] == 1
    assert printer.call_args.args[0][0]["qty"] == 2
    press(products, "Print + Add Stock")
    assert backend.find_product_by_barcode(stock_code)["stock_qty"] == 3
with (patch.object(app.simpledialog, "askinteger", return_value=2),
      patch.object(app, "print_configured_barcodes", return_value=False),
      patch.object(messagebox, "showwarning")):
    press(products, "Print + Add Stock")
    assert backend.find_product_by_barcode(stock_code)["stock_qty"] == 3

price_code = "8888888888883"
pos_logic.add_product("Manual price test", sell_price=30, stock_qty=5, barcode=price_code)
backend.update_seasonal_sale_items({price_code: {"type": "percent", "pct": 20}}, enable=True)
scan(price_code)
assert cashier.cart_lines[0]["line_total"] == 24
cashier.tree.selection_set(cashier.tree.get_children()[0])
price_bindings = {}
original_bind = tk.Toplevel.bind
def capture_price_binding(widget, sequence=None, callback=None, add=None):
    if callback:
        price_bindings[sequence] = callback
    return original_bind(widget, sequence, callback, add)
with patch.object(tk.Toplevel, "bind", capture_price_binding):
    cashier.set_line_discount()
dialog = ui.grab_current()
price_entry = next(w for w in descendants(dialog) if type(w) is tk.Entry)
price_entry.delete(0, tk.END)
price_entry.insert(0, "20")
assert price_bindings["<Return>"](None) == "break"
assert cashier.cart_lines[0]["line_total"] == 20
assert backend.find_product_by_barcode(price_code)["sell_price"] == 30
from types import SimpleNamespace
assert ui._global_key_handler(SimpleNamespace(keysym="Return", char=chr(13), widget="closed-price-dialog")) is None
cashier.primary_action_btn.invoke()
cashier.primary_action_btn.invoke()
assert not cashier.cart_lines and backend.find_product_by_barcode(price_code)["stock_qty"] == 4
with (patch.object(app, "list_printers", return_value=["Test barcode printer"]),
      patch.object(app, "barcode_printer_paper_size", return_value=(5.9, 2.7)),
      patch.object(app, "apply_barcode_printer_paper_size", return_value=(True, "Saved")) as apply_size,
      patch.object(app, "test_print_barcode_configured", return_value=True) as test_label):
    settings = ui._get_page("SettingsPage")
    settings.bc_printer_var.set("Test barcode printer")
    settings.bc_width_var.set("5.5")
    settings.bc_height_var.set("3.2")
    settings.bc_rotation_var.set("90")
    def settings_press(label):
        next(w for w in descendants(settings) if isinstance(w, ttk.Button) and w.cget("text") == label).invoke()
    settings_press("Save Label Settings")
    cfg = backend.get_barcode_printer_config()
    assert (cfg["barcode_label_width_cm"], cfg["barcode_label_height_cm"], cfg["barcode_label_rotation"]) == (5.5, 3.2, 90)
    settings_press("Apply Size to Printer")
    apply_size.assert_called_once_with("Test barcode printer", "5.5", "3.2", "90")
    settings_press("Test Label")
    test_label.assert_called_once()
    settings_press("Reset Size")
    assert (settings.bc_width_var.get(), settings.bc_height_var.get(), settings.bc_rotation_var.get()) == ("5.9", "2.7", "0")
ui.destroy()
backend.stop_backend()
'''
            result = subprocess.run([sys.executable, "-B", "-c", program, directory], cwd=project, env=env,
                                    capture_output=True, text=True, timeout=90,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
