from __future__ import annotations

import unittest
import importlib.util
from datetime import date, timedelta
from decimal import Decimal

from inventory_agent.service import InventoryService
from inventory_agent.tools import CreateOrderInput, MODEL_TOOL_NAMES, PlanInput, create_model_tools, stable_order_idempotency_key
from pydantic import ValidationError


AS_OF = date(2026, 3, 1)


def supplier(supplier_id, price, *, lead=2, pack=1, moq=1, breaks=()):
    return {"supplier_id": supplier_id, "unit_price": str(price), "pack_size": pack, "moq": moq,
            "lead_days": lead, "price_breaks": [{"quantity": q, "unit_price": str(p)} for q, p in breaks]}


def product(sku, name, options, *, on_hand=0, safety=0, cap=None, ordered=0):
    return {"sku": sku, "name": name, "unit": "each", "on_hand": on_hand, "safety_stock": safety,
            "cap": cap, "ordered_units": ordered, "suppliers": options}


def snapshot(products, scenario="consolidation", *, budget=20000, reserved=0, positions=None, receipts=(), messages=()):
    positions = positions or {p["sku"]: {"sku": p["sku"], "on_hand": p["on_hand"],
                                          "safety_stock": p["safety_stock"], "on_order": 0} for p in products}
    return {"context": {"scenario": scenario, "simulated_date": AS_OF.isoformat(), "deadline": "2026-03-15",
                         "currency": "USD", "run_id": "test-run", "budget": str(budget),
                         "budget_reserved": str(reserved), "products": products,
                         "supplier_messages": list(messages)},
            "supplier_terms": [
                {"supplier_id": "desk", "name": "Desk Essentials", "order_fee": "20", "shipping_fee": "30",
                 "free_shipping_threshold": "600", "minimum_order_value": "100"},
                {"supplier_id": "north", "name": "North Paper Co.", "order_fee": "0", "shipping_fee": "0",
                 "free_shipping_threshold": None, "minimum_order_value": "100"},
                {"supplier_id": "west", "name": "West Wholesale", "order_fee": "0", "shipping_fee": "0",
                 "free_shipping_threshold": None, "minimum_order_value": "100"},
                {"supplier_id": "tech", "name": "Tech Office Supply", "order_fee": "30", "shipping_fee": "60",
                 "free_shipping_threshold": "5000", "minimum_order_value": "100"},
            ],
            "stock_positions": list(positions.values()), "scheduled_receipts": list(receipts),
            "budget_reserved": str(reserved)}


class Response:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, client, name, params):
        self.client, self.name, self.params = client, name, params

    def execute(self):
        if self.name == "inventory_get_supply_data":
            return Response(self.client.snapshot)
        if self.name == "inventory_get_sales_history":
            sku = self.params["p_sku"]
            start = date.fromisoformat(self.params["p_start_date"])
            end = date.fromisoformat(self.params["p_end_date"])
            return Response([row for row in self.client.sales.get(sku, [])
                             if start <= date.fromisoformat(row["sale_date"]) <= end])
        if self.name == "inventory_create_draft":
            return Response({"idempotency_key": self.params["p_idempotency_key"]})
        return Response(None)


class FakeClient:
    def __init__(self, data, sales=None):
        self.snapshot = data
        self.sales = sales or {}
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        return FakeQuery(self, name, params)


def daily_rows(sku: str, units: int, days: int = 90):
    return [{"sale_id": f"{sku}:{day.isoformat()}", "sku": sku, "sale_date": day.isoformat(),
             "units": units, "annotation": None}
            for day in (AS_OF - timedelta(days=offset) for offset in reversed(range(days)))]


