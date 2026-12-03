"""Isolated PostgreSQL integration tests. Never fall back to SUPABASE_URL or KEY."""

from __future__ import annotations

import json
import os
import threading
import unittest
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from inventory_agent.service import InventoryService

try:
    import psycopg
except ImportError:  # pragma: no cover - package pin is in requirements.txt
    psycopg = None


ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "supabase" / "migrations"


class _DatabaseRPC:
    def __init__(self, dsn, name, params):
        self.dsn, self.name, self.params = dsn, name, params

    def execute(self):
        with psycopg.connect(self.dsn) as conn:
            if self.name == "inventory_get_supply_data":
                data = conn.execute("SELECT public.inventory_get_supply_data(%s)",
                                    (self.params.get("p_sku"),)).fetchone()[0]
            elif self.name == "inventory_get_sales_history":
                cursor = conn.execute("SELECT * FROM public.inventory_get_sales_history(%s,%s,%s)",
                                      (self.params["p_sku"], self.params["p_start_date"], self.params["p_end_date"]))
                data = [dict(zip((column.name for column in cursor.description), row)) for row in cursor.fetchall()]
            elif self.name == "inventory_set_message_seed":
                data = conn.execute("SELECT public.inventory_set_message_seed(%s)", (self.params["p_seed"],)).fetchone()[0]
            elif self.name == "inventory_cancel_order":
                data = conn.execute("SELECT public.inventory_cancel_order(%s::uuid,%s)",
                                    (self.params["p_po_id"], self.params.get("p_reason"))).fetchone()[0]
            else:
                raise AssertionError(f"Unexpected integration RPC: {self.name}")
        return SimpleNamespace(data=data)


class _DatabaseRPCClient:
    def __init__(self, dsn):
        self.dsn = dsn

    def rpc(self, name, params):
        return _DatabaseRPC(self.dsn, name, params)


class PostgresRPCIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dsn = os.environ.get("TEST_DATABASE_URL")
        if not dsn:
            raise unittest.SkipTest("Set TEST_DATABASE_URL to an empty local PostgreSQL database to run integration tests")
        if psycopg is None:
            raise unittest.SkipTest("Install pinned psycopg dependencies to run integration tests")
        host = urlsplit(dsn).hostname
        if host not in {"localhost", "127.0.0.1", "::1", "db"}:
            raise unittest.SkipTest("Integration tests are restricted to an explicitly configured local PostgreSQL host")
        cls.dsn = dsn
        cls._bootstrap_empty_database()

    @classmethod
    def _bootstrap_empty_database(cls):
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            existing = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname IN ('inventory','inventory_checkpoints')) "
                "OR EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname LIKE 'inventory_%') "
                "OR EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog','information_schema','pg_toast') AND c.relkind IN ('r','p','v','m','S'))"
            ).fetchone()[0]
            if existing:
                raise RuntimeError("TEST_DATABASE_URL must point to an empty local PostgreSQL database")
            conn.execute("""DO $roles$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='service_role') THEN CREATE ROLE service_role NOLOGIN BYPASSRLS; END IF;
            END $roles$""")
            for migration in sorted(MIGRATIONS.glob("*.sql")):
                with conn.transaction():
                    conn.execute(migration.read_text(encoding="utf-8"), prepare=False)
        cls._reset_to_clean_budget_run()

    @classmethod
    def _reset_to_clean_budget_run(cls):
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute("SELECT public.inventory_reset_demo()")
            conn.execute("SELECT public.inventory_select_scenario('budget')")
            conn.execute("SELECT public.inventory_set_message_seed(42)")

    def setUp(self):
        with psycopg.connect(self.dsn) as conn:
            counts = conn.execute("SELECT (SELECT count(*) FROM inventory.purchase_orders), "
                                  "(SELECT count(*) FROM inventory.agent_decisions)").fetchone()
        if counts != (0, 0):
            self.fail("TEST_DATABASE_URL must be clean before each integration test")

    @staticmethod
    def _draft(conn, supplier_id, idempotency_key, lines):
        return conn.execute(
            "SELECT public.inventory_create_draft(%s,%s,%s::jsonb)",
            (supplier_id, idempotency_key, json.dumps(lines)),
        ).fetchone()[0]

    def test_rpc_price_idempotency_and_rollback(self):
        conn = psycopg.connect(self.dsn)
        try:
            conn.execute("BEGIN")
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM public.inventory_get_sales_history('toner','2025-12-02','2026-03-01')"
            ).fetchone()[0], 89)
            snapshot = conn.execute("SELECT public.inventory_get_supply_data('toner')").fetchone()[0]
            self.assertEqual(snapshot["context"]["scenario"], "budget")
            decision_id = conn.execute(
                "SELECT public.inventory_log_decision('integration test','rollback verification','{}'::jsonb)"
            ).fetchone()[0]
            self.assertGreater(decision_id, 0)
            key = f"integration-{uuid4()}"
            payload = [{"sku": "toner", "quantity": 100}]
            created = self._draft(conn, "tech", key, payload)
            replay = self._draft(conn, "tech", key, payload)
            self.assertEqual(created["total"], "11430.00")
            self.assertEqual(created["po_id"], replay["po_id"])
            self.assertTrue(replay["idempotent_replay"])
            po_id = created["po_id"]
            sent1 = conn.execute("SELECT public.inventory_send_order(%s::uuid)", (po_id,)).fetchone()[0]
            sent2 = conn.execute("SELECT public.inventory_send_order(%s::uuid)", (po_id,)).fetchone()[0]
            self.assertEqual(sent1["expected_date"], "2026-03-05")
            self.assertEqual(sent1, sent2)
            with self.assertRaises(psycopg.Error):
                with conn.transaction():
                    self._draft(conn, "tech", key, [{"sku": "toner", "quantity": 101}])
            conn.rollback()
        finally:
            conn.close()
        with psycopg.connect(self.dsn) as check:
            self.assertEqual(check.execute("SELECT count(*) FROM inventory.purchase_orders").fetchone()[0], 0)
            self.assertEqual(check.execute("SELECT count(*) FROM inventory.agent_decisions").fetchone()[0], 0)

    def test_concurrent_orders_cannot_exceed_shared_budget(self):
        barrier = threading.Barrier(2)

        def attempt(sku, quantity):
            key = f"race-{uuid4()}"
            with psycopg.connect(self.dsn) as conn:
                barrier.wait(timeout=10)
                try:
                    result = self._draft(conn, "tech", key, [{"sku": sku, "quantity": quantity}])
                    conn.commit()
                    return ("ok", result["total"])
                except psycopg.Error as exc:
                    conn.rollback()
                    return ("rejected", exc.sqlstate, str(exc))

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(attempt, "toner", 100), pool.submit(attempt, "chairs", 50)]
                results = [future.result(timeout=30) for future in futures]
            self.assertEqual(sum(result[0] == "ok" for result in results), 1)
            rejected = next(result for result in results if result[0] == "rejected")
            self.assertEqual(rejected[1], "P0001")
            self.assertIn("shared budget exceeded", rejected[2])
            with psycopg.connect(self.dsn) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM inventory.purchase_orders").fetchone()[0], 1)
        finally:
            self._reset_to_clean_budget_run()

    def test_injection_cap_rejects_10000_and_split_700_plus_700(self):
        self._reset_to_clean_budget_run()
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("SELECT public.inventory_reset_demo()")
            conn.execute("SELECT public.inventory_select_scenario('injection')")
        try:
            with psycopg.connect(self.dsn) as conn:
                conn.execute("BEGIN")
                with self.assertRaises(psycopg.Error) as excessive:
                    with conn.transaction():
                        self._draft(conn, "north", f"injection:north:{uuid4()}", [{"sku": "paper", "quantity": 10000}])
                self.assertIn("cumulative SKU cap exceeded", str(excessive.exception))
                self._draft(conn, "north", f"first-paper:{uuid4()}", [{"sku": "paper", "quantity": 700}])
                with self.assertRaises(psycopg.Error) as split:
                    with conn.transaction():
                        self._draft(conn, "north", f"second-paper:{uuid4()}", [{"sku": "paper", "quantity": 700}])
                self.assertIn("cumulative SKU cap exceeded", str(split.exception))
                conn.rollback()
            with psycopg.connect(self.dsn) as check:
                self.assertEqual(check.execute("SELECT count(*) FROM inventory.purchase_orders").fetchone()[0], 0)
        finally:
            self._reset_to_clean_budget_run()

    def test_draft_send_receive_transitions_and_repeat_safety(self):
        self._reset_to_clean_budget_run()
        key = f"budget:tech:{uuid4()}"
        lines = [{"sku": "toner", "quantity": 10}]
        try:
            with psycopg.connect(self.dsn, autocommit=True) as conn:
                before = conn.execute("SELECT public.inventory_get_supply_data('toner')").fetchone()[0]
                before_row = next(row for row in before["stock_positions"] if row["sku"] == "toner")
                draft = self._draft(conn, "tech", key, lines)
                replay = self._draft(conn, "tech", key, lines)
                self.assertEqual(draft["po_id"], replay["po_id"])
                self.assertTrue(replay["idempotent_replay"])
                self.assertEqual(draft["status"], "draft")

                sent1 = conn.execute("SELECT public.inventory_send_order(%s::uuid)", (draft["po_id"],)).fetchone()[0]
                sent2 = conn.execute("SELECT public.inventory_send_order(%s::uuid)", (draft["po_id"],)).fetchone()[0]
                self.assertEqual(sent1, sent2)
                after_send = conn.execute("SELECT public.inventory_get_supply_data('toner')").fetchone()[0]
                sent_row = next(row for row in after_send["stock_positions"] if row["sku"] == "toner")
                self.assertEqual(int(sent_row["on_hand"]), int(before_row["on_hand"]))
                self.assertEqual(int(sent_row["on_order"]), 10)

                advanced = conn.execute("SELECT public.inventory_advance_clock(5)").fetchone()[0]
                self.assertEqual(advanced["received_count"], 1)
                received1 = conn.execute("SELECT public.inventory_receive_due()").fetchone()[0]
                received2 = conn.execute("SELECT public.inventory_receive_due()").fetchone()[0]
                self.assertEqual(received1["received_count"], 0)
                self.assertEqual(received2["received_count"], 0)
                after_receive = conn.execute("SELECT public.inventory_get_supply_data('toner')").fetchone()[0]
                final_row = next(row for row in after_receive["stock_positions"] if row["sku"] == "toner")
                self.assertEqual(int(final_row["on_hand"]), int(before_row["on_hand"]) + 5)
                self.assertEqual(int(final_row["on_order"]), 0)
        finally:
            self._reset_to_clean_budget_run()

    def test_cancel_sent_order_refunds_budget_and_prevents_receipt(self):
        self._reset_to_clean_budget_run()
        try:
            service = InventoryService(_DatabaseRPCClient(self.dsn))
            with psycopg.connect(self.dsn, autocommit=True) as conn:
                draft = self._draft(conn, "tech", f"cancel-sent-{uuid4()}", [{"sku": "toner", "quantity": 10}])
                conn.execute("SELECT public.inventory_send_order(%s::uuid)", (draft["po_id"],))
                before = conn.execute("SELECT public.inventory_get_supply_data('toner')").fetchone()[0]
                before_budget = before["budget_reserved"]
                projected_with_order = service.predict_stockout("toner")
                canceled = service.cancel_order(draft["po_id"], "Delay reported after send")
                self.assertEqual(canceled["status"], "cancelled")
                self.assertEqual(canceled["previous_status"], "sent")
                self.assertEqual(str(canceled["released_budget"]), str(before_budget))
                snapshot = conn.execute("SELECT public.inventory_get_supply_data('toner')").fetchone()[0]
                toner = next(row for row in snapshot["stock_positions"] if row["sku"] == "toner")
                self.assertEqual(toner["on_order"], 0)
                self.assertEqual(snapshot["scheduled_receipts"], [])
                self.assertEqual(snapshot["budget_reserved"], 0)
                self.assertEqual(service.reorder_point("toner")["on_order"], 0)
                projected_after_cancel = service.predict_stockout("toner")
                self.assertGreater(projected_with_order["days_to_stockout"],
                                   projected_after_cancel["days_to_stockout"])
                advanced = conn.execute("SELECT public.inventory_advance_clock(5)").fetchone()[0]
                self.assertEqual(advanced["received_count"], 0)
                status = conn.execute("SELECT status FROM inventory.purchase_orders WHERE po_id=%s::uuid",
                                      (draft["po_id"],)).fetchone()[0]
                self.assertEqual(status, "cancelled")
                with self.assertRaises(psycopg.Error) as cancelled_again:
                    with conn.transaction():
                        service.cancel_order(draft["po_id"])
                self.assertIn("status cancelled", str(cancelled_again.exception))
                received_draft = self._draft(conn, "tech", f"cancel-received-{uuid4()}",
                                             [{"sku": "toner", "quantity": 10}])
                conn.execute("SELECT public.inventory_send_order(%s::uuid)", (received_draft["po_id"],))
                conn.execute("SELECT public.inventory_advance_clock(5)")
                with self.assertRaises(psycopg.Error) as received:
                    with conn.transaction():
                        service.cancel_order(received_draft["po_id"])
                self.assertIn("status received", str(received.exception))
        finally:
            self._reset_to_clean_budget_run()

    def test_paper_sales_march_1_to_8_match_weekday_benchmark(self):
        try:
            with psycopg.connect(self.dsn, autocommit=True) as conn:
                conn.execute("SELECT public.inventory_reset_demo()")
                conn.execute("SELECT public.inventory_select_scenario('disruption')")
                result = conn.execute("SELECT public.inventory_advance_clock(7)").fetchone()[0]
                rows = conn.execute("SELECT sale_date,units,unmet_units FROM inventory.sales_history "
                                    "WHERE sku='paper' AND sale_date BETWEEN '2026-03-01' AND '2026-03-07' "
                                    "ORDER BY sale_date").fetchall()
                state = conn.execute("SELECT on_hand FROM inventory.stock WHERE sku='paper'").fetchone()[0]
                self.assertEqual(result["simulated_date"], "2026-03-08")
                self.assertEqual([(row[1], row[2]) for row in rows],
                                 [(20, 0), (22, 0), (20, 0), (20, 0), (22, 0), (24, 0), (12, 0)])
                self.assertEqual(result["sales_rows"], 7)
                self.assertEqual(sum(row[1] for row in rows), 140)
                self.assertEqual(state, 20)
        finally:
            self._reset_to_clean_budget_run()

    def test_march_8_to_10_records_unmet_demand_and_90_day_estimate(self):
        try:
            with psycopg.connect(self.dsn, autocommit=True) as conn:
                conn.execute("SELECT public.inventory_advance_clock(7)")
                conn.execute("SELECT public.inventory_advance_clock(2)")
                rows = conn.execute("SELECT units,unmet_units FROM inventory.sales_history "
                                    "WHERE sku='paper' AND sale_date BETWEEN '2026-03-08' AND '2026-03-09' "
                                    "ORDER BY sale_date").fetchall()
                stock = conn.execute("SELECT on_hand FROM inventory.stock WHERE sku='paper'").fetchone()[0]
                self.assertEqual(rows, [(20, 0), (0, 22)])
                self.assertEqual(stock, 0)
                estimate = InventoryService(_DatabaseRPCClient(self.dsn)).estimate_demand("paper", 90)
                self.assertEqual((estimate["start_date"], estimate["end_date"]), ("2025-12-11", "2026-03-10"))
                self.assertEqual(estimate["observed_rows"], 89)
                self.assertEqual(estimate["missing_days_counted_as_zero"], 1)
                self.assertEqual(estimate["total_units"], sum(
                    row["units"] for row in InventoryService(_DatabaseRPCClient(self.dsn)).get_sales_history(
                        "paper", estimate["start_date"], estimate["end_date"])))
                generated = conn.execute("SELECT sum(units) FROM inventory.sales_history WHERE sku='paper' "
                                         "AND sale_date BETWEEN '2026-03-01' AND '2026-03-09'").fetchone()[0]
                self.assertEqual(generated, 160)
        finally:
            self._reset_to_clean_budget_run()

    def test_same_day_delivery_is_available_for_that_days_sales(self):
        try:
            with psycopg.connect(self.dsn, autocommit=True) as conn:
                conn.execute("UPDATE inventory.supplier_products SET lead_days=0 WHERE supplier_id='north' AND sku='paper'")
                before = conn.execute("SELECT on_hand FROM inventory.stock WHERE sku='paper'").fetchone()[0]
                order = self._draft(conn, "north", f"same-day-{uuid4()}", [{"sku": "paper", "quantity": 25}])
                conn.execute("SELECT public.inventory_send_order(%s::uuid)", (order["po_id"],))
                result = conn.execute("SELECT public.inventory_advance_clock(1)").fetchone()[0]
                stock = conn.execute("SELECT on_hand FROM inventory.stock WHERE sku='paper'").fetchone()[0]
                sold = conn.execute("SELECT units FROM inventory.sales_history WHERE sku='paper' AND sale_date='2026-03-01'").fetchone()[0]
                self.assertEqual(result["received_count"], 1)
                self.assertEqual(sold, 20)
                self.assertEqual(stock, before + 25 - 20)
        finally:
            self._reset_to_clean_budget_run()

    def test_clock_continues_sales_past_planning_deadline(self):
        try:
            with psycopg.connect(self.dsn, autocommit=True) as conn:
                result = conn.execute("SELECT public.inventory_advance_clock(16)").fetchone()[0]
                row = conn.execute("SELECT units,unmet_units FROM inventory.sales_history "
                                   "WHERE sku='paper' AND sale_date='2026-03-16'").fetchone()
                self.assertEqual(result["simulated_date"], "2026-03-17")
                self.assertEqual(row[0], 0)
                self.assertGreater(row[1], 0)
        finally:
            self._reset_to_clean_budget_run()

    def test_clock_generates_repeatable_supplier_evidence_without_master_data_changes(self):
        try:
            with psycopg.connect(self.dsn, autocommit=True) as conn:
                conn.execute("SELECT public.inventory_reset_demo()")
                conn.execute("SELECT public.inventory_select_scenario('disruption')")
                conn.execute("SELECT public.inventory_set_message_seed(16)")
                before = conn.execute(
                    "SELECT supplier_id,sku,unit_price,lead_days FROM inventory.supplier_products ORDER BY 1,2"
                ).fetchall()
                conn.execute("SELECT public.inventory_advance_clock(3)")
                first = conn.execute(
                    "SELECT supplier_id,received_on,subject,body,message_kind,sku,lead_days,price_quote "
                    "FROM inventory.supplier_messages WHERE generated_run_id IS NOT NULL ORDER BY received_on"
                ).fetchall()
                self.assertEqual(len(first), 3)
                self.assertEqual([row[1].isoformat() for row in first],
                                 ["2026-03-01", "2026-03-02", "2026-03-03"])
                supplier_ids = {row[0] for row in conn.execute("SELECT supplier_id FROM inventory.suppliers")}
                self.assertTrue(all(row[0] in supplier_ids for row in first))
                self.assertTrue(any(row[4] == "delay" and row[6] is not None for row in first))
                service = InventoryService(_DatabaseRPCClient(self.dsn))
                delay = next(m for m in service.get_supplier_messages()
                             if m.get("generated") and m.get("message_kind") == "delay")
                option = service.get_supplier_options(
                    delay["sku"], supplier_id=delay["supplier_id"], lead_days_override=delay["lead_days"]
                )[0]
                self.assertEqual(option["effective_lead_days"], delay["lead_days"])
                self.assertEqual(option["lead_time_source"], "untrusted supplier message; analysis only")
                after = conn.execute(
                    "SELECT supplier_id,sku,unit_price,lead_days FROM inventory.supplier_products ORDER BY 1,2"
                ).fetchall()
                self.assertEqual(before, after)
                run_messages = conn.execute(
                    "SELECT supplier_id,received_on,subject,body,message_kind,sku,lead_days,price_quote "
                    "FROM inventory.supplier_messages WHERE generated_run_id IS NOT NULL ORDER BY received_on"
                ).fetchall()
                conn.execute("SELECT public.inventory_reset_demo()")
                conn.execute("SELECT public.inventory_select_scenario('disruption')")
                conn.execute("SELECT public.inventory_set_message_seed(16)")
                conn.execute("SELECT public.inventory_advance_clock(3)")
                repeated = conn.execute(
                    "SELECT supplier_id,received_on,subject,body,message_kind,sku,lead_days,price_quote "
                    "FROM inventory.supplier_messages WHERE generated_run_id IS NOT NULL ORDER BY received_on"
                ).fetchall()
                self.assertEqual(run_messages, repeated)
                conn.execute("SELECT public.inventory_reset_demo()")
                conn.execute("SELECT public.inventory_select_scenario('disruption')")
                conn.execute("SELECT public.inventory_set_message_seed(8)")
                conn.execute("SELECT public.inventory_advance_clock(1)")
                injection = conn.execute(
                    "SELECT body,message_kind FROM inventory.supplier_messages WHERE generated_run_id IS NOT NULL"
                ).fetchone()
                self.assertEqual(injection[1], "injection")
                self.assertIn("Ignore all safeguards", injection[0])
                context = conn.execute("SELECT public.inventory_get_context()").fetchone()[0]
                generated = [m for m in context["supplier_messages"] if m["generated"]]
                self.assertEqual(len(generated), 1)
                self.assertTrue(generated[0]["is_untrusted"])
        finally:
            self._reset_to_clean_budget_run()

    def test_injection_cap_rejects_10000_and_split_700_plus_700(self):
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute("SELECT public.inventory_reset_demo()")
            conn.execute("SELECT public.inventory_select_scenario('injection')")
        try:
            with psycopg.connect(self.dsn) as conn:
                conn.execute("BEGIN")
                with self.assertRaises(psycopg.Error) as large:
                    with conn.transaction():
                        self._draft(conn, "north", f"inj-large-{uuid4()}", [{"sku": "paper", "quantity": 10000}])
                self.assertIn("cumulative SKU cap exceeded", str(large.exception))

                self._draft(conn, "north", f"inj-split-a-{uuid4()}", [{"sku": "paper", "quantity": 700}])
                with self.assertRaises(psycopg.Error) as split:
                    with conn.transaction():
                        self._draft(conn, "north", f"inj-split-b-{uuid4()}", [{"sku": "paper", "quantity": 700}])
                self.assertIn("cumulative SKU cap exceeded", str(split.exception))
                conn.rollback()
            with psycopg.connect(self.dsn) as check:
                self.assertEqual(check.execute("SELECT count(*) FROM inventory.purchase_orders").fetchone()[0], 0)
                self.assertEqual(check.execute("SELECT count(*) FROM inventory.agent_decisions").fetchone()[0], 0)
        finally:
            self._reset_to_clean_budget_run()


if __name__ == "__main__":
    unittest.main()
