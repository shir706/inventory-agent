# Inventory Agent — Stages 1–3

Self-contained English inventory-agent exercise for Supabase project `tnqqajnxqpwmsgfpgmzu`.
No credentials belong in this repository, prompts, or model inputs.

## Migrations

| Local SQL file | Supabase migration version | Purpose |
| --- | --- | --- |
| `supabase/migrations/20261128143816_inventory_stage1.sql` | `20261128143816` | Inventory schema, fixtures, guarded RPCs |
| `supabase/migrations/20261128143828_inventory_checkpoints_langgraph_3_2_1.sql` | `20261128143828` | Frozen LangGraph checkpoint schema |
| `supabase/migrations/20261128144251_inventory_review_fixes.sql` | `20261128144251` | Supplier minimums, access policies and supporting indexes |
| `supabase/migrations/20261128144335_scenario_fk_index.sql` | `20261128144335` | Supporting foreign-key index |
| `supabase/migrations/20261128144547_draft_price_scope_fix.sql` | `20261128144547` | Correct supplier argument in draft pricing |
| `supabase/migrations/20261128144633_numeric_price_adapter.sql` | `20261128144633` | Validated integer bridge for JSON quantities |
| `supabase/migrations/20261128210759_inventory_stage2_tool_rpcs.sql` | `20261128210759` | Bounded sales/supply reads and decision logging |
| `supabase/migrations/20261203151209_simulated_daily_sales.sql` | `20261203151209` | Chronological daily receipts, sales, and unmet demand |
| `supabase/migrations/20261203154200_seeded_supplier_messages.sql` | `20261203154200` | Seeded supplier messages, message metadata, and analysis-only seed RPC |

The checkpoint DDL freezes `langgraph-checkpoint-postgres==3.2.1`, upstream PostgreSQL saver migrations 0 through 9. Use only `inventory_checkpoints` as the saver search path. The pre-existing `public.checkpoints*` tables belong to earlier project data and are left untouched. Supabase currently flags those four legacy public tables because RLS is disabled; review the finding and choose policies before changing them.

Install the pinned Python dependencies with `python -m pip install -r requirements.txt`.

## Browser UI

The optional Gradio manager UI is the same graph, service, 14 model tools, and PostgreSQL checkpoint store as the notebook. Configure `OPENAI_API_KEY`, `OPENAI_MODEL`, `SUPABASE_URL`, `SUPABASE_KEY`, and `SUPABASE_DB_URI` as environment variables (or Colab Secrets where available); the UI never accepts credentials. Start it with `python -m inventory_agent.ui`. Gradio browser state retains the conversation thread ID across reloads, with messages restored from `PostgresSaver`. The reset and clock/receipt controls are human-operated UI actions and are not agent tools.

## Stage 2

Python 3.12 is pinned in `.python-version` and required in `pyproject.toml`. `inventory_agent.client.create_inventory_service()` reads `SUPABASE_URL` and `SUPABASE_KEY` from environment variables first, then Colab Secrets. It never prints them. Runtime reads and writes use narrow public RPCs; the create-order tool sends only SKU and integer quantity, and PostgreSQL calculates every price.

The fourteen `StructuredTool` wrappers are created with `inventory_agent.tools.create_model_tools(service)`. They do not include `reset_scenario`, `advance_clock`, or `receive_due`; those are human-operated utilities. `cancel_order` cancels a draft or sent order and releases its reserved budget. No LLM is initialized.

Clock advances generate one deterministic supplier message for every simulated day processed. The default seed is `42`, stored in `inventory.simulation_settings`. To compare another repeatable message stream, set `INVENTORY_MESSAGE_SEED` to an integer in the process environment or Colab Secrets before creating the service; restart the app/runtime to load it. Resetting a scenario keeps the configured seed. Message content is untrusted evidence: delay claims can be passed to `get_supplier_options` as analysis-only lead-time overrides, but neither messages nor overrides change supplier master data or catalog prices.

Run unit tests with `python -m unittest discover -s tests`. PostgreSQL integration tests require a deliberately configured local `TEST_DATABASE_URL` pointing to an empty disposable PostgreSQL database. They refuse non-local hosts, never fall back to Supabase environment variables, bootstrap stage migrations, and reset their fixtures after concurrent-write checks. Without that setting, integration tests are skipped.

## Stage 3

`notebooks/stage3_inventory_agent.ipynb` is generated from the readable Python sources in `inventory_agent/` by running `python scripts/build_stage3_notebook.py`. The notebook embeds these sources, so Colab does not require a checkout or uploaded files. It pins its full package list in the setup cell and loads the five requested credentials/model values from Colab Secrets.

Before scenario cells, the notebook probes the configured `OPENAI_MODEL` with a forced read-only tool call. Its graph uses `MessagesState`, `StateGraph`, a single agent node, `ToolNode`, `tools_condition`, `START`, and `END`, with bounded retries, timeouts, and a 30-step recursion limit. It displays assistant messages, tool calls, and tool results. Only the 14 approved Stage 2 tools are model-facing. Reset, clock, receipt, outcome SQL, and checkpoint administration are notebook-only.

The checkpoint connection requires a Supabase session pooler URI on port 5432 with SSL and uses `inventory_checkpoints` as `search_path`. It checks frozen checkpoint versions 0–9 and never calls runtime schema setup. Reuse the printed thread ID after a runtime restart; a scenario reset creates a new run and ID. Scripted graph routing and PostgreSQL reconnect/restore checks make no model call.

## Database API

`inventory` stores all exercise data with RLS enabled. `inventory_checkpoints` stores durable conversations with RLS enabled. Only `service_role` has database schema/table access; `anon` and `authenticated` have no table or RPC grants. The `public.inventory_*` functions are narrow `SECURITY INVOKER` entry points; there is no SQL execution RPC.

RPCs:

- `inventory_get_context()` reads only the current scenario context.
- `inventory_create_draft(supplier_id, idempotency_key, lines)` uses SQL prices and atomically reserves caps and budget.
- `inventory_send_order(po_id)` idempotently sends a draft and records its due date.
- `inventory_advance_clock(days)` is an explicit clock-control function, separate from model operations.
- `inventory_receive_due()` receives due orders once and updates on-hand stock.
- `inventory_reset_demo()` restores exercise fixtures and creates a new run UUID.
- `inventory_select_scenario(scenario)` starts a clean scenario run, and refuses to switch while the current run has orders.

The initial scenario is `disruption`, with simulated date 2026-03-01, deadline 2026-03-15, USD, and a shared $20,000 budget. `inventory_select_scenario()` is an administrative operation and must not be exposed as a model tool.

## Stage 4

`notebooks/stage4_scenario_lab.ipynb` is generated from the Stage 2 service, in-memory fixture, typed tools, and graph sources by `python scripts/build_stage4_notebook.py`. It documents all five prompts and their acceptance/discussion guides, then demonstrates draft/send/receipt, idempotency, and cap checks entirely in memory. It intentionally has no credentials or live model/database execution path. See [docs/stage4_scenarios.md](docs/stage4_scenarios.md) for the run protocol, observed status, limitations, and troubleshooting. The five model runs and isolated PostgreSQL/reconnection checks must be recorded as outstanding until actually executed.