class InventoryServiceTests(unittest.TestCase):
    def service(self, data, sales=None):
        return InventoryService(FakeClient(data, sales))

    def test_eoq_d_1000_s_10_h_2_is_100(self):
        p = product("sample", "Sample", [supplier("north", 10)])
        service = self.service(snapshot([p], scenario="budget"))
        result = service.calculate_eoq("sample", annual_demand=1000, ordering_cost=10, holding_rate="0.20")
        option = result["suppliers"][0]
        self.assertEqual(option["eoq"], 100)
        self.assertEqual(option["selected_candidate"]["quantity"], 100)

    def test_eoq_uses_half_up_rounding(self):
        p = product("sample", "Sample", [supplier("north", 9)])
        result = self.service(snapshot([p], scenario="budget")).calculate_eoq(
            "sample", annual_demand=1000, ordering_cost=10, holding_rate="0.20")
        self.assertEqual(result["suppliers"][0]["eoq"], 105)

    def test_all_unit_price_break_is_a_candidate(self):
        p = product("pens", "Pens", [supplier("desk", 1, breaks=[(500, "0.95")])])
        result = self.service(snapshot([p])).calculate_eoq(
            "pens", annual_demand=3650, ordering_cost=10, holding_rate="0.20")
        candidates = result["suppliers"][0]["candidates"]
        self.assertTrue(any(row["quantity"] == 500 and row["unit_price"] == "0.95" for row in candidates))

    def test_zero_demand_has_zero_eoq_and_no_stockout(self):
        p = product("paper", "Paper", [supplier("north", 5)], on_hand=0)
        service = self.service(snapshot([p], scenario="budget"))
        eoq = service.calculate_eoq("paper", annual_demand=0)
        prediction = service.predict_stockout("paper")
        self.assertEqual(eoq["suppliers"][0]["eoq"], 0)
        self.assertIsNone(prediction["stockout_date"])

    def test_only_annotated_in_window_ids_can_be_excluded(self):
        p = product("pens", "Pens", [supplier("desk", 1)])
        rows = daily_rows("pens", 0)
        marked_date = (AS_OF - timedelta(days=1)).isoformat()
        marked = next(row for row in rows if row["sale_date"] == marked_date)
        marked["units"], marked["annotation"] = 900, "one-off event"
        service = self.service(snapshot([p]), {"pens": rows})
        included = service.estimate_demand("pens")
        excluded = service.estimate_demand("pens", exclude_sale_ids=[marked["sale_id"]])
        self.assertEqual(included["average_daily_demand"], "10")
        self.assertEqual(excluded["average_daily_demand"], "0")
        self.assertEqual(excluded["window_days"], 90)
        with self.assertRaisesRegex(ValueError, "annotated"):
            service.estimate_demand("pens", exclude_sale_ids=[rows[0]["sale_id"]])
        with self.assertRaisesRegex(ValueError, "annotated"):
            service.estimate_demand("pens", exclude_sale_ids=["other-sku:2026-02-28"])

    def test_desk_basket_is_750_separate_and_620_consolidated(self):
        products = [
            product("pens", "Pens", [supplier("desk", 1)]),
            product("notebooks", "Notebooks", [supplier("desk", 3)]),
            product("markers", "Markers", [supplier("desk", 2)]),
        ]
        service = self.service(snapshot(products))
        lines = [{"sku": sku, "supplier_id": "desk", "quantity": 100}
                 for sku in ("pens", "notebooks", "markers")]
        combined = service.order_total_cost(lines)
        separate = sum(Decimal(service.order_total_cost([line])["total"]) for line in lines)
        self.assertEqual(combined["total"], "620.00")
        self.assertEqual(separate, Decimal("750"))

    def test_order_cost_rejects_bad_or_duplicate_quantities(self):
        p = product("pens", "Pens", [supplier("desk", 1)])
        service = self.service(snapshot([p]))
        for quantity in (0, -1, 1.5, True):
            with self.subTest(quantity=quantity), self.assertRaises(ValueError):
                service.order_total_cost([{"sku": "pens", "supplier_id": "desk", "quantity": quantity}])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            service.order_total_cost([
                {"sku": "pens", "supplier_id": "desk", "quantity": 100},
                {"sku": "pens", "supplier_id": "desk", "quantity": 100},
            ])

    def test_plan_respects_remaining_cumulative_cap(self):
        p = product("paper", "Paper", [supplier("north", 5), supplier("west", "5.60", lead=3)],
                    on_hand=10, safety=40, cap=1200, ordered=1190)
        data = snapshot([p], scenario="budget")
        for term in data["supplier_terms"]:
            term["minimum_order_value"] = "0"
        service = self.service(data, {"paper": daily_rows("paper", 20)})
        plan = service.plan_orders()
        self.assertEqual(len(plan["plans_by_sku"]), 1)
        self.assertLessEqual(plan["plans_by_sku"][0]["quantity"], 10)

    def test_scheduled_receipt_is_available_at_start_of_due_date(self):
        p = product("paper", "Paper", [supplier("north", 5)], on_hand=10)
        rows = daily_rows("paper", 5)
        data = snapshot([p], scenario="budget", receipts=[{"sku": "paper", "quantity": 10,
                                                           "expected_date": "2026-03-02", "po_id": "test"}],
                        positions={"paper": {"sku": "paper", "on_hand": 10, "safety_stock": 0, "on_order": 10}})
        prediction = self.service(data, {"paper": rows}).predict_stockout("paper")
        self.assertEqual(prediction["stockout_date"], "2026-03-05")
        self.assertEqual(prediction["on_order"], 10)

    def test_reorder_point_does_not_let_late_receipt_mask_stockout(self):
        p = product("paper", "Paper", [supplier("west", "5.60", lead=3)],
                    on_hand=80, safety=40, cap=1200, ordered=200)
        data = snapshot(
            [p], scenario="disruption",
            receipts=[{"sku": "paper", "quantity": 200, "expected_date": "2026-03-12", "po_id": "late"}],
            positions={"paper": {"sku": "paper", "on_hand": 80, "safety_stock": 40, "on_order": 200}},
        )
        service = self.service(data, {"paper": daily_rows("paper", 20)})
        reorder = service.reorder_point("paper", lead_days_override=3)
        projection = service.predict_stockout("paper")
        self.assertEqual(projection["stockout_date"], "2026-03-05")
        self.assertEqual(reorder["receipts_within_lead_time"], 0)
        self.assertTrue(reorder["reorder_needed"])

    def test_plan_warns_when_late_receipt_and_budget_leave_deadline_gap(self):
        p = product("paper", "Paper", [supplier("north", 5, lead=2), supplier("west", "5.60", lead=3)],
                    on_hand=160, safety=40, cap=1200, ordered=200)
        data = snapshot(
            [p], scenario="disruption", budget=20000, reserved=19700,
            receipts=[{"sku": "paper", "quantity": 200, "expected_date": "2026-03-12", "po_id": "late"}],
            positions={"paper": {"sku": "paper", "on_hand": 160, "safety_stock": 40, "on_order": 200}},
            messages=[{"supplier_id": "north", "subject": "Paper lead-time change",
                       "body": "A supply disruption moves master paper lead time from 2 days to 21 days."}],
        )
        plan = self.service(data, {"paper": daily_rows("paper", 20)}).plan_orders()
        self.assertEqual(plan["plans_by_sku"][0]["supplier_id"], "west")
        self.assertTrue(plan["warnings"])
        self.assertIn("below", plan["plans_by_sku"][0]["deadline_coverage_warning"])

    def test_plan_warns_when_receipt_arrives_after_deadline(self):
        p = product("paper", "Paper", [supplier("north", 5, lead=2), supplier("west", "5.60", lead=3)],
                    on_hand=160, safety=40, cap=1200, ordered=200)
        data = snapshot(
            [p], scenario="disruption", budget=20000, reserved=19700,
            receipts=[{"sku": "paper", "quantity": 200, "expected_date": "2026-03-16", "po_id": "late"}],
            positions={"paper": {"sku": "paper", "on_hand": 160, "safety_stock": 40, "on_order": 200}},
            messages=[{"supplier_id": "north", "subject": "Paper lead-time change",
                       "body": "A supply disruption moves master paper lead time from 2 days to 21 days."}],
        )
        plan = self.service(data, {"paper": daily_rows("paper", 20)}).plan_orders()
        self.assertEqual(plan["plans_by_sku"][0]["supplier_id"], "west")
        self.assertTrue(plan["warnings"])
        self.assertIn("below", plan["plans_by_sku"][0]["deadline_coverage_warning"])

    def test_disruption_switches_from_north_to_west(self):
        p = product("paper", "Paper", [supplier("north", 5, lead=2), supplier("west", "5.60", lead=3)],
                    on_hand=160, safety=40, cap=1200)
        data = snapshot([p], scenario="disruption", messages=[{
            "subject": "Paper lead-time change",
            "body": "A supply disruption moves master paper lead time from 2 days to 21 days.",
        }])
        service = self.service(data, {"paper": daily_rows("paper", 20)})
        plan = service.plan_orders()
        self.assertEqual(plan["plans_by_sku"][0]["supplier_id"], "west")
        self.assertEqual(plan["plans_by_sku"][0]["effective_lead_days"], 3)
        north = service.get_supplier_options("paper", supplier_id="north", lead_days_override=21)[0]
        self.assertEqual(north["effective_lead_days"], 21)
        self.assertEqual(north["lead_days"], 2)

    def test_budget_shrink_respects_supplier_budget(self):
        p = product("pens", "Pens", [supplier("desk", 1)], on_hand=0)
        data = snapshot([p], budget=20000, reserved=19850)
        service = self.service(data, {"pens": daily_rows("pens", 100)})
        plan = service.plan_orders(target_cover_days=14)
        self.assertEqual(plan["budget_available_before_plan"], "150.00")
        self.assertLessEqual(Decimal(plan["total"]), Decimal("150"))
        self.assertEqual(plan["plans_by_sku"][0]["quantity"], 100)

    def test_model_tool_list_excludes_notebook_state_utilities(self):
        if importlib.util.find_spec("langchain_core") is None:
            self.skipTest("langchain-core is not installed in this test runtime")
        p = product("pens", "Pens", [supplier("desk", 1)])
        tools = create_model_tools(self.service(snapshot([p])))
        self.assertEqual(tuple(tool.name for tool in tools), MODEL_TOOL_NAMES)
        self.assertNotIn("receive_due", MODEL_TOOL_NAMES)
        self.assertNotIn("reset_scenario", MODEL_TOOL_NAMES)
        for tool in tools:
            schema = tool.args_schema.model_json_schema()
            self.assertNotIn("budget_override", str(schema))
            self.assertNotIn("client_key", str(schema))
            self.assertNotIn("sql", schema.get("properties", {}))

    def test_order_and_plan_schemas_forbid_prices_and_budget_cap_overrides(self):
        order = CreateOrderInput.model_validate({
            "supplier_id": "desk", "lines": [{"sku": "pens", "quantity": 10}],
        })
        self.assertEqual(order.model_dump()["lines"][0], {"sku": "pens", "quantity": 10})
        self.assertNotIn("idempotency_key", CreateOrderInput.model_json_schema()["properties"])
        with self.assertRaises(ValidationError):
            CreateOrderInput.model_validate({
                "supplier_id": "desk", "idempotency_key": "invented",
                "lines": [{"sku": "pens", "quantity": 10, "unit_price": 0}],
            })
        with self.assertRaises(ValidationError):
            CreateOrderInput.model_validate({
                "supplier_id": "desk",
                "lines": [{"sku": "pens", "quantity": 1.5}],
            })
        with self.assertRaises(ValidationError):
            PlanInput.model_validate({"budget_override": 1})

    def test_model_order_key_is_stable_and_not_model_supplied(self):
        self.assertEqual(stable_order_idempotency_key("consolidation", "desk"), "consolidation:desk")
        self.assertNotIn("idempotency_key", CreateOrderInput.model_json_schema()["properties"])
        with self.assertRaises(ValueError):
            stable_order_idempotency_key("consolidation", "desk:invented")


if __name__ == "__main__":
    unittest.main()
