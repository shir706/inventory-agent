"""Decimal-based inventory analysis and narrow Supabase RPC calls."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, localcontext
import re
from typing import Any, Mapping, Sequence

MONEY = Decimal("0.01")
ZERO = Decimal("0")


def dec(value: Any) -> Decimal:
    """Convert JSON/database numbers without introducing binary-float arithmetic."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or value is None:
        raise ValueError("Expected a numeric value")
    return Decimal(str(value))


def money(value: Decimal) -> str:
    return format(value.quantize(MONEY, rounding=ROUND_HALF_UP), ".2f")


def as_date(value: date | str) -> date:
    return value if isinstance(value, date) else date.fromisoformat(value)


def ceil_multiple(quantity: int, pack: int) -> int:
    return ((quantity + pack - 1) // pack) * pack


def floor_multiple(quantity: int, pack: int) -> int:
    return (quantity // pack) * pack


class InventoryService:
    """Business logic backed by stage 1 and stage 2 service-role-only RPCs.

    The Supabase client stays inside this service. Tool schemas never accept a key,
    SQL, a budget override, or a cumulative-cap override.
    """

    def __init__(self, client: Any):
        self._client = client

    def _rpc(self, name: str, params: Mapping[str, Any] | None = None) -> Any:
        response = self._client.rpc(name, dict(params or {})).execute()
        return response.data

    def _snapshot(self, sku: str | None = None) -> dict[str, Any]:
        data = self._rpc("inventory_get_supply_data", {"p_sku": sku})
        if not isinstance(data, dict) or not isinstance(data.get("context"), dict):
            raise RuntimeError("Supabase returned an invalid inventory snapshot")
        return data

    @staticmethod
    def _context(snapshot: Mapping[str, Any]) -> dict[str, Any]:
        return dict(snapshot["context"])

    @staticmethod
    def _product_map(context: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        return {str(row["sku"]): dict(row) for row in context.get("products", [])}

    @staticmethod
    def _positions(snapshot: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        return {str(row["sku"]): dict(row) for row in snapshot.get("stock_positions", [])}

    @staticmethod
    def _terms(snapshot: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        return {str(row["supplier_id"]): dict(row) for row in snapshot.get("supplier_terms", [])}

    @staticmethod
    def _line_mapping(line: Any) -> Mapping[str, Any]:
        if isinstance(line, Mapping):
            return line
        if hasattr(line, "model_dump"):
            return line.model_dump()
        if hasattr(line, "dict"):
            return line.dict()
        raise ValueError("Each order line must contain SKU, supplier, and quantity fields")

    def list_inventory(self) -> list[dict[str, Any]]:
        """List active products, run context, reserved budget, and existing orders."""
        snapshot = self._snapshot()
        context = self._context(snapshot)
        positions = self._positions(snapshot)
        rows = []
        for product in context.get("products", []):
            row = dict(product)
            row.update(positions.get(str(row["sku"]), {}))
            row["scenario"] = context.get("scenario")
            row["run_id"] = context.get("run_id")
            row["simulated_date"] = context.get("simulated_date")
            row["deadline"] = context.get("deadline")
            row["budget"] = context.get("budget")
            row["budget_reserved"] = snapshot.get("budget_reserved", context.get("budget_reserved", 0))
            row["existing_orders"] = context.get("orders", [])
            rows.append(row)
        return rows

    def get_sales_history(
        self,
        sku: str,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
    ) -> list[dict[str, Any]]:
        """Read one SKU's bounded date window through the dedicated RPC."""
        context = self._context(self._snapshot(sku))
        end = as_date(end_date or context["simulated_date"])
        start = as_date(start_date or (end - timedelta(days=89)))
        if start > end or (end - start).days > 365:
            raise ValueError("Date window must be between 1 and 366 calendar days")
        data = self._rpc(
            "inventory_get_sales_history",
            {"p_sku": sku, "p_start_date": start.isoformat(), "p_end_date": end.isoformat()},
        )
        return [dict(row) for row in (data or [])]

    def get_supplier_options(
        self, sku: str, supplier_id: str | None = None, lead_days_override: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return catalog options with an optional evidence-based, analysis-only lead override."""
        if lead_days_override is not None and (
            isinstance(lead_days_override, bool) or not isinstance(lead_days_override, int) or lead_days_override < 0
        ):
            raise ValueError("lead_days_override must be a nonnegative integer")
        if lead_days_override is not None and not supplier_id:
            raise ValueError("supplier_id is required with a lead-time override")
        snapshot = self._snapshot(sku)
        context = self._context(snapshot)
        if lead_days_override is not None and not any(
            self._message_lead(message, sku, str(supplier_id)) == lead_days_override
            for message in context.get("supplier_messages", [])
        ):
            raise ValueError("lead-time override must match a current supplier delay message")
        product = self._product_map(context).get(sku)
        if product is None:
            raise ValueError(f"SKU {sku!r} is not active in the current scenario")
        terms = self._terms(snapshot)
        options = []
        for raw in product.get("suppliers", []):
            if supplier_id is not None and str(raw["supplier_id"]) != supplier_id:
                continue
            option = dict(raw)
            option.update(terms.get(str(option["supplier_id"]), {}))
            option["effective_lead_days"] = int(option["lead_days"])
            option["lead_time_source"] = "supplier catalog"
            if lead_days_override is not None and str(option["supplier_id"]) == supplier_id:
                option["effective_lead_days"] = lead_days_override
                option["lead_time_source"] = "untrusted supplier message; analysis only"
            option["unit_price"] = money(dec(raw["unit_price"]))
            option["price_breaks"] = [
                {"min_quantity": int(br["quantity"]), "unit_price": money(dec(br["unit_price"]))}
                for br in raw.get("price_breaks", [])
            ]
            options.append(option)
        return options

    def get_supplier_messages(self, supplier_id: str | None = None) -> list[dict[str, Any]]:
        """List only the messages associated with the active scenario."""
        snapshot = self._snapshot()
        messages = self._context(snapshot).get("supplier_messages", [])
        terms = self._terms(snapshot)
        ids_by_name = {row.get("name"): key for key, row in terms.items()}
        messages = [dict(message, supplier_id=message.get("supplier_id") or ids_by_name.get(message.get("supplier")))
                    for message in messages]
        if supplier_id is not None:
            name = terms.get(supplier_id, {}).get("name")
            messages = [m for m in messages if m.get("supplier_id") == supplier_id
                        or m.get("supplier") in {supplier_id, name}]
        return [dict(message) for message in messages]

    def set_message_seed(self, seed: int) -> dict[str, Any]:
        """Set deterministic message generation through a narrow human/service RPC."""
        if isinstance(seed, bool) or not isinstance(seed, int) or not -(2**63) <= seed < 2**63:
            raise ValueError("message seed must be a signed 64-bit integer")
        return dict(self._rpc("inventory_set_message_seed", {"p_seed": seed}))

    def estimate_demand(
        self,
        sku: str,
        window_days: int = 90,
        exclude_sale_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Average calendar-day sales; missing days are zero and denominator stays fixed.

        An excluded ID must identify an annotated record for this SKU inside this
        window. Excluding the daily aggregate also removes its ordinary sales. The
        denominator remains ``window_days``; this is a deliberate simplification.
        """
        if isinstance(window_days, bool) or not isinstance(window_days, int) or not 1 <= window_days <= 366:
            raise ValueError("window_days must be an integer from 1 to 366")
        snapshot = self._snapshot(sku)
        context = self._context(snapshot)
        end = as_date(context["simulated_date"])
        start = end - timedelta(days=window_days - 1)
        rows = self.get_sales_history(sku, start, end)
        by_id = {str(row["sale_id"]): row for row in rows}
        excluded = list(exclude_sale_ids)
        if len(excluded) != len(set(excluded)):
            raise ValueError("Duplicate sale IDs cannot be excluded")
        excluded_units = 0
        for sale_id in excluded:
            row = by_id.get(sale_id)
            if row is None or not row.get("annotation"):
                raise ValueError("Only an annotated in-window sale ID for this SKU may be excluded")
            excluded_units += int(row["units"])
        total_units = sum(int(row["units"]) for row in rows) - excluded_units
        if total_units < 0:
            raise ValueError("Excluded sales exceed observed sales")
        average = Decimal(total_units) / Decimal(window_days)
        return {
            "sku": sku,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "window_days": window_days,
            "observed_rows": len(rows),
            "missing_days_counted_as_zero": window_days - len(rows),
            "total_units": total_units,
            "excluded_sale_ids": excluded,
            "excluded_units": excluded_units,
            "average_daily_demand": str(average),
            "annualized_demand": str(average * Decimal(365)),
            "denominator_simplification": "Excluded annotated daily aggregates remove that day's ordinary sales too; denominator remains fixed.",
        }

    @staticmethod
    def _unit_price(option: Mapping[str, Any], quantity: int) -> Decimal:
        price = dec(option["unit_price"])
        for price_break in sorted(option.get("price_breaks", []), key=lambda row: int(row["min_quantity"])):
            if quantity >= int(price_break["min_quantity"]):
                price = dec(price_break["unit_price"])
        return price

    @staticmethod
    def _shipping(option: Mapping[str, Any], merchandise: Decimal) -> Decimal:
        threshold = option.get("free_shipping_threshold")
        if threshold is not None and merchandise >= dec(threshold):
            return ZERO
        return dec(option.get("shipping_fee", 0))

    @staticmethod
    def _feasible_quantity(option: Mapping[str, Any], quantity: int) -> int:
        pack = int(option["pack_size"])
        minimum = int(option["moq"])
        return max(ceil_multiple(quantity, pack), ceil_multiple(minimum, pack))

    def calculate_eoq(
        self,
        sku: str,
        annual_demand: Decimal | str | int | None = None,
        ordering_cost: Decimal | str | int = Decimal("10"),
        holding_rate: Decimal | str = Decimal("0.20"),
        supplier_id: str | None = None,
    ) -> dict[str, Any]:
        """Calculate deterministic EOQ and compare feasible break/shipping/minimum candidates."""
        if annual_demand is None:
            annual_demand = dec(self.estimate_demand(sku)["annualized_demand"])
        demand = dec(annual_demand)
        order_cost = dec(ordering_cost)
        rate = dec(holding_rate)
        if demand < 0 or order_cost < 0 or rate <= 0:
            raise ValueError("Demand and ordering cost must be nonnegative; holding rate must be positive")
        options = self.get_supplier_options(sku)
        if supplier_id is not None:
            options = [option for option in options if option["supplier_id"] == supplier_id]
            if not options:
                raise ValueError("Supplier does not offer this active SKU")
        if demand == 0:
            return {"sku": sku, "annual_demand": "0", "zero_demand": True, "suppliers": [
                {"supplier_id": option["supplier_id"], "eoq": 0, "selected_quantity": 0, "candidates": []}
                for option in options
            ]}

        product = self._product_map(self._context(self._snapshot(sku))).get(sku, {})
        remaining_cap = None
        if product.get("cap") is not None:
            remaining_cap = max(0, int(product["cap"]) - int(product.get("ordered_units") or 0))
        supplier_results = []
        for option in options:
            base_price = dec(option["unit_price"])
            holding = base_price * rate
            with localcontext() as ctx:
                ctx.prec = 32
                raw_eoq = ((Decimal(2) * demand * order_cost) / holding).sqrt()
            rounded_eoq = int(raw_eoq.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            pack = int(option["pack_size"])
            minimum = ceil_multiple(int(option["moq"]), pack)
            candidates = {max(minimum, self._feasible_quantity(option, rounded_eoq))}
            tiers = [base_price] + [dec(br["unit_price"]) for br in option.get("price_breaks", [])]
            for tier_price in tiers[1:]:
                with localcontext() as ctx:
                    ctx.prec = 32
                    tier_eoq = int((((Decimal(2) * demand * order_cost) / (tier_price * rate)).sqrt())
                                   .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                candidates.add(max(minimum, self._feasible_quantity(option, tier_eoq)))
            thresholds = [int(br["min_quantity"]) for br in option.get("price_breaks", [])]
            for threshold in thresholds:
                candidates.add(max(minimum, ceil_multiple(threshold, pack)))
                candidates.add(max(minimum, floor_multiple(max(0, threshold - 1), pack)))
            free_shipping = option.get("free_shipping_threshold")
            if free_shipping is not None:
                for tier_price in tiers:
                    q = int((dec(free_shipping) / tier_price).to_integral_value(rounding=ROUND_CEILING))
                    candidates.add(max(minimum, ceil_multiple(q, pack)))
                    candidates.add(max(minimum, floor_multiple(max(0, q - 1), pack)))
            supplier_min = dec(option.get("minimum_order_value", 0))
            for tier_price in tiers:
                min_for_value = int((supplier_min / tier_price).to_integral_value(rounding=ROUND_CEILING))
                candidates.add(max(minimum, ceil_multiple(min_for_value, pack)))
            scored = []
            for quantity in sorted(candidates):
                if quantity <= 0 or (remaining_cap is not None and quantity > remaining_cap):
                    continue
                price = self._unit_price(option, quantity)
                merchandise = price * quantity
                if merchandise < supplier_min:
                    continue
                shipping = self._shipping(option, merchandise)
                annual_cost = (
                    demand * price
                    + (demand / quantity) * (order_cost + dec(option.get("order_fee", 0)) + shipping)
                    + (Decimal(quantity) / 2) * price * rate
                )
                scored.append({
                    "quantity": quantity,
                    "unit_price": money(price),
                    "holding_cost_per_unit_per_year": money(price * rate),
                    "order_fee": money(dec(option.get("order_fee", 0))),
                    "shipping_fee": money(shipping),
                    "annual_cost": money(annual_cost),
                    "_annual_cost": annual_cost,
                })
            best = min(scored, key=lambda row: (row["_annual_cost"], row["quantity"])) if scored else None
            for row in scored:
                row.pop("_annual_cost", None)
            supplier_results.append({
                "supplier_id": option["supplier_id"],
                "raw_eoq": str(raw_eoq),
                "eoq": rounded_eoq,
                "holding_cost_per_unit_per_year": money(holding),
                "selected_quantity": best["quantity"] if best else None,
                "selected_candidate": best,
                "candidates": scored,
            })
        return {"sku": sku, "annual_demand": str(demand), "ordering_cost": money(order_cost),
                "holding_rate": str(rate), "zero_demand": False, "suppliers": supplier_results}

    def reorder_point(
        self,
        sku: str,
        lead_days_override: int | None = None,
        exclude_sale_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Compute daily demand × lead time + safety stock; override is analysis-only."""
        demand = self.estimate_demand(sku, exclude_sale_ids=exclude_sale_ids)
        product = next(row for row in self.list_inventory() if row["sku"] == sku)
        snapshot = self._snapshot(sku)
        context = self._context(snapshot)
        options = self.get_supplier_options(sku)
        default_option = min(options, key=lambda option: self._effective_lead(sku, option, context)[0])
        default_lead, default_source = self._effective_lead(sku, default_option, context)
        lead_days = int(lead_days_override if lead_days_override is not None else default_lead)
        if lead_days < 0:
            raise ValueError("lead_days_override must be nonnegative")
        daily = dec(demand["average_daily_demand"])
        safety = Decimal(int(product["safety_stock"]))
        point = daily * lead_days + safety
        on_hand = int(product["on_hand"])
        as_of = as_date(context["simulated_date"])
        lead_horizon = as_of + timedelta(days=lead_days)
        receipts_in_horizon = sum(
            int(receipt["quantity"])
            for receipt in snapshot.get("scheduled_receipts", [])
            if receipt.get("sku") == sku and as_date(receipt["expected_date"]) <= lead_horizon
        )
        position = on_hand + receipts_in_horizon
        projection = self._stockout_from_snapshot(sku, daily, snapshot)
        stockout_before_replenishment = (
            projection.get("stockout_date") is not None
            and as_date(projection["stockout_date"]) <= lead_horizon
        )
        return {"sku": sku, "daily_demand": str(daily), "lead_days": lead_days,
                "lead_time_source": "analysis_override" if lead_days_override is not None else default_source,
                "safety_stock": str(safety), "reorder_point": str(point),
                "on_hand": on_hand, "on_order": int(product.get("on_order", 0)),
                "receipts_within_lead_time": receipts_in_horizon,
                "inventory_position": position,
                "stockout_before_replenishment": stockout_before_replenishment,
                "reorder_needed": stockout_before_replenishment or Decimal(position) <= point}

    def _stockout_from_snapshot(
        self, sku: str, daily_demand: Decimal, snapshot: Mapping[str, Any]
    ) -> dict[str, Any]:
        context = self._context(snapshot)
        product = self._product_map(context).get(sku)
        if product is None:
            raise ValueError(f"SKU {sku!r} is not active in the current scenario")
        positions = self._positions(snapshot)
        position = positions.get(sku, {})
        on_hand = int(position.get("on_hand", product.get("on_hand", 0)))
        on_order = int(position.get("on_order", 0))
        as_of = as_date(context["simulated_date"])
        if daily_demand <= 0:
            return {"sku": sku, "zero_demand": True, "stockout_date": None, "days_to_stockout": None,
                    "on_hand": on_hand, "on_order": on_order, "inventory_position": on_hand + on_order,
                    "projection_days": 366, "inevitable_delivery_gap": False}
        receipts: dict[date, int] = defaultdict(int)
        for receipt in snapshot.get("scheduled_receipts", []):
            if receipt.get("sku") == sku:
                due = as_date(receipt["expected_date"])
                receipts[max(due, as_of)] += int(receipt["quantity"])
        balance = Decimal(on_hand)
        stockout_date: date | None = None
        gap_at_stockout = ZERO
        for offset in range(366):
            current = as_of + timedelta(days=offset)
            balance += Decimal(receipts.get(current, 0))  # Arrivals are available at start of due date.
            if balance <= 0:
                stockout_date = current
                gap_at_stockout = daily_demand
                break
            balance -= daily_demand
            if balance < 0:
                stockout_date = current
                gap_at_stockout = -balance
                break
        days_to = (stockout_date - as_of).days if stockout_date else None
        return {"sku": sku, "zero_demand": False, "stockout_date": stockout_date.isoformat() if stockout_date else None,
                "days_to_stockout": days_to, "on_hand": on_hand, "on_order": on_order,
                "inventory_position": on_hand + on_order, "projection_days": 366,
                "gap_units_on_stockout_day": str(gap_at_stockout),
                "scheduled_receipts": sorted(
                    [{"expected_date": day.isoformat(), "quantity": qty} for day, qty in receipts.items()],
                    key=lambda row: row["expected_date"]),
                "inevitable_delivery_gap": False}

    def _deadline_shortfall_units(
        self,
        sku: str,
        daily_demand: Decimal,
        snapshot: Mapping[str, Any],
        safety_stock: int,
        additional_receipt: tuple[date, int] | None = None,
    ) -> Decimal:
        """Project receipts on their dates and return unmet sales plus the safety-stock gap."""
        context = self._context(snapshot)
        start = as_date(context["simulated_date"])
        deadline = as_date(context["deadline"])
        if start > deadline or daily_demand <= 0:
            return ZERO
        position = self._positions(snapshot).get(sku, {})
        product = self._product_map(context).get(sku, {})
        balance = Decimal(int(position.get("on_hand", product.get("on_hand", 0))))
        receipts: dict[date, int] = defaultdict(int)
        for receipt in snapshot.get("scheduled_receipts", []):
            if receipt.get("sku") == sku:
                receipts[as_date(receipt["expected_date"])] += int(receipt["quantity"])
        if additional_receipt is not None and additional_receipt[0] <= deadline:
            receipts[additional_receipt[0]] += additional_receipt[1]
        unmet = ZERO
        for offset in range((deadline - start).days + 1):
            current = start + timedelta(days=offset)
            balance += Decimal(receipts.get(current, 0))
            if current < deadline:
                sold = min(balance, daily_demand)
                unmet += daily_demand - sold
                balance -= sold
        return unmet + max(ZERO, Decimal(safety_stock) - balance)

    def predict_stockout(
        self, sku: str, exclude_sale_ids: Sequence[str] = ()
    ) -> dict[str, Any]:
        """Project stock for 366 days, applying sent receipts at the start of due dates."""
        daily = dec(self.estimate_demand(sku, exclude_sale_ids=exclude_sale_ids)["average_daily_demand"])
        return self._stockout_from_snapshot(sku, daily, self._snapshot(sku))

    @staticmethod
    def _price_from_context(option: Mapping[str, Any], quantity: int) -> Decimal:
        price = dec(option["unit_price"])
        for br in sorted(option.get("price_breaks", []),
                         key=lambda row: int(row.get("quantity", row.get("min_quantity")))):
            threshold = int(br.get("quantity", br.get("min_quantity")))
            if quantity >= threshold:
                price = dec(br["unit_price"])
        return price

    def _basket_cost(self, lines: Sequence[Mapping[str, Any]], snapshot: Mapping[str, Any]) -> dict[str, Any]:
        context = self._context(snapshot)
        active = self._product_map(context)
        terms = self._terms(snapshot)
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        seen: set[tuple[str, str]] = set()
        for raw_line in lines:
            line = self._line_mapping(raw_line)
            sku, supplier_id = str(line["sku"]), str(line["supplier_id"])
            quantity = line["quantity"]
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                raise ValueError("Quantity must be a positive integer")
            key = (supplier_id, sku)
            if key in seen:
                raise ValueError("Duplicate SKU lines for one supplier are not allowed")
            seen.add(key)
            product = active.get(sku)
            if product is None:
                raise ValueError(f"SKU {sku!r} is not active in the current scenario")
            option = next((dict(o) for o in product.get("suppliers", []) if o["supplier_id"] == supplier_id), None)
            if option is None:
                raise ValueError(f"Supplier {supplier_id!r} does not offer active SKU {sku!r}")
            pack, moq = int(option["pack_size"]), int(option["moq"])
            if quantity < moq or quantity % pack:
                raise ValueError("Quantity violates supplier MOQ or pack size")
            price = self._price_from_context(option, quantity)
            grouped[supplier_id].append({"sku": sku, "quantity": quantity, "unit_price": price,
                                         "line_total": price * quantity,
                                         "option": {**option, **terms.get(supplier_id, {})}})
        supplier_costs = []
        for supplier_id, supplier_lines in sorted(grouped.items()):
            term = supplier_lines[0]["option"]
            merchandise = sum((line["line_total"] for line in supplier_lines), ZERO)
            minimum = dec(term.get("minimum_order_value", 0))
            if merchandise < minimum:
                raise ValueError(f"Supplier {supplier_id!r} minimum order value not met")
            order_fee = dec(term.get("order_fee", 0))
            shipping = self._shipping(term, merchandise)
            supplier_costs.append({"supplier_id": supplier_id,
                                   "lines": [{"sku": line["sku"], "quantity": line["quantity"],
                                              "unit_price": money(line["unit_price"]), "line_total": money(line["line_total"])}
                                             for line in supplier_lines],
                                   "merchandise_total": money(merchandise), "order_fee": money(order_fee),
                                   "shipping_fee": money(shipping), "total": money(merchandise + order_fee + shipping)})
        total = sum((dec(row["total"]) for row in supplier_costs), ZERO)
        return {"supplier_orders": supplier_costs, "merchandise_total": money(sum(
            (dec(row["merchandise_total"]) for row in supplier_costs), ZERO)), "total": money(total),
                "currency": context.get("currency", "USD")}

    def order_total_cost(self, lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """Price a delivered basket with SQL-catalog breaks and one fee set per supplier."""
        if not lines:
            raise ValueError("At least one line is required")
        return self._basket_cost(lines, self._snapshot())

    def _effective_lead(self, sku: str, option: Mapping[str, Any], context: Mapping[str, Any]) -> tuple[int, str]:
        lead = int(option["lead_days"])
        for message in reversed(context.get("supplier_messages", [])):
            reported_lead = self._message_lead(message, sku, str(option["supplier_id"]))
            if reported_lead is not None:
                return reported_lead, "untrusted supplier delay message; analysis only"
        if context.get("scenario") == "disruption" and sku == "paper" and option["supplier_id"] == "north":
            for message in context.get("supplier_messages", []):
                if message.get("subject") == "Paper lead-time change" and "from 2 days to 21 days" in str(message.get("body", "")):
                    return 21, "scenario's recorded Paper lead-time change message; analysis only"
        return lead, "supplier catalog lead time"

    @staticmethod
    def _message_lead(message: Mapping[str, Any], sku: str, supplier_id: str) -> int | None:
        """Read structured generated delays and the original disruption fixture as evidence."""
        if (message.get("message_kind") == "delay" and message.get("sku") == sku
                and message.get("supplier_id") == supplier_id):
            value = message.get("lead_days")
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        # Preserve the original fixed Exercise 1 disruption fixture, whose schema
        # predates structured message metadata. This only recognizes that exact record.
        if (sku == "paper" and supplier_id == "north"
                and message.get("subject") == "Paper lead-time change"):
            match = re.search(r"from\s+\d+\s+days\s+to\s+(\d+)\s+days", str(message.get("body", "")))
            if match:
                return int(match.group(1))
        return None

    def plan_orders(
        self,
        target_cover_days: int = 14,
        exclude_sale_ids_by_sku: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, Any]:
        """Urgency-first, explainable plan; grouped by supplier and bounded by DB budget/caps.

        This is a deterministic heuristic, not a global optimizer. Annotated sales are
        excluded only when their exact IDs are supplied and are valid for that SKU/window.
        """
        if isinstance(target_cover_days, bool) or not isinstance(target_cover_days, int) or not 1 <= target_cover_days <= 366:
            raise ValueError("target_cover_days must be an integer from 1 to 366")
        snapshot = self._snapshot()
        context = self._context(snapshot)
        products = self._product_map(context)
        positions = self._positions(snapshot)
        requested_exclusions = exclude_sale_ids_by_sku or {}
        profiles = []
        for sku, product in products.items():
            demand = self.estimate_demand(sku, 90, requested_exclusions.get(sku, ()))
            daily = dec(demand["average_daily_demand"])
            position = positions.get(sku, {})
            stockout = self._stockout_from_snapshot(sku, daily, snapshot)
            suppliers = self.get_supplier_options(sku)
            fastest_lead = min((self._effective_lead(sku, o, context)[0] for o in suppliers), default=0)
            reorder = daily * fastest_lead + Decimal(int(product.get("safety_stock", 0)))
            on_hand = int(position.get("on_hand", product.get("on_hand", 0)))
            days = stockout["days_to_stockout"]
            urgency = int(days) if days is not None else 366
            deadline_horizon = max(0, (as_date(context["deadline"]) - as_date(context["simulated_date"])).days)
            deadline = as_date(context["deadline"])
            stockout_date = as_date(stockout["stockout_date"]) if stockout.get("stockout_date") else None
            coverage_cutoff = min(deadline, stockout_date) if stockout_date else deadline
            timely_receipts = sum(
                int(receipt["quantity"])
                for receipt in snapshot.get("scheduled_receipts", [])
                if receipt.get("sku") == sku and as_date(receipt["expected_date"]) <= coverage_cutoff
            )
            # Late receipts do not erase an earlier stockout and receipts past the
            # planning deadline cannot contribute to deadline coverage.
            inventory_position = on_hand + timely_receipts
            needed = daily > 0 and (Decimal(inventory_position) <= reorder
                                    or (days is not None and days <= min(366, deadline_horizon)))
            if needed:
                profiles.append({"sku": sku, "product": product, "daily": daily, "demand": demand,
                                 "position": inventory_position, "stockout": stockout,
                                 "days_to_stockout": urgency, "suppliers": suppliers})
        profiles.sort(key=lambda row: (row["days_to_stockout"], row["sku"]))

        budget_remaining = max(ZERO, dec(context["budget"]) - dec(snapshot.get("budget_reserved", context.get("budget_reserved", 0))))
        planned: list[dict[str, Any]] = []
        skipped = []
        warnings: list[str] = []
        initial_budget = budget_remaining
        for profile in profiles:
            sku, daily = profile["sku"], profile["daily"]
            product = profile["product"]
            target_level = daily * target_cover_days + Decimal(int(product.get("safety_stock", 0)))
            desired = max(1, int((target_level - Decimal(profile["position"])).to_integral_value(rounding=ROUND_CEILING)))
            cap = product.get("cap")
            if cap is not None:
                cap_remaining = max(0, int(cap) - int(product.get("ordered_units") or 0)
                                    - sum(line["quantity"] for line in planned if line["sku"] == sku))
                desired = min(desired, cap_remaining)
            if desired <= 0:
                skipped.append({"sku": sku, "reason": "trusted cumulative SKU cap exhausted"})
                continue
            options = profile["suppliers"]
            candidates = []
            for option in options:
                supplier_id = str(option["supplier_id"])
                lead, lead_source = self._effective_lead(sku, option, context)
                pack = int(option["pack_size"])
                max_qty = floor_multiple(desired, pack)
                if max_qty < int(option["moq"]):
                    continue
                current_same_supplier = [line for line in planned if line["supplier_id"] == supplier_id]
                min_qty = ceil_multiple(int(option["moq"]), pack)
                q = max_qty
                while q >= min_qty:
                    trial = planned + [{"sku": sku, "supplier_id": supplier_id, "quantity": q}]
                    try:
                        cost = self._basket_cost(trial, snapshot)
                    except ValueError:
                        q -= pack
                        continue
                    total = dec(cost["total"])
                    if total <= initial_budget:
                        price = self._price_from_context(option, q)
                        merchandise = price * q
                        terms = self._terms(snapshot).get(supplier_id, {})
                        shipping = self._shipping({**option, **terms}, merchandise)
                        incremental = total - dec(self._basket_cost(planned, snapshot)["total"]) if planned else total
                        days_to_stockout = profile["days_to_stockout"]
                        gap_days = max(0, lead - max(0, int(days_to_stockout)))
                        candidates.append({"supplier_id": supplier_id, "quantity": q, "lead_days": lead,
                                           "lead_source": lead_source, "gap_days": gap_days,
                                           "incremental_cost": incremental, "unit_price": price,
                                           "shipping_fee": shipping, "cost": cost})
                        break
                    q -= pack
            if not candidates:
                skipped.append({"sku": sku, "reason": "no MOQ/pack/cap/budget-feasible supplier option",
                                "stockout_date": profile["stockout"].get("stockout_date")})
                continue
            chosen = min(candidates, key=lambda row: (row["gap_days"], row["incremental_cost"], row["lead_days"], row["supplier_id"]))
            planned.append({"sku": sku, "supplier_id": chosen["supplier_id"], "quantity": chosen["quantity"]})
            final_cost = self._basket_cost(planned, snapshot)
            gap_days = chosen["gap_days"]
            profile["plan"] = {"supplier_id": chosen["supplier_id"], "quantity": chosen["quantity"],
                                "unit_price": money(chosen["unit_price"]), "effective_lead_days": chosen["lead_days"],
                                "lead_evidence": chosen["lead_source"], "stockout_date_without_new_order": profile["stockout"].get("stockout_date"),
                                "delivery_gap_days": gap_days, "inevitable_delivery_gap": gap_days > 0,
                                "estimated_uncovered_units": str(daily * gap_days),
                                "budget_after_order": money(initial_budget - dec(final_cost["total"]))}
            proposed_arrival = as_date(context["simulated_date"]) + timedelta(days=chosen["lead_days"])
            uncovered = self._deadline_shortfall_units(
                sku, daily, snapshot, int(product.get("safety_stock", 0)),
                (proposed_arrival, chosen["quantity"]),
            )
            if uncovered > 0:
                warning = (f"{sku}: the proposed quantity of {chosen['quantity']} units is below the amount needed to "
                           f"cover through {context['deadline']}; an estimated {money(uncovered)} units remain uncovered, "
                           f"including any gap before a receipt arrives.")
                profile["plan"]["deadline_coverage_warning"] = warning
                warnings.append(warning)
        costs = self._basket_cost(planned, snapshot) if planned else {"supplier_orders": [], "merchandise_total": "0.00", "total": "0.00", "currency": context.get("currency", "USD")}
        return {"scenario": context["scenario"], "run_id": context["run_id"], "simulated_date": context["simulated_date"],
                "deadline": context["deadline"], "budget": money(dec(context["budget"])),
                "budget_available_before_plan": money(initial_budget), "orders": costs["supplier_orders"],
                "total": costs["total"], "plans_by_sku": [row["plan"] | {"sku": row["sku"]} for row in profiles if row.get("plan")],
                "skipped": skipped, "warnings": warnings,
                "heuristic": "Urgency-first, then delivery-gap days, incremental delivered cost, and lead time. Budget shrink respects supplier packs. This is not a global optimum."}

    def create_purchase_order(
        self, supplier_id: str, idempotency_key: str, lines: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Create a SQL-priced draft; database validates budget, caps, packs and MOQ."""
        normalized = []
        seen = set()
        if not lines:
            raise ValueError("At least one order line is required")
        for raw_line in lines:
            line = self._line_mapping(raw_line)
            sku, quantity = str(line["sku"]), line["quantity"]
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                raise ValueError("Quantity must be a positive integer")
            if sku in seen:
                raise ValueError("Duplicate SKU lines are not allowed")
            seen.add(sku)
            normalized.append({"sku": sku, "quantity": quantity})
        data = self._rpc("inventory_create_draft", {
            "p_supplier_id": supplier_id,
            "p_idempotency_key": idempotency_key,
            "p_lines": normalized,
        })
        return dict(data)

    def send_purchase_order(self, po_id: str) -> dict[str, Any]:
        """Send a validated draft through the idempotent send RPC."""
        return dict(self._rpc("inventory_send_order", {"p_po_id": po_id}))

    def cancel_order(self, po_id: str, reason: str | None = None) -> dict[str, Any]:
        """Cancel a current-run draft or sent order and release its reserved budget."""
        if not isinstance(po_id, str) or not po_id.strip():
            raise ValueError("po_id is required")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 1000):
            raise ValueError("reason must be at most 1000 characters")
        return dict(self._rpc("inventory_cancel_order", {
            "p_po_id": po_id.strip(), "p_reason": reason,
        }))

    def log_decision(self, decision: str, rationale: str, evidence: Mapping[str, Any] | None = None) -> int:
        """Store a concise decision record through its bounded database RPC."""
        value = self._rpc("inventory_log_decision", {
            "p_decision": decision, "p_rationale": rationale, "p_evidence": dict(evidence or {}),
        })
        return int(value)
