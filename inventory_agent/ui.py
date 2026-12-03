"""Human-operated Gradio interface for the persistent inventory agent."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from .client import _read_secret, create_inventory_service
from .graph_app import new_thread_id, open_agent, turn_config
from .notebook_utils import SCENARIOS, advance_clock, reset_scenario
from .postgres_checkpoint import close_checkpoint_pool, connect_checkpoint_store

ORDER_QUERY = """
    SELECT po.po_id, po.supplier_id, po.status, po.total, po.expected_date,
           coalesce(jsonb_agg(jsonb_build_object('sku', l.sku, 'quantity', l.quantity,
               'unit_price', l.unit_price, 'line_total', l.line_total)
               ORDER BY l.sku) FILTER (WHERE l.po_id IS NOT NULL), '[]'::jsonb) AS lines
    FROM inventory.purchase_orders po
    LEFT JOIN inventory.po_lines l ON l.po_id=po.po_id
    WHERE po.run_id=(SELECT run_id FROM inventory.demo_state WHERE singleton)
    GROUP BY po.po_id ORDER BY po.created_at, po.po_id
"""


def initial_ui_state(scenario: str = "disruption", thread_id: str | None = None) -> dict[str, Any]:
    """Build safe browser state; browser storage keeps the thread ID across reloads."""
    if scenario not in SCENARIOS:
        raise ValueError("Unknown inventory scenario")
    return {"scenario": scenario, "thread_id": thread_id or new_thread_id(scenario), "messages": []}


def normalize_chat_history(messages: Any) -> list[dict[str, str]]:
    """Convert LangChain messages (including tool events) to displayable chat rows."""
    history: list[dict[str, str]] = []
    for message in messages or []:
        kind = getattr(message, "type", "")
        content = getattr(message, "content", "")
        if isinstance(content, list):
            content = "\n".join(str(part.get("text", part)) if isinstance(part, dict) else str(part)
                                for part in content)
        if not str(content).strip():
            continue
        if kind == "human":
            role = "user"
        elif kind == "ai":
            role = "assistant"
        elif kind == "tool":
            role, content = "assistant", f"Tool result ({getattr(message, 'name', 'tool')}): {content}"
        else:
            continue
        history.append({"role": role, "content": str(content)})
    return history


def format_status(service: Any, checkpoint_pool: Any) -> tuple[str, dict[str, Any]]:
    """Read live simulated date/budget and current-run orders using fixed SQL only."""
    rows = service.list_inventory()
    if not rows:
        raise RuntimeError("The active scenario has no inventory rows")
    first = rows[0]
    budget = max((Decimal(str(row.get("budget") or 0)) for row in rows), default=Decimal("0"))
    reserved = max((Decimal(str(row.get("budget_reserved") or 0)) for row in rows), default=Decimal("0"))
    with checkpoint_pool.connection() as conn:
        cursor = conn.execute(ORDER_QUERY)
        fields = [column.name for column in cursor.description]
        orders = [dict(zip(fields, row)) for row in cursor.fetchall()]
    snapshot = {"scenario": first.get("scenario"), "simulated_date": first.get("simulated_date"),
                "budget": f"{budget:.2f}", "reserved": f"{reserved:.2f}", "remaining": f"{max(Decimal('0'), budget-reserved):.2f}",
                "orders": orders}
    order_text = "\n".join(
        f"- **{order['po_id']}** · {order['supplier_id']} · {order['status']} · ${order['total']} · due {order.get('expected_date') or '—'}\n"
        + ("  - " + "\n  - ".join(f"{line['sku']}: {line['quantity']} @ ${line['unit_price']} (line ${line['line_total']})" for line in order["lines"])
           if order["lines"] else "  - No lines")
        for order in orders
    ) or "No purchase orders in this run."
    panel = (f"**Scenario:** {snapshot['scenario']}  \n**Simulated date:** {snapshot['simulated_date']}  \n"
             f"**Remaining budget:** ${snapshot['remaining']} of ${snapshot['budget']}  \n"
             f"**Reserved:** ${snapshot['reserved']}  \n\n### Current run purchase orders\n{order_text}")
    return panel, snapshot


def _restore_or_create_state(graph: Any, state: dict[str, Any] | None, scenario: str) -> dict[str, Any]:
    if state and state.get("scenario") == scenario and state.get("thread_id"):
        config = turn_config(state["thread_id"])
        saved = graph.get_state(config).values.get("messages", [])
        history = normalize_chat_history(saved)
        return {"scenario": scenario, "thread_id": state["thread_id"], "messages": history}
    return initial_ui_state(scenario)


def create_app(*, service: Any = None, graph: Any = None, checkpoint_pool: Any = None):
    """Create the Gradio app; credentials are read only from env/Colab Secrets."""
    try:
        import gradio as gr
    except ImportError as exc:
        raise RuntimeError("Install Gradio with `pip install -r requirements.txt` to launch the UI") from exc

    if service is None:
        service = create_inventory_service()
    if graph is None:
        from langchain_openai import ChatOpenAI
        from langgraph.checkpoint.postgres import PostgresSaver

        api_key = _read_secret("OPENAI_API_KEY")
        model_name = _read_secret("OPENAI_MODEL")
        db_uri = _read_secret("SUPABASE_DB_URI")
        if not api_key or not model_name or not db_uri:
            raise RuntimeError("Set OPENAI_API_KEY, OPENAI_MODEL, and SUPABASE_DB_URI in environment variables or Colab Secrets.")
        checkpoint_pool, _ = connect_checkpoint_store(db_uri)
        graph, tools = open_agent(service, ChatOpenAI(model=model_name, api_key=api_key, timeout=45, max_retries=2),
                                  PostgresSaver(checkpoint_pool))
        if len(tools) != 13:
            close_checkpoint_pool(checkpoint_pool)
            raise RuntimeError("Expected the approved 13 model-facing tools")
    elif checkpoint_pool is None:
        raise ValueError("Pass checkpoint_pool when injecting a prebuilt graph")

    def status():
        return format_status(service, checkpoint_pool)[0]

    def choose_scenario(scenario: str, state: dict[str, Any] | None):
        if scenario not in SCENARIOS:
            raise ValueError("Choose one of the five configured scenarios")
        reset_scenario(service, scenario)
        new_state = initial_ui_state(scenario)
        return [], new_state, f"Started a fresh {scenario} run. Thread: `{new_state['thread_id']}`", status()

    def send_message(text: str, state: dict[str, Any] | None):
        if not text or not text.strip():
            return (state or initial_ui_state()).get("messages", []), state, "Enter a message to chat.", status()
        try:
            state = _restore_or_create_state(graph, state, (state or {}).get("scenario", "disruption"))
            result = graph.invoke({"messages": [{"role": "user", "content": text.strip()}]},
                                 config=turn_config(state["thread_id"]))
            history = normalize_chat_history(result.get("messages", []))
            state["messages"] = history
            return history, state, f"Active thread: `{state['thread_id']}`", status()
        except Exception:
            # Keep provider/database diagnostics and secrets out of the browser.
            return state.get("messages", []), state, "The agent turn failed. Inspect current orders before retrying a write.", status()

    def clock_forward(days: int):
        old_date = str(service.list_inventory()[0]["simulated_date"])
        advanced = advance_clock(service, int(days))
        new_date = str(advanced.get("simulated_date", "the new simulated date"))
        generated = [
            message for message in service.get_supplier_messages()
            if message.get("generated") and old_date <= str(message.get("received_on", "")) < new_date
        ]
        report = (f"Advanced from {old_date} to {new_date}; "
                f"received {advanced.get('received_count', 0)} due order(s), "
                f"sold {advanced.get('units_sold', 0)} units, "
                f"recorded {advanced.get('unmet_units', 0)} unmet units, "
                f"generated {len(generated)} supplier message(s).")
        if generated:
            report += "\n" + "\n".join(
                f"{m.get('received_on')} | {m.get('supplier')} | UNTRUSTED {m.get('message_kind')}: "
                f"{m.get('subject')} — {m.get('body')}"
                for m in generated
            )
        return report, status()

    if not hasattr(gr, "BrowserState"):
        raise RuntimeError("This app requires Gradio BrowserState for reload-safe conversation IDs")
    browser_state = gr.BrowserState(value=None, storage_key="inventory-agent-browser-v1")
    with gr.Blocks(title="Inventory Agent") as app:
        gr.Markdown("# Inventory Agent\nManager workspace for the simulated inventory agent.")
        with gr.Row():
            with gr.Column(scale=2):
                scenario = gr.Dropdown(choices=sorted(SCENARIOS), value="disruption", label="Scenario")
                reset_button = gr.Button("Reset scenario and start a fresh chat", variant="stop")
                chat = gr.Chatbot(type="messages", label="Conversation", height=480)
                prompt = gr.Textbox(label="Message", placeholder="Ask the inventory agent…", lines=2)
                send = gr.Button("Send", variant="primary")
                thread_note = gr.Markdown("A new conversation ID will be created for this browser.")
            with gr.Column(scale=1):
                status_panel = gr.Markdown(status())
                gr.Markdown("### Human clock control")
                days = gr.Slider(1, 30, value=1, step=1, label="Advance simulated days")
                advance_button = gr.Button("Advance clock and receive due orders")
                control_note = gr.Textbox(label="Clock update and supplier messages", interactive=False, lines=8)
        reset_button.click(choose_scenario, [scenario, browser_state], [chat, browser_state, thread_note, status_panel])
        send.click(send_message, [prompt, browser_state], [chat, browser_state, thread_note, status_panel]).then(lambda: "", outputs=prompt)
        prompt.submit(send_message, [prompt, browser_state], [chat, browser_state, thread_note, status_panel]).then(lambda: "", outputs=prompt)
        advance_button.click(clock_forward, [days], [control_note, status_panel])
        def load_browser_state(state, selected):
            saved_scenario = state.get("scenario") if state and state.get("scenario") in SCENARIOS else selected
            restored = _restore_or_create_state(graph, state, saved_scenario)
            return restored, gr.update(value=restored["scenario"]), restored["messages"], status()

        app.load(load_browser_state, [browser_state, scenario], [browser_state, scenario, chat, status_panel])
    return app


def main() -> None:
    app = create_app()
    app.launch()


if __name__ == "__main__":
    main()
