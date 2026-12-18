"""Run with: python -B -m unittest discover -s tests -v (temporary data only)."""
from contextlib import closing
import gc
import hashlib
import hmac
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock
from concurrent.futures import ThreadPoolExecutor

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
BOOTSTRAP = tempfile.TemporaryDirectory(prefix="maskpos-tests-")
os.environ["MASKPOS_DATA_DIR"] = BOOTSTRAP.name
os.environ["MASKPOS_CLOUD_REST_URL"] = ""
os.environ["MASKPOS_CLOUD_API_TOKEN"] = ""
os.environ.pop("MASKPOS_LAN_TOKEN", None)

import requests
import uvicorn
import server
os.chdir(PROJECT)
import backend
import pos_logic as logic
import pos_security as security
import pos_storage
import supabase_sync as sync
from db_recovery import stage_restore, apply_pending_restore
from money import amount, allocate_discount


class ReliabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.socket = socket.socket()
        cls.socket.bind(("127.0.0.1", 0))
        cls.url = f"http://127.0.0.1:{cls.socket.getsockname()[1]}"
        cls.host = uvicorn.Server(uvicorn.Config(server.app, log_level="critical", access_log=False))
        cls.thread = threading.Thread(target=cls.host.run, kwargs={"sockets": [cls.socket]}, daemon=True)
        cls.thread.start()
        for _ in range(100):
            if cls.host.started:
                break
            time.sleep(.02)
        if not cls.host.started:
            raise RuntimeError("Test server failed to start")

    @classmethod
    def tearDownClass(cls):
        cls.host.should_exit = True
        cls.thread.join(5)
        cls.socket.close()
        BOOTSTRAP.cleanup()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="maskpos-case-")
        self.base = Path(self.directory.name)
        server.BASE_DIR = backend.BASE_DIR = self.base
        server.DB_PATH = self.base / "pos.db"
        backend.CONFIG_PATH = self.base / "pos_config.json"
        logic.DB_PATH = str(server.DB_PATH)
        logic.init_db()
        security.save_manager_password(self.base, "test-manager-938!")
        self.token = security.device_token(self.base, create=True)
        self.headers = {"Authorization": "Bearer " + self.token}
        backend._MODE = "host"
        backend.BASE_URL = self.url
        backend._MANAGER_SESSION = ""
        sync.SUPABASE_REST_URL = sync.SUPABASE_KEY = ""
        sync._AUTHORITATIVE_HOST = False
        self.protocol_patch = patch.object(sync, "_ensure_cloud_protocol")
        self.protocol_patch.start()
        self.addCleanup(self.protocol_patch.stop)
        security._FAILURES.clear()
        server._CHALLENGES.clear()
        server._MANAGER_SESSIONS.clear()
        logic.add_product("Test item", sell_price=2.5, stock_qty=20, barcode="1234567890128")
        self.product = int(logic.list_products()[0]["id"])
        logic.open_shift(20)

    def tearDown(self):
        sync.SUPABASE_REST_URL = sync.SUPABASE_KEY = ""
        gc.collect()
        self.directory.cleanup()

    def post(self, path, payload, headers=None):
        return requests.post(self.url + path, json=payload, headers=headers or self.headers, timeout=5)

    def cart(self):
        return [{"product_id": self.product, "name": "Test item", "price": 2.5, "qty": 2, "line_total": 5}]

    def count(self, table):
        with closing(sqlite3.connect(logic.DB_PATH)) as conn:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_normal_launch_reuses_saved_cloud_connection(self):
        security.update_config(self.base, {"mode": "cloud"})
        with (patch.object(backend, "supabase_emergency_enabled", return_value=True),
              patch.object(backend, "_tk_choose_mode") as chooser,
              patch.object(backend, "_start_cloud_sync_if_local") as start_sync,
              patch.object(backend, "_start_periodic_backup_if_local")):
            backend.backend_init(interactive=True, reuse_saved_connection=True)
            chooser.assert_not_called()
            start_sync.assert_called_once()
            self.assertEqual(backend.connection_role(), "CLOUD")

    def test_first_launch_and_host_still_choose_connection(self):
        with (patch.object(backend, "supabase_emergency_enabled", return_value=False),
              patch.object(backend, "_tk_choose_mode", return_value=("__cancel__", "", 8000)) as chooser):
            for mode in ("", "host", "connect", "cloud"):
                with self.subTest(mode=mode):
                    chooser.reset_mock()
                    security.update_config(self.base, {"mode": mode})
                    with self.assertRaises(SystemExit) as cancelled:
                        backend.backend_init(interactive=True, reuse_saved_connection=True)
                    self.assertEqual(cancelled.exception.code, 0)
                    chooser.assert_called_once()

    def test_startup_returns_while_offsite_backup_is_waiting(self):
        upload_started = threading.Event()
        finish_upload = threading.Event()

        def upload(_path):
            upload_started.set()
            return finish_upload.wait(5)

        with (patch.object(backend, "_upload_backup_offsite", side_effect=upload),
              patch.object(backend, "_BACKUP_STOP_EVENT", threading.Event()),
              patch.object(backend, "_BACKUP_THREAD", None)):
            startup = threading.Thread(target=backend._start_periodic_backup_if_local)
            startup.start()
            try:
                self.assertTrue(upload_started.wait(3))
                startup.join(1)
                self.assertFalse(startup.is_alive(), "Opening the register is waiting on its backup upload")
                self.assertTrue(backend._BACKUP_THREAD.is_alive())
            finally:
                backend._BACKUP_STOP_EVENT.set()
                finish_upload.set()
                startup.join(5)
                if backend._BACKUP_THREAD is not None:
                    backend._BACKUP_THREAD.join(5)

    def test_receipt_social_links_save_only_valid_profiles(self):
        self.assertEqual(backend.get_receipt_social_links(), {
            "Instagram": "https://www.instagram.com/themaskwear/",
            "Facebook": "https://www.facebook.com/themaskwear/",
        })
        instagram = "https://www.instagram.com/example_store/"
        self.assertEqual(backend.set_receipt_social_links("@example_store", ""), {"Instagram": instagram})
        with self.assertRaises(ValueError):
            backend.set_receipt_social_links("@another_store", "https://facebook.com.example.test/page")
        self.assertEqual(backend.get_receipt_social_links(), {"Instagram": instagram})
        facebook = "https://www.facebook.com/profile.php?id=12345"
        self.assertEqual(backend.set_receipt_social_links("", facebook), {"Facebook": facebook})
        self.assertEqual(backend.set_receipt_social_links("", ""), {})
        self.assertEqual(backend.get_receipt_social_links(), {})

    def test_auth_required_and_health_redacted(self):
        self.assertEqual(requests.get(self.url + "/products/list", timeout=5).status_code, 401)
        self.assertNotIn("db_path", requests.get(self.url + "/health", timeout=5).json())
        self.assertEqual(self.post("/products/delete", {"product_id": self.product}).status_code, 403)

    def test_complete_cloud_download_crosses_twenty_pages(self):
        sync.SUPABASE_REST_URL = "https://example.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        def page(url, **kwargs):
            params = kwargs["params"]
            self.assertNotIn("offset", params)
            after = int(params.get("id", "gt.0").split(".")[1])
            rows = [{"id": value} for value in range(after + 1, min(21005, after + params["limit"]) + 1)]
            return Mock(status_code=200, json=Mock(return_value=rows))
        with patch.object(requests, "get", side_effect=page):
            rows = sync._fetch_cloud_table("sale_items")
        self.assertEqual(len(rows), 21005)
        self.assertEqual(rows[-1]["id"], 21005)

    def test_cloud_reader_rejects_partial_or_nonadvancing_pages(self):
        sync.SUPABASE_REST_URL = "https://example.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        with patch.object(requests, "get", return_value=Mock(status_code=200, json=Mock(return_value={"error": "bad page"}))):
            with self.assertRaisesRegex(RuntimeError, "invalid page"):
                sync._fetch_cloud_table("sales")
        with patch.object(requests, "get", return_value=Mock(status_code=200, json=Mock(return_value=[{"id": 1}]))):
            with self.assertRaisesRegex(RuntimeError, "non-advancing"):
                sync._fetch_cloud_table("sales", page_size=1)

    def test_receiving_and_concurrent_checkout_preserve_stock_and_prices(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            receiving = pool.submit(backend.receive_stock, self.product, 5, new_cost=1, new_price=3)
            checkout = pool.submit(backend.create_sale, self.cart(), request_id="concurrent-receiving")
            receiving.result(); checkout.result()
        product = backend.find_product_by_barcode("1234567890128")
        self.assertEqual(product["stock_qty"], 23)
        self.assertEqual(product["sell_price"], 3)
        self.assertEqual(product["cost_price"], 1)
        self.assertEqual(self.count("inventory_action_history"), 1)

    def test_cloud_product_sync_preserves_negative_stock(self):
        barcode = "1234567890128"
        database = Path(logic.DB_PATH)
        sync._apply_product_event(database, {"entity_type": "product", "event_type": "update", "entity_id": barcode},
                                  {"barcode": barcode, "stock_qty": -2})
        self.assertEqual(logic.find_product_by_barcode(barcode)["stock_qty"], -2)
        sync._apply_product_event(database, {"entity_type": "product", "event_type": "adjust_stock", "entity_id": barcode},
                                  {"barcode": barcode, "delta_qty": 1})
        self.assertEqual(logic.find_product_by_barcode(barcode)["stock_qty"], -1)
        sync._apply_sale_stock_event(database, {"cart_lines": [{"barcode": barcode, "qty": 2}]})
        self.assertEqual(logic.find_product_by_barcode(barcode)["stock_qty"], -3)

    def test_failed_receiving_rolls_back_stock_price_and_history(self):
        import inventory_tools
        with patch.object(inventory_tools, "record_action", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaisesRegex(RuntimeError, "audit unavailable"):
                backend.receive_stock(self.product, 5, new_cost=1, new_price=3)
        product = backend.find_product_by_barcode("1234567890128")
        self.assertEqual(product["stock_qty"], 20)
        self.assertEqual(product["sell_price"], 2.5)

    def test_join_inventory_analysis_uses_host_not_missing_local_database(self):
        import inventory_tools
        backend._MODE = "connect"
        backend.set_host_access_key(self.token)
        missing = self.base / "not-a-terminal-database.db"
        rows = inventory_tools.inventory_metrics(missing)
        self.assertEqual(rows[0]["id"], self.product)
        self.assertFalse(missing.exists())

    def test_join_ai_context_uses_host(self):
        backend._MODE = "connect"
        backend.set_host_access_key(self.token)
        context = backend.get_business_context("How is inventory?")
        self.assertIn("1 active products", context)

    def test_join_ai_report_is_generated_on_host_and_downloaded(self):
        backend.create_sale(self.cart(), request_id="host-ai-report")
        backend._MODE = "connect"
        backend.set_host_access_key(self.token)
        folder = self.base / "downloaded-reports"
        result = backend.create_assistant_report({"start_date": "2026-11-20", "end_date": "2026-11-20", "format": "xlsx"}, reports_folder=folder)
        self.assertEqual(Path(result["path"]).parent, folder)
        self.assertTrue(Path(result["path"]).is_file())
        self.assertTrue(Path(result["path"]).read_bytes().startswith(b"PK"))

    def test_customer_and_loyalty_changes_are_queued_atomically(self):
        sync.SUPABASE_REST_URL = "https://example.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        customer = backend.upsert_customer("+15555550123", "Test customer")
        backend.set_loyalty_program(True, 5, 10)
        backend.create_sale(self.cart(), customer_id=customer["id"], request_id="customer-sync-sale")
        with closing(sqlite3.connect(logic.DB_PATH)) as connection:
            events = connection.execute("SELECT entity_type,payload FROM cloud_sync_events ORDER BY rowid").fetchall()
        snapshots = [json.loads(payload) for kind, payload in events if kind == "customer"]
        self.assertEqual([snapshot["expected_revision"] for snapshot in snapshots], [0, 1])
        self.assertTrue(snapshots[-1]["benefits"][0]["benefit_uid"])
        self.assertTrue(snapshots[-1]["benefits"][0]["source_sale_uid"])
        self.assertIn("loyalty_program", [kind for kind, _ in events])

    def test_customer_outbox_failure_rolls_back_checkout(self):
        customer = backend.upsert_customer("+15555550123", "Test customer")
        sync.SUPABASE_REST_URL = "https://example.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        with patch.object(sync, "enqueue_customer_snapshot", side_effect=RuntimeError("customer outbox unavailable")):
            with self.assertRaisesRegex(RuntimeError, "customer outbox unavailable"):
                backend.create_sale(self.cart(), customer_id=customer["id"], request_id="failed-customer-outbox")
        self.assertEqual(self.count("sales"), 0)
        self.assertEqual(backend.find_product_by_barcode("1234567890128")["stock_qty"], 20)

    def test_old_cloud_server_cannot_silently_acknowledge_new_customer_events(self):
        self.protocol_patch.stop()
        sync._PROTOCOL_VERIFIED_URLS.clear()
        sync.SUPABASE_REST_URL = "https://old-cloud.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        with patch.object(requests, "get", return_value=Mock(ok=True, json=Mock(return_value={"ok": True}))):
            with self.assertRaisesRegex(RuntimeError, "protocol 2"):
                sync._ensure_cloud_protocol()

    def test_sale_identity_survives_reinitialization(self):
        sale_id = backend.create_sale(self.cart(), request_id="stable-sale-identity")
        original = dict(logic.get_sale_receipt_data(sale_id)[0])["sale_uid"]
        logic.init_db()
        self.assertEqual(dict(logic.get_sale_receipt_data(sale_id)[0])["sale_uid"], original)

    def test_checkout_recovery_uses_sale_identity_even_if_row_id_mapping_is_stale(self):
        original = backend.create_sale(self.cart(), request_id="stable-checkout")
        other = backend.create_sale(self.cart(), request_id="other-checkout")
        with closing(sqlite3.connect(logic.DB_PATH)) as connection:
            connection.execute("UPDATE checkout_requests SET sale_id=? WHERE request_id='stable-checkout'", (other,))
            connection.commit()
        self.assertEqual(backend.checkout_result("stable-checkout")["sale_id"], original)
        self.assertEqual(backend.create_sale(self.cart(), request_id="stable-checkout"), original)
        self.assertEqual(backend.find_product_by_barcode("1234567890128")["stock_qty"], 16)

    def test_legacy_unlinked_returns_require_review_instead_of_allowing_another_refund(self):
        sale_id = backend.create_sale(self.cart(), request_id="legacy-return-link")
        item = dict(logic.get_sale_receipt_data(sale_id)[1][0])
        with closing(sqlite3.connect(logic.DB_PATH)) as connection:
            return_id = connection.execute("INSERT INTO returns(original_sale_id,created_at,total_return_amount) VALUES (?,'2026-11-20',2.5)", (sale_id,)).lastrowid
            connection.execute("INSERT INTO return_items(return_id,sale_item_id,product_id,name,price,qty,line_total) VALUES (?,NULL,?,'Test',2.5,1,2.5)", (return_id,self.product))
            connection.commit()
        with self.assertRaisesRegex(ValueError, "legacy returns"):
            backend.create_return(sale_id, [{"sale_item_id": item["id"], "qty": 1}])
        self.assertEqual(backend.find_product_by_barcode("1234567890128")["stock_qty"], 18)

    def test_ambiguous_receipt_number_never_chooses_a_different_sale(self):
        first = backend.create_sale(self.cart(), request_id="receipt-number-first")
        second = backend.create_sale(self.cart(), request_id="receipt-number-second")
        receipt = dict(logic.get_sale_receipt_data(first)[0])
        with closing(sqlite3.connect(logic.DB_PATH)) as connection:
            connection.execute("UPDATE sales SET receipt_code=? WHERE id=?", (receipt["receipt_code"],second))
            connection.commit()
        scan = "R-" + receipt["receipt_date"].replace("-", "") + "-" + receipt["receipt_code"]
        with self.assertRaisesRegex(ValueError, "More than one receipt"):
            logic.get_sale_by_receipt_scan(scan)
        response = requests.get(self.url + "/sales/by_receipt_scan", params={"scan":scan}, headers=self.headers, timeout=5)
        self.assertEqual(response.status_code, 409)

    def test_saved_stock_count_resumes_and_applies_exactly_once(self):
        import inventory_tools as inventory
        product = dict(backend.find_product_by_barcode("1234567890128"))
        session = inventory.save_count_draft(self.base / "pos.db", "test-terminal", [{"product": product, "system": 20, "counted": 18}])
        resumed = inventory.load_count_draft(self.base / "pos.db", "test-terminal")
        self.assertEqual(resumed["session_id"], session)
        self.assertEqual(resumed["rows"][0]["counted"], 18)
        first = inventory.apply_count_draft(self.base / "pos.db", session, actor="Test")
        retry = inventory.apply_count_draft(self.base / "pos.db", session, actor="Test")
        self.assertFalse(first["already_applied"])
        self.assertTrue(retry["already_applied"])
        self.assertEqual(backend.find_product_by_barcode("1234567890128")["stock_qty"], 18)
        self.assertEqual(self.count("inventory_action_history"), 1)
        self.assertIsNone(inventory.load_count_draft(self.base / "pos.db", "test-terminal"))

    def test_stock_count_failure_rolls_back_all_rows_and_retains_draft(self):
        import inventory_tools as inventory
        backend.add_product("Second product", stock_qty=10, sell_price=1, barcode="1234567890129")
        first = dict(backend.find_product_by_barcode("1234567890128"))
        second = dict(backend.find_product_by_barcode("1234567890129"))
        session = inventory.save_count_draft(self.base / "pos.db", "test-terminal", [
            {"product": first, "system": 20, "counted": 18}, {"product": second, "system": 10, "counted": 8}])
        original = logic.adjust_stock
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            return False if calls == 2 else original(*args, **kwargs)
        with patch.object(logic, "adjust_stock", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "could not be applied"):
                inventory.apply_count_draft(self.base / "pos.db", session)
        self.assertEqual(backend.find_product_by_barcode("1234567890128")["stock_qty"], 20)
        self.assertEqual(backend.find_product_by_barcode("1234567890129")["stock_qty"], 10)
        self.assertIsNotNone(inventory.load_count_draft(self.base / "pos.db", "test-terminal"))

    def test_join_stock_count_draft_and_application_use_host(self):
        import inventory_tools as inventory
        product = dict(backend.find_product_by_barcode("1234567890128"))
        backend._MODE = "connect"
        backend.set_host_access_key(self.token)
        session = inventory.save_count_draft(self.base / "missing-terminal.db", "join-terminal", [{"product": product, "system": 20, "counted": 19}])
        with self.assertRaises(Exception):
            inventory.apply_count_draft(self.base / "missing-terminal.db", session)
        self.assertTrue(backend.verify_mode_admin_password("test-manager-938!"))
        result = inventory.apply_count_draft(self.base / "missing-terminal.db", session)
        self.assertEqual(result["changed_products"], 1)
        self.assertEqual(logic.find_product_by_barcode("1234567890128")["stock_qty"], 19)
        self.assertFalse((self.base / "missing-terminal.db").exists())

    def test_event_poll_includes_index_bound_and_timestamp_tiebreaker(self):
        sync.SUPABASE_REST_URL = "https://example.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        response = Mock(status_code=200, json=Mock(return_value=[]))
        with patch.object(requests, "get", return_value=response) as get:
            sync._fetch_remote_events(self.base, after_inserted_at="2026-11-20T12:00:00Z", after_event_id="event-2")
        params = get.call_args.kwargs["params"]
        self.assertEqual(params["inserted_at"], "gte.2026-11-20T12:00:00Z")
        self.assertIn("event_id.gt.event-2", params["or"])

    def test_manager_authorization_and_replay_protection(self):
        backend._MODE = "connect"
        backend.set_host_access_key(self.token)
        self.assertTrue(backend.verify_mode_admin_password("test-manager-938!"))
        self.assertTrue(backend.update_product_details(self.product, 1, "supplier"))
        challenge = self.post("/auth/challenge", {}).json()
        digest = hashlib.pbkdf2_hmac("sha256", b"test-manager-938!", bytes.fromhex(challenge["salt"]), challenge["rounds"]).hex()
        proof = hmac.new(digest.encode(), challenge["challenge"].encode(), hashlib.sha256).hexdigest()
        payload = {"challenge": challenge["challenge"], "proof": proof}
        self.assertEqual(self.post("/auth/manager", payload).status_code, 200)
        self.assertEqual(self.post("/auth/manager", payload).status_code, 403)

    def test_quick_product_reuses_a_matching_price_across_cashiers(self):
        names = ["  Manual   Item ", "manual item", "MANUAL ITEM", "Manual item"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda name: self.post(
                "/products/quick/resolve", {"name": name, "sell_price": 2.25},
            ), names))
        self.assertEqual([response.status_code for response in responses], [200] * 4)
        self.assertEqual(len({response.json()["item"]["id"] for response in responses}), 1)

        for payload in ({"sell_price": 3.25}, {"sell_price": 2.25, "barcode": "1234567890129"}):
            response = self.post("/products/quick/resolve", {"name": "Manual item", **payload})
            self.assertEqual(response.status_code, 200)
        self.assertEqual(len(logic.list_quick_products()), 2)
        self.assertEqual(logic.list_products("Manual item")[0]["barcode"], "1234567890129")

    def test_merged_barcode_uses_highest_stock_and_keeps_the_sale_total(self):
        import pos_offers
        first, second = "1234567890128", "1234567890129"
        backend.add_product("Test item", sell_price=2.5, stock_qty=30, barcode=second)
        pos_offers.save_definition(self.base, "catalog_groups", "style", {
            "name": "6602", "price": 4.25, "items": {first: 1, second: 1}, "primary_barcode": "6602",
        })
        cart = [{"product_id": self.product, "catalog_group": "style", "barcode": first,
                 "name": "6602", "price": 4.25, "qty": 3, "line_total": 11.25}]
        sale_id = backend.create_sale(cart, request_id="group-sale")
        self.assertEqual(backend.create_sale(cart, request_id="group-sale"), sale_id)
        self.assertEqual(logic.find_product_by_barcode(first)["stock_qty"], 20)
        self.assertEqual(logic.find_product_by_barcode(second)["stock_qty"], 27)
        sale, lines = logic.get_sale_receipt_data(sale_id)
        self.assertEqual((sale["total_amount"], lines[0]["product_barcode"]), (11.25, second))
        cart[0].update(barcode="6602", qty=10, line_total=42.5)
        sale_id = backend.create_sale(cart, request_id="group-stock-split")
        self.assertEqual(logic.find_product_by_barcode(first)["stock_qty"], 18)
        self.assertEqual(logic.find_product_by_barcode(second)["stock_qty"], 19)
        sale, lines = logic.get_sale_receipt_data(sale_id)
        self.assertEqual(len(lines), 2)
        self.assertEqual(sum(line["line_total"] for line in lines), 42.5)
        cart[0].update(qty=40, line_total=170)
        sale_id = backend.create_sale(cart, request_id="group-negative-stock")
        stocks = [logic.find_product_by_barcode(code)["stock_qty"] for code in (first, second)]
        self.assertEqual(sum(stocks), -3)
        self.assertTrue(all(stock <= 0 for stock in stocks))
        sale, lines = logic.get_sale_receipt_data(sale_id)
        self.assertEqual(sale["total_amount"], 170)
        self.assertTrue(all(float(line["line_total"]).is_integer() for line in lines))

    def test_merges_require_the_same_name_and_price_and_can_be_undone(self):
        import pos_offers
        first = "1234567890128"
        match, wrong_name, wrong_price = "1234567890129", "1234567890130", "1234567890131"
        backend.add_product("  TEST   ITEM ", sell_price=2.5, stock_qty=4, barcode=match)
        backend.add_product("Socks", sell_price=2.5, stock_qty=3, barcode=wrong_name)
        backend.add_product("Test item", sell_price=3, stock_qty=2, barcode=wrong_price)
        def record(second, primary="6602"):
            return {"name": "Test item", "price": 5, "items": {first: 1, second: 1}, "primary_barcode": primary}
        for other in (wrong_name, wrong_price):
            with self.assertRaisesRegex(ValueError, "same name and selling price"):
                pos_offers.save_definition(self.base, "catalog_groups", "duplicate", record(other))
        with self.assertRaisesRegex(ValueError, "barcode in this set"):
            pos_offers.save_definition(self.base, "catalog_groups", "duplicate", record(match, wrong_name))
        self.assertFalse(backend.get_saved_offer_definitions("catalog_groups"))
        saved = pos_offers.save_definition(self.base, "catalog_groups", "duplicate", record(match))
        self.assertEqual(set(pos_offers.barcode_groups(saved)), {first, match, "6602"})
        undone = backend.save_offer_definition("catalog_groups", "duplicate", None)
        self.assertEqual(undone, {})
        self.assertEqual(logic.find_product_by_barcode(first)["stock_qty"], 20)
        self.assertEqual(logic.find_product_by_barcode(match)["stock_qty"], 4)
        self.assertEqual(logic.find_product_by_barcode(match)["sell_price"], 2.5)

    def test_partial_payments_and_a_return_reconcile_on_the_customer_receipt(self):
        sale_id = backend.create_sale(
            [{**self.cart()[0], "qty": 4, "line_total": 10}],
            customer_name="Test Customer", customer_phone="+96170123456",
            request_id="partial-sale", partial_payment={"amount": 3, "method": "WHISH"},
        )
        logic.init_db()
        sale, items = logic.get_sale_receipt_data(sale_id)
        self.assertEqual((sale["cash_paid"], sale["total_amount"], sale["payment_method"]), (0, 10, "PARTIAL"))
        self.assertEqual(backend.list_partial_payments()[0]["remaining"], 7)
        return_id, refund = backend.create_return(sale_id, [{"sale_item_id": items[0]["id"], "qty": 1}], credit_only=True)
        self.assertEqual(refund, 0)
        with self.assertRaises(ValueError):
            logic.create_bon(return_id)
        self.assertEqual(backend.list_partial_payments()[0]["remaining"], 4.50)

        original_shift = logic.get_open_shift()["id"]
        logic.close_shift(original_shift, closing_cash=20)
        next_shift = logic.open_shift(20)
        payload = {"sale_uid": sale["sale_uid"], "amount": 4.5, "method": "CASH", "request_id": "settle-balance"}
        first = self.post("/partial-payments/collect", payload)
        retry = self.post("/partial-payments/collect", payload)
        self.assertEqual((first.status_code, retry.status_code), (200, 200))
        self.assertEqual(first.json()["account"], retry.json()["account"])
        self.assertEqual(first.json()["account"]["remaining"], 0)
        self.assertEqual(logic.cash_movement_totals_for_shift(original_shift)["cash_in_value"], 0)
        self.assertEqual(logic.cash_movement_totals_for_shift(next_shift)["cash_in_value"], 4.5)
        self.assertEqual(backend.list_partial_payments(), [])
        self.assertEqual(backend.list_partial_payments(include_settled=True)[0]["paid"], 7.50)
        self.assertEqual(self.post("/partial-payments/reverse", {
            "sale_uid": sale["sale_uid"], "payment_request_id": "settle-balance",
        }).status_code, 400)

    def test_undo_partial_payment_restores_balance_and_cash_once(self):
        sale_id = backend.create_sale(
            [{**self.cart()[0], "qty": 4, "line_total": 10}],
            customer_name="Test Customer", customer_phone="+96170123456",
            request_id="partial-sale-for-undo", partial_payment={"amount": 3, "method": "WHISH"},
        )
        uid = logic.get_sale_receipt_data(sale_id)[0]["sale_uid"]
        backend.collect_partial_payment(uid, 2, "CASH", "other-payment")
        account = backend.collect_partial_payment(uid, 5, "CASH", "wrong-customer")
        self.assertEqual(account["remaining"], 0)
        self.assertTrue(account["payments"][-1]["can_undo"])

        wrong_receipt = self.post("/partial-payments/reverse", {
            "sale_uid": "wrong-receipt", "payment_request_id": "wrong-customer",
        })
        self.assertEqual(wrong_receipt.status_code, 400)
        payload = {"sale_uid": uid, "payment_request_id": "wrong-customer"}
        with ThreadPoolExecutor(2) as pool:
            first, retry = list(pool.map(lambda _: self.post("/partial-payments/reverse", payload), range(2)))
        self.assertEqual((first.status_code, retry.status_code), (200, 200))
        self.assertEqual(first.json(), retry.json())
        account = first.json()["account"]
        self.assertEqual((account["remaining"], account["paid"]), (5, 5))
        self.assertIsNotNone(account["payments"][-1]["reversed_at"])
        self.assertEqual(backend.list_partial_payments()[0], account)
        shift = logic.get_open_shift()["id"]
        self.assertEqual(logic.cash_movement_totals_for_shift(shift)["net_movement_value"], 2)

        self.assertEqual(backend.collect_partial_payment(uid, 5, "CASH", "wrong-customer")["remaining"], 5)
        logic.close_shift(shift, closing_cash=22)
        logic.open_shift(20)
        with self.assertRaisesRegex(ValueError, "open shift"):
            backend.reverse_partial_payment(uid, "other-payment")

    def test_mixed_bundle_only_prices_complete_sets(self):
        from pos_offers import mixed_bundle_discounts
        lines = [
            {"product_id": 1, "barcode": "11", "qty": 2, "line_total": 20},
            {"product_id": 2, "barcode": "22", "qty": 5, "line_total": 40},
        ]
        bundles = {"mixed": {"name": "One top and two bottoms", "price": 20, "items": {"11": 1, "22": 2}}}
        self.assertEqual(sum(value for value, _ in mixed_bundle_discounts(lines, bundles)), 12)
        lines[1].update(qty=1, line_total=8)
        self.assertEqual(mixed_bundle_discounts(lines, bundles), [(0, []), (0, [])])

    def test_network_sale_customer_and_idempotency(self):
        payload = {"cart_lines": self.cart(), "customer_name": "Test", "customer_phone": "+96170123456", "request_id": "sale-1"}
        first = self.post("/sales/create", payload)
        self.assertEqual(first.status_code, 200, first.text)
        second = self.post("/sales/create", payload)
        self.assertEqual(second.json(), first.json())
        self.assertEqual(self.count("sales"), 1)
        self.assertEqual(logic.list_products()[0]["stock_qty"], 18)
        payload["cart_lines"][0]["qty"] = 3
        self.assertEqual(self.post("/sales/create", payload).status_code, 400)

    def test_network_failure_never_returns_zero_sale(self):
        backend._MODE = "connect"
        backend.set_host_access_key("invalid")
        with self.assertRaises(RuntimeError):
            backend.create_sale(self.cart(), request_id="failed-request")
        self.assertEqual(self.count("sales"), 0)

    def test_sale_outbox_atomic_and_not_duplicated(self):
        sync.SUPABASE_REST_URL = "https://example.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        payload = {"cart_lines": self.cart(), "request_id": "queued-request"}
        result = self.post("/sales/create", payload)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.count("cloud_sync_events"), 2)
        self.assertEqual(self.post("/sales/create", payload).json(), result.json())
        self.assertEqual(self.count("cloud_sync_events"), 2)

    def test_outbox_failure_rolls_back_sale_stock_and_request(self):
        sync.SUPABASE_REST_URL = "https://example.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        with patch.object(sync, "enqueue_in_transaction", side_effect=sqlite3.OperationalError("simulated disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                backend.create_sale(self.cart(), request_id="rollback-request")
        self.assertEqual(self.count("sales"), 0)
        self.assertEqual(logic.list_products()[0]["stock_qty"], 20)

    def test_non_sale_outbox_failure_rolls_back_product(self):
        backend._MODE = "cloud"
        sync.SUPABASE_REST_URL = "https://example.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        with patch.object(sync, "enqueue_in_transaction", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(RuntimeError):
                backend.adjust_stock(self.product, 5)
        self.assertEqual(logic.list_products()[0]["stock_qty"], 20)

    def test_pin_hashing_redaction_and_legacy_upgrade(self):
        logic.ensure_employee("new", "7412")
        with closing(sqlite3.connect(logic.DB_PATH)) as conn:
            stored = conn.execute("SELECT pin FROM employees WHERE name='new'").fetchone()[0]
            self.assertNotEqual(stored, "7412")
            self.assertTrue(security.verify_employee(conn, "new", "7412"))
            conn.execute("UPDATE employees SET pin='6543' WHERE name='new'")
            conn.commit()
            self.assertTrue(security.verify_employee(conn, "new", "6543"))
            self.assertTrue(conn.execute("SELECT pin FROM employees WHERE name='new'").fetchone()[0].startswith("pbkdf2_sha256$"))
            self.assertFalse(security.verify_employee(conn, "missing", ""))
        response = requests.get(self.url + "/employees/list", headers=self.headers, timeout=5)
        self.assertNotIn("pin", response.json()["items"][0])

    def test_pin_attempt_limit(self):
        logic.ensure_employee("limited", "7412")
        with closing(sqlite3.connect(logic.DB_PATH)) as conn:
            for _ in range(5):
                self.assertFalse(security.verify_employee(conn, "limited", "wrong"))
            self.assertFalse(security.verify_employee(conn, "limited", "7412"))

    def test_decimal_rounding_and_discount_reconciliation(self):
        self.assertEqual(amount("1.005"), 1.01)
        shares = allocate_discount([.01, .01, .01], .02)
        self.assertEqual(round(sum(shares), 2), .02)
        self.assertTrue(all(0 <= share <= .01 for share in shares))
        for invalid in ("NaN", "Infinity", "bad"):
            with self.assertRaises(ValueError):
                amount(invalid)

    def test_restore_stages_without_overwriting_and_preserves_rollback(self):
        backup = self.base / "input.db"
        with closing(sqlite3.connect(logic.DB_PATH)) as conn, closing(sqlite3.connect(str(backup))) as target:
            conn.backup(target)
        logic.adjust_stock(self.product, 7)
        stage_restore(self.base, backup)
        with self.assertRaises(RuntimeError):
            logic.get_conn()
        with closing(sqlite3.connect(logic.DB_PATH)) as conn:
            self.assertEqual(conn.execute("SELECT stock_qty FROM products WHERE id=?", (self.product,)).fetchone()[0], 27)
        self.assertTrue(apply_pending_restore(self.base))
        self.assertEqual(logic.list_products()[0]["stock_qty"], 20)
        self.assertEqual(len(list((self.base / "backups").glob("before_restore_*.db"))), 1)

    def test_invalid_cart_is_rejected_without_partial_sale(self):
        for qty in (-1, 0, 1.5):
            line = {**self.cart()[0], "qty": qty}
            with self.assertRaises(ValueError):
                logic.create_sale([line])
        self.assertEqual(self.count("sales"), 0)

    def test_interrupted_checkout_can_be_resolved_by_request_id(self):
        saved = backend.create_sale(self.cart(), request_id="recover-this")
        response = requests.get(self.url + "/checkout/recover-this", headers=self.headers, timeout=5)
        self.assertEqual(response.json()["checkout"]["sale_id"], saved)
        self.assertIsNone(backend.checkout_result("never-saved"))

    def test_concurrent_retries_create_one_sale(self):
        payload = {"cart_lines": self.cart(), "request_id": "concurrent-checkout"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.post("/sales/create", payload), range(2)))
        self.assertEqual([result.status_code for result in results], [200, 200])
        self.assertEqual(results[0].json(), results[1].json())
        self.assertEqual(self.count("sales"), 1)
        self.assertEqual(logic.list_products()[0]["stock_qty"], 18)

    def test_two_terminals_can_sell_and_stock_goes_negative(self):
        logic.adjust_stock(self.product, -19)
        line = {**self.cart()[0], "qty": 1, "line_total": 2.5}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda number: self.post("/sales/create", {"cart_lines": [line], "request_id": f"last-unit-{number}"}), range(2)))
        self.assertEqual(sorted(result.status_code for result in results), [200, 200])
        self.assertEqual(self.count("sales"), 2)
        self.assertEqual(logic.list_products()[0]["stock_qty"], -1)

    def test_partial_returns_reconcile_exactly_then_void_restores_stock_once(self):
        line = {**self.cart()[0], "qty": 3, "line_total": 5}
        sale = backend.create_sale([line], request_id="partial-refunds")
        _, items = backend.get_sale_detail(sale)
        totals = []
        return_ids = []
        for _ in range(3):
            return_id, total = backend.create_return(sale, [{"sale_item_id": items[0]["id"], "qty": 1}])
            totals.append(total)
            return_ids.append(return_id)
        self.assertEqual(totals, [1.67, 1.66, 1.67])
        self.assertEqual(round(sum(totals), 2), 5)
        self.assertEqual(logic.list_products()[0]["stock_qty"], 20)
        with self.assertRaises(ValueError):
            backend.void_sale(sale, "test active-return guard", "manager")
        for return_id in return_ids:
            backend.void_return(return_id, "test reversal")
        backend.void_sale(sale, "test void", "manager")
        with self.assertRaises(ValueError):
            backend.void_sale(sale, "test repeated void", "manager")
        self.assertEqual(logic.list_products()[0]["stock_qty"], 20)

    def test_duplicate_return_lines_cannot_exceed_the_sold_quantity(self):
        sale = backend.create_sale(self.cart(), request_id="duplicate-return-lines")
        _, items = backend.get_sale_detail(sale)
        with self.assertRaises(ValueError):
            backend.create_return(sale, [{"sale_item_id": items[0]["id"], "qty": 2}] * 2)
        self.assertEqual(self.count("returns"), 0)
        self.assertEqual(logic.list_products()[0]["stock_qty"], 18)

    def test_payment_split_must_match_the_sale_to_the_cent(self):
        sale = backend.create_sale(self.cart(), request_id="payment-split")
        with self.assertRaises(ValueError):
            backend.update_sale_payment_split(sale, cash_amount=2, card_amount=2.99, reason="test", changed_by="manager")
        backend.update_sale_payment_split(sale, cash_amount=2, card_amount=3, reason="test", changed_by="manager")
        saved, _ = backend.get_sale_detail(sale)
        self.assertEqual(saved["cash_paid"], 2)

    def test_failed_download_is_not_marked_applied_or_skipped(self):
        event = {"event_id": "remote-event", "device_id": "other-register", "entity_type": "product", "event_type": "update", "payload": {}, "inserted_at": "2026-11-11T12:00:00Z"}
        with patch.object(sync, "_fetch_remote_events", return_value=[event]), patch.object(sync, "_apply_product_event", side_effect=RuntimeError("temporary failure")):
            with self.assertRaises(RuntimeError):
                sync.download_and_apply(self.base)
        self.assertNotIn("remote-event", sync._applied_event_ids(server.DB_PATH))
        self.assertEqual(sync._remote_event_cursor(server.DB_PATH), ("", ""))
        with patch.object(sync, "_fetch_remote_events", return_value=[event]), patch.object(sync, "_apply_product_event", return_value="updated"):
            self.assertEqual(sync.download_and_apply(self.base), 1)
        self.assertIn("remote-event", sync._applied_event_ids(server.DB_PATH))

    def test_authoritative_host_cannot_be_replaced_by_cloud_snapshot(self):
        sync._AUTHORITATIVE_HOST = True
        with patch.object(sync, "_fetch_cloud_table") as fetch:
            self.assertEqual(sync.download_core_tables_from_cloud(self.base), 0)
            fetch.assert_not_called()

    def test_context_managed_database_write_does_not_escape_operation_rollback(self):
        with self.assertRaises(RuntimeError):
            with pos_storage.operation("simulated failure after customer update"):
                logic.upsert_customer("+96170123456", "Temporary")
                raise RuntimeError("abort transaction")
        self.assertEqual(self.count("customers"), 0)

    def test_cloud_snapshot_cannot_overwrite_pending_offline_sales(self):
        backend._MODE = "cloud"
        sync.SUPABASE_REST_URL = "https://example.invalid/rest/v1"
        sync.SUPABASE_KEY = "test-only"
        sale = backend.create_sale(self.cart(), request_id="offline-sale")
        with patch.object(sync, "_fetch_cloud_table") as fetch:
            with self.assertRaises(RuntimeError):
                sync.download_core_tables_from_cloud(self.base)
            fetch.assert_not_called()
        self.assertEqual(backend.checkout_result("offline-sale")["sale_id"], sale)
        self.assertEqual(self.count("sales"), 1)
        self.assertEqual(logic.list_products()[0]["stock_qty"], 18)

    def test_cloud_product_delta_and_applied_marker_are_atomic(self):
        sync.init_sync(server.DB_PATH)
        event = {"event_id": "stock-delta", "device_id": "remote", "event_type": "adjust_stock", "entity_type": "product"}
        payload = {"barcode": "1234567890128", "delta_qty": 3}
        with patch.object(sync, "_mark_applied_in_transaction", side_effect=sqlite3.OperationalError("marker failed")):
            with self.assertRaises(sqlite3.OperationalError):
                sync._apply_product_event(server.DB_PATH, event, payload)
        self.assertEqual(logic.list_products()[0]["stock_qty"], 20)
        sync._apply_product_event(server.DB_PATH, event, payload)
        sync._apply_product_event(server.DB_PATH, event, payload)
        self.assertEqual(logic.list_products()[0]["stock_qty"], 23)

    def test_concurrent_config_snapshots_preserve_unrelated_settings(self):
        first = backend._load_config()
        second = backend._load_config()
        first["return_exchange_days"] = 7
        backend._save_config(first)
        second["store_name"] = "Test Store"
        backend._save_config(second)
        current = backend._load_config()
        self.assertEqual(current["return_exchange_days"], 7)
        self.assertEqual(current["store_name"], "Test Store")
        self.assertEqual(current["lan_access_token"], self.token)

    def test_invalid_config_is_preserved_instead_of_reset_by_cloud(self):
        path = self.base / "pos_config.json"
        path.write_text("invalid-config", encoding="utf-8")
        with self.assertRaises(ValueError):
            sync._apply_config_event(self.base, {"return_exchange_days": 7})
        self.assertEqual(path.read_text(encoding="utf-8"), "invalid-config")

    def test_requested_manager_password_1234_works_locally_and_on_join(self):
        security.save_manager_password(self.base, "1234")
        self.assertTrue(backend.verify_mode_admin_password("1234"))
        backend._MODE = "connect"
        backend.set_host_access_key(self.token)
        self.assertTrue(backend.verify_mode_admin_password("1234"))

    def test_missing_manager_configuration_keeps_1234_without_setup_dialog(self):
        config = backend._load_config()
        config.pop("manager_password_salt", None)
        config.pop("manager_password_hash", None)
        backend._save_config(config)
        with patch.object(backend, "DEFAULT_MANAGER_PASSWORD", "1234"):
            backend._ensure_manager_setup(interactive=False)
        self.assertTrue(backend.verify_mode_admin_password("1234"))

    def configure_whatsapp(self):
        backend.set_whatsapp_config(enabled=True, phone_number_id="test-phone-id",
            access_token="test-token-not-real", recipients=["15555550123"], send_time="05:17")

    def test_whatsapp_and_email_send_history_are_separate(self):
        self.configure_whatsapp()
        backend.mark_daily_report_whatsapp_sent("2026-11-11", source="schedule")
        whatsapp = backend.get_whatsapp_config()
        self.assertEqual(whatsapp["last_sent_date"], "2026-11-11")
        self.assertEqual(whatsapp["last_auto_sent_date"], "2026-11-11")
        self.assertEqual(backend.get_daily_report_email_config()["last_sent_date"], "")
        backend.mark_daily_report_email_sent("2026-11-10", source="schedule")
        self.assertEqual(backend.get_daily_report_email_config()["last_sent_date"], "2026-11-10")
        self.assertEqual(backend.get_whatsapp_config()["last_sent_date"], "2026-11-11")

    def test_join_can_request_report_with_excel_and_pdf_without_manager_session(self):
        self.configure_whatsapp()
        backend.create_sale(self.cart(), request_id="report-test-sale")
        import daily_report
        with patch.object(backend, "send_daily_report_whatsapp", return_value=(True, "Accepted test request")) as send:
            response = self.post("/analytics/send_daily_report_whatsapp", {"day": "2026-11-11", "source": "schedule"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["ok"], response.text)
        send.assert_called_once()
        attachments = send.call_args.args[2]
        self.assertEqual({Path(path).suffix for path in attachments}, {".xlsx", ".pdf"})
        self.assertTrue(all(Path(path).is_file() for path in attachments))
        self.assertEqual(backend.get_whatsapp_config()["last_auto_sent_date"], "2026-11-11")
        with patch.object(backend, "send_daily_report_whatsapp") as duplicate_send:
            duplicate = self.post("/analytics/send_daily_report_whatsapp", {"day": "2026-11-11", "source": "schedule"})
        self.assertTrue(duplicate.json()["ok"])
        duplicate_send.assert_not_called()

    def test_whatsapp_uploads_both_reports_and_posts_summary_and_documents(self):
        self.configure_whatsapp()
        attachments = [self.base / "report.xlsx", self.base / "drawer.pdf"]
        for path in attachments:
            path.write_bytes(b"disposable attachment")
        media = Mock(ok=True, content=b"json", json=Mock(return_value={"id": "test-media"}))
        accepted = Mock(ok=True, content=b"json", json=Mock(return_value={"messages": [{"id": "wamid.test"}]}))
        with patch.object(requests, "post", side_effect=[media, media, accepted, accepted, accepted]) as post:
            ok, message = backend.send_daily_report_whatsapp("Test report", "Test summary", attachments)
        self.assertTrue(ok, message)
        self.assertEqual(post.call_count, 5)
        messages = [call.kwargs["json"] for call in post.call_args_list if "json" in call.kwargs]
        self.assertEqual([payload["type"] for payload in messages], ["text", "document", "document"])

    def test_whatsapp_rejected_token_and_missing_message_id_are_not_success(self):
        self.configure_whatsapp()
        rejected = Mock(ok=False, text="Invalid token", json=Mock(return_value={"error": {"message": "Invalid token"}}))
        with patch.object(requests, "post", return_value=rejected):
            self.assertFalse(backend.send_whatsapp_message("Test")[0])
        missing_id = Mock(ok=True, json=Mock(return_value={}))
        with patch.object(requests, "post", return_value=missing_id):
            self.assertFalse(backend.send_whatsapp_message("Test")[0])

    def test_empty_whatsapp_message_is_not_reported_as_sent(self):
        self.configure_whatsapp()
        with patch.object(requests, "post") as post:
            ok, detail = backend.send_whatsapp_message("  ")
        self.assertFalse(ok)
        self.assertIn("no WhatsApp message", detail)
        post.assert_not_called()

    def test_whatsapp_blocks_wrong_sender_before_upload_or_send(self):
        self.configure_whatsapp()
        config = backend._load_config()
        config["whatsapp_sender_phone"] = "14072809115"
        backend._save_config(config)
        attachment = self.base / "private-report.pdf"
        attachment.write_bytes(b"private test report")
        identity = Mock(ok=True, json=Mock(return_value={"display_phone_number": "+1 555 555 0199"}))
        with patch.object(requests, "get", return_value=identity), patch.object(requests, "post") as post:
            ok, detail = backend.send_whatsapp_message("Test", attachments=[attachment])
        self.assertFalse(ok)
        self.assertIn("requested sender +14072809115", detail)
        post.assert_not_called()

    def test_whatsapp_sender_check_rejects_auth_failure_without_exposing_token(self):
        self.configure_whatsapp()
        rejected = Mock(ok=False, status_code=401, json=Mock(return_value={
            "error": {"code": 190, "message": "invalid test-token-not-real"}}))
        with patch.object(requests, "get", return_value=rejected), patch.object(requests, "post") as post:
            ok, detail = backend.check_whatsapp_connection()
        self.assertFalse(ok)
        self.assertIn("Meta rejected", detail)
        self.assertNotIn("test-token-not-real", detail)
        post.assert_not_called()

    def test_whatsapp_uses_verified_sender_and_separate_recipient(self):
        self.configure_whatsapp()
        backend.set_whatsapp_config(enabled=True, phone_number_id="sender-meta-id",
            access_token="test-token-not-real", sender_phone="+1 (407) 280-9115",
            recipients=["+961 70 992 077"])
        identity = Mock(ok=True, json=Mock(return_value={"display_phone_number": "+1 407-280-9115"}))
        accepted = Mock(ok=True, json=Mock(return_value={"messages": [{"id": "wamid.test"}]}))
        with patch.object(requests, "get", return_value=identity) as get, patch.object(requests, "post", return_value=accepted) as post:
            ok, detail = backend.send_whatsapp_message("Test")
        self.assertTrue(ok, detail)
        self.assertTrue(get.call_args.args[0].endswith("/sender-meta-id"))
        self.assertEqual(post.call_args.kwargs["json"]["to"], "96170992077")
        self.assertTrue(post.call_args.args[0].endswith("/sender-meta-id/messages"))

    def test_whatsapp_uses_fallback_for_number_failure_but_not_authentication_failure(self):
        self.configure_whatsapp()
        config = backend._load_config()
        config["whatsapp_fallback_recipients"] = ["14072809115"]
        backend._save_config(config)
        number_error = Mock(ok=False, text="Recipient unavailable", json=Mock(return_value={"error": {"code": 131030, "message": "Recipient unavailable"}}))
        accepted = Mock(ok=True, json=Mock(return_value={"messages": [{"id": "wamid.fallback"}]}))
        with patch.object(requests, "post", side_effect=[number_error, accepted]) as post:
            ok, message = backend.send_whatsapp_message("Test fallback")
        self.assertTrue(ok, message)
        self.assertEqual([call.kwargs["json"]["to"] for call in post.call_args_list], ["15555550123", "14072809115"])
        auth_error = Mock(ok=False, text="Invalid token", json=Mock(return_value={"error": {"code": 190, "message": "Invalid token"}}))
        with patch.object(requests, "post", return_value=auth_error) as post:
            self.assertFalse(backend.send_whatsapp_message("Test fallback")[0])
            self.assertEqual(post.call_count, 1)

    def test_cloud_loader_uses_data_directory_and_accepts_windows_bom(self):
        config = self.base / "cloudflare_pos_config.json"
        config.write_text(json.dumps({"rest_url": "https://isolated.invalid/rest/v1", "api_token": "isolated-token"}), encoding="utf-8-sig")
        with patch.dict(os.environ, {"MASKPOS_CLOUD_CONFIG": ""}):
            loaded = sync._runtime_cloud_config(self.base)
        self.assertEqual(loaded["rest_url"], "https://isolated.invalid/rest/v1")

    def test_cloud_baseline_runs_in_background_and_does_not_block_opening_register(self):
        entered = threading.Event()
        release = threading.Event()
        def slow_baseline(*args, **kwargs):
            entered.set()
            release.wait(5)
            sync._STOP = True
            return {"pulled": 0}
        sync._SYNC_THREAD = None
        sync._STARTUP_PROTECT_DONE = False
        sync._WAKE_SYNC.clear()
        try:
            with patch.object(sync, "prepare_local_from_cloud", side_effect=slow_baseline), patch.object(sync, "upload_pending"), patch.object(sync, "download_and_apply"):
                started = time.monotonic()
                sync.start_background_sync(self.base, protect_existing_pending=True)
                self.assertLess(time.monotonic() - started, 1)
                self.assertTrue(entered.wait(2))
                self.assertTrue(sync._LAST_STATUS["initializing"])
                release.set()
                sync._WAKE_SYNC.set()
                sync._SYNC_THREAD.join(5)
                self.assertFalse(sync._SYNC_THREAD.is_alive())
        finally:
            release.set()
            sync._STOP = True
            sync._WAKE_SYNC.set()
            if sync._SYNC_THREAD:
                sync._SYNC_THREAD.join(5)
            sync._SYNC_THREAD = None
            sync._STARTUP_PROTECT_DONE = False

    def test_cloud_cache_does_not_backfill_mirrored_history(self):
        backend._MODE = "cloud"
        backend._CLOUD_BACKFILL_STARTED = False
        with patch.object(sync, "backfill_unsynced_events") as backfill:
            backend._start_cloud_backfill_once()
        backfill.assert_not_called()
        self.assertFalse(backend._CLOUD_BACKFILL_STARTED)


if __name__ == "__main__":
    unittest.main()
