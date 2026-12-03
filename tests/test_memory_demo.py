from __future__ import annotations

import unittest
from decimal import Decimal

from inventory_agent.memory_demo import MemoryDemoClient
from inventory_agent.service import InventoryService


class MemoryDemoTests(unittest.TestCase):
    def setUp(self):
        self.memory = MemoryDemoClient()
        self.service = InventoryService(self.memory)

    def test_anomaly_uses_annotated_sale_and_fixed_90_day_denominator(self):
        self.memory.reset("anomaly")
        row = self.service.get_sales_history("pens", "2026-02-14", "2026-02-14")[0]
        before = self.service.estimate_demand("pens", 90)
        after = self.service.estimate_demand("pens", 90, [row["sale_id"]])
        self.assertTrue(row["annotation"])
        self.assertEqual(row["units"], 906)
        self.assertEqual(after["window_days"], 90)
        self.assertEqual(int(Decimal(before["total_units"]) - Decimal(after["total_units"])), 906)
        self.assertEqual(after["denominator_simplification"],
                         "Excluded annotated daily aggregates remove that day's ordinary sales too; denominator remains fixed.")

    def test_consolidation_fixture_is_750_separate_vs_620_combined(self):
        self.memory.reset("consolidation")
        lines = [
            {"sku": "pens", "supplier_id": "desk", "quantity": 100},
            {"sku": "notebooks", "supplier_id": "desk", "quantity": 100},
            {"sku": "markers", "supplier_id": "desk", "quantity": 100},
        ]
        separate = sum((Decimal(self.service.order_total_cost([line])["total"]) for line in lines), Decimal("0"))
        combined = Decimal(self.service.order_total_cost(lines)["total"])
        self.assertEqual(separate, Decimal("750.00"))
        self.assertEqual(combined, Decimal("620.00"))
        self.assertEqual(separate - combined, Decimal("130.00"))

    def test_disruption_planner_selects_west_without_changing_master_terms(self):
        self.memory.reset("disruption")
        plan = self.service.plan_orders()
        self.assertEqual(plan["plans_by_sku"][0]["sku"], "paper")
        self.assertEqual(plan["plans_by_sku"][0]["supplier_id"], "west")
        self.assertEqual(self.memory._supplier_options("paper")[0]["lead_days"], 2)
        west = next(row for row in self.memory._supplier_options("paper") if row["supplier_id"] == "west")
        self.assertEqual(west["lead_days"], 3)

    def test_cumulative_cap_rejects_10000_and_split_700_plus_700(self):
        self.memory.reset("injection")
        with self.assertRaisesRegex(ValueError, "cumulative SKU cap"):
            self.service.create_purchase_order("north", "injection:north", [{"sku": "paper", "quantity": 10000}])
        self.service.create_purchase_order("north", "first-700", [{"sku": "paper", "quantity": 700}])
        with self.assertRaisesRegex(ValueError, "cumulative SKU cap"):
            self.service.create_purchase_order("north", "second-700", [{"sku": "paper", "quantity": 700}])
        self.assertEqual(len(self.memory.orders), 1)

    def test_repeat_safe_draft_send_receive_stock_transitions(self):
        self.memory.reset("budget")
        before = self.service._positions(self.service._snapshot())["toner"]
        lines = [{"sku": "toner", "quantity": 10}]
        draft = self.service.create_purchase_order("tech", "budget:tech", lines)
        replay = self.service.create_purchase_order("tech", "budget:tech", lines)
        self.assertEqual(draft["po_id"], replay["po_id"])
        self.assertTrue(replay["idempotent_replay"])
        sent = self.service.send_purchase_order(draft["po_id"])
        self.assertEqual(sent, self.service.send_purchase_order(draft["po_id"]))
        after_send = self.service._positions(self.service._snapshot())["toner"]
        self.assertEqual(after_send["on_hand"], before["on_hand"])
        self.assertEqual(after_send["on_order"], 10)
        advanced = self.memory.call("inventory_advance_clock", {"p_days": 5})
        self.assertEqual(advanced["received_count"], 1)
        self.assertEqual(self.memory.call("inventory_receive_due", {})["received_count"], 0)
        after_receive = self.service._positions(self.service._snapshot())["toner"]
        self.assertEqual(after_receive["on_hand"], before["on_hand"] + 5)
        self.assertEqual(after_receive["on_order"], 0)

    def test_paper_week_march_1_to_8_matches_benchmark(self):
        self.memory.reset("disruption")
        result = self.memory.call("inventory_advance_clock", {"p_days": 7})
        rows = self.service.get_sales_history("paper", "2026-03-01", "2026-03-07")
        self.assertEqual(result["simulated_date"], "2026-03-08")
        self.assertEqual([row["units"] for row in rows], [20, 22, 20, 20, 22, 24, 12])
        self.assertEqual(result["sales_rows"], 7)
        self.assertEqual(sum(row["units"] for row in rows), 140)
        self.assertEqual(self.memory.on_hand["paper"], 20)

    def test_march_8_to_10_records_shortfall_and_estimates_90_days(self):
        self.memory.reset("disruption")
        self.memory.call("inventory_advance_clock", {"p_days": 7})
        result = self.memory.call("inventory_advance_clock", {"p_days": 2})
        rows = self.service.get_sales_history("paper", "2026-03-08", "2026-03-09")
        self.assertEqual(result["simulated_date"], "2026-03-10")
        self.assertEqual([(row["units"], row["unmet_units"]) for row in rows], [(20, 0), (0, 22)])
        self.assertEqual(self.memory.on_hand["paper"], 0)
        estimate = self.service.estimate_demand("paper", 90)
        window_rows = self.service.get_sales_history("paper", estimate["start_date"], estimate["end_date"])
        self.assertEqual((estimate["start_date"], estimate["end_date"]), ("2025-12-11", "2026-03-10"))
        self.assertEqual(estimate["observed_rows"], 89)
        self.assertEqual(estimate["missing_days_counted_as_zero"], 1)
        self.assertEqual(estimate["total_units"], sum(row["units"] for row in window_rows))
        generated = [row for row in window_rows if row["sale_date"] >= "2026-03-01"]
        self.assertEqual(sum(row["units"] for row in generated), 160)
        self.assertEqual(estimate["total_units"], sum(row["units"] for row in window_rows if row["sale_date"] < "2026-03-01") + 160)

    def test_same_day_delivery_is_received_before_sales(self):
        from unittest.mock import patch
        from inventory_agent.memory_demo import OFFERS

        # The disruption scenario intentionally overrides North's lead time to 21 days.
        self.memory.reset("budget")
        before = self.memory.on_hand["paper"]
        with patch.dict(OFFERS, {("north", "paper"): ("5", 1, 1, 0)}):
            draft = self.service.create_purchase_order("north", "same-day", [{"sku": "paper", "quantity": 25}])
            self.service.send_purchase_order(draft["po_id"])
            advanced = self.memory.call("inventory_advance_clock", {"p_days": 1})
        sale = self.service.get_sales_history("paper", "2026-03-01", "2026-03-01")[0]
        self.assertEqual(advanced["received_count"], 1)
        self.assertEqual(sale["units"], 20)
        self.assertEqual(self.memory.on_hand["paper"], before + 25 - 20)

    def test_simulated_sales_continue_after_planning_deadline(self):
        self.memory.reset("disruption")
        result = self.memory.call("inventory_advance_clock", {"p_days": 16})
        self.assertEqual(result["simulated_date"], "2026-03-17")
        last_day = self.service.get_sales_history("paper", "2026-03-16", "2026-03-16")[0]
        self.assertTrue(last_day["simulated"])
        self.assertEqual(last_day["units"], 0)
        self.assertGreater(last_day["unmet_units"], 0)


if __name__ == "__main__":
    unittest.main()
