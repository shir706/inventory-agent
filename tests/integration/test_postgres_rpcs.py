"""Isolated PostgreSQL integration tests. Never fall back to SUPABASE_URL or KEY."""

from __future__ import annotations

import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

try:
    import psycopg
except ImportError:  # pragma: no cover - package pin is in requirements.txt
    psycopg = None


ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "supabase" / "migrations"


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
            ).fetchone()[0], 90)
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

                conn.execute("SELECT public.inventory_advance_clock(4)")
                received1 = conn.execute("SELECT public.inventory_receive_due()").fetchone()[0]
                received2 = conn.execute("SELECT public.inventory_receive_due()").fetchone()[0]
                self.assertEqual(received1["received_count"], 1)
                self.assertEqual(received2["received_count"], 0)
                after_receive = conn.execute("SELECT public.inventory_get_supply_data('toner')").fetchone()[0]
                final_row = next(row for row in after_receive["stock_positions"] if row["sku"] == "toner")
                self.assertEqual(int(final_row["on_hand"]), int(before_row["on_hand"]) + 10)
                self.assertEqual(int(final_row["on_order"]), 0)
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
