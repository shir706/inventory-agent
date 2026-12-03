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
        self.memory.call("inventory_advance_clock", {"p_days": 4})
        self.assertEqual(self.memory.call("inventory_receive_due", {})["received_count"], 1)
        self.assertEqual(self.memory.call("inventory_receive_due", {})["received_count"], 0)
        after_receive = self.service._positions(self.service._snapshot())["toner"]
        self.assertEqual(after_receive["on_hand"], before["on_hand"] + 10)
        self.assertEqual(after_receive["on_order"], 0)


if __name__ == "__main__":
    unittest.main()
