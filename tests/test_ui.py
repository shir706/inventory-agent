"""Offline tests for browser-state helpers and human-only control boundaries."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from inventory_agent.graph_app import ScriptedToolCallingModel, build_graph, new_thread_id, turn_config
from inventory_agent.tools import MODEL_TOOL_NAMES, create_model_tools
from inventory_agent.ui import initial_ui_state, normalize_chat_history, _restore_or_create_state


class FakeGraph:
    def __init__(self, messages=()):
        self.messages = list(messages)
        self.configs = []

    def get_state(self, config):
        self.configs.append(config)
        return SimpleNamespace(values={"messages": self.messages})


class InventoryUITests(unittest.TestCase):
    def test_thread_ids_are_unique_and_config_is_saver_compatible(self):
        first, second = new_thread_id("budget"), new_thread_id("budget")
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("inventory:budget:"))
        self.assertEqual(turn_config(first), {"configurable": {"thread_id": first}, "recursion_limit": 30})

    def test_browser_state_restores_messages_from_postgres_thread(self):
        messages = [SimpleNamespace(type="human", content="status?"),
                    SimpleNamespace(type="ai", content="All good.")]
        graph = FakeGraph(messages)
        state = _restore_or_create_state(graph, {"scenario": "budget", "thread_id": "existing-thread"}, "budget")
        self.assertEqual(graph.configs, [turn_config("existing-thread")])
        self.assertEqual(state["thread_id"], "existing-thread")
        self.assertEqual(state["messages"], [{"role": "user", "content": "status?"},
                                               {"role": "assistant", "content": "All good."}])

    def test_bad_state_gets_a_fresh_thread_and_valid_scenario(self):
        state = initial_ui_state("injection")
        self.assertEqual(state["scenario"], "injection")
        self.assertTrue(state["thread_id"].startswith("inventory:injection:"))
        with self.assertRaises(ValueError):
            initial_ui_state("unknown")

    def test_reset_and_clock_controls_are_not_model_tools(self):
        self.assertEqual(len(MODEL_TOOL_NAMES), 14)
        self.assertIn("cancel_order", MODEL_TOOL_NAMES)
        for name in ("reset_scenario", "advance_clock", "receive_due", "inventory_reset_demo",
                     "inventory_advance_clock", "inventory_receive_due", "inventory_set_message_seed"):
            self.assertNotIn(name, MODEL_TOOL_NAMES)

    def test_chat_history_skips_system_messages_and_formats_tool_results(self):
        rows = normalize_chat_history([
            SimpleNamespace(type="system", content="hidden"),
            SimpleNamespace(type="tool", name="list_inventory", content="2 items"),
        ])
        self.assertEqual(rows, [{"role": "assistant", "content": "Tool result (list_inventory): 2 items"}])

    def test_graph_receives_only_the_fourteen_approved_tools(self):
        class Service:
            def __getattr__(self, name):
                return lambda **kwargs: {}

        tools = create_model_tools(Service())
        _, graph_tools = build_graph(Service(), ScriptedToolCallingModel())
        self.assertEqual(tuple(tool.name for tool in tools), MODEL_TOOL_NAMES)
        self.assertEqual(tuple(tool.name for tool in graph_tools), MODEL_TOOL_NAMES)


if __name__ == "__main__":
    unittest.main()
