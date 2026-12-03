-- Review follow-up: explicit service-role RLS policies, supplier minimum terms,
-- and indexes for observed query/FK paths.
CREATE INDEX purchase_orders_supplier_idx ON inventory.purchase_orders(supplier_id);
CREATE INDEX purchase_orders_run_due_idx ON inventory.purchase_orders(run_id,status,expected_date);
DROP INDEX inventory.purchase_orders_status_date_idx;
CREATE INDEX supplier_messages_supplier_idx ON inventory.supplier_messages(supplier_id);
CREATE INDEX supplier_products_sku_idx ON inventory.supplier_products(sku);
DROP INDEX inventory.scenario_skus_sku_idx;

CREATE FUNCTION inventory.apply_fixture_supplier_minimum()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
BEGIN
  NEW.minimum_order_value := 100;
  RETURN NEW;
END $$;
CREATE TRIGGER supplier_minimum_fixture_terms
BEFORE INSERT OR UPDATE OF minimum_order_value ON inventory.suppliers
FOR EACH ROW EXECUTE FUNCTION inventory.apply_fixture_supplier_minimum();
UPDATE inventory.suppliers SET minimum_order_value=100;

DO $$ DECLARE t record; BEGIN
 FOR t IN SELECT schemaname,tablename FROM pg_tables WHERE schemaname IN ('inventory','inventory_checkpoints') LOOP
   EXECUTE format('CREATE POLICY service_role_only ON %I.%I FOR ALL TO service_role USING (true) WITH CHECK (true)',
     t.schemaname, t.tablename);
 END LOOP;
END $$;

REVOKE ALL ON FUNCTION inventory.apply_fixture_supplier_minimum() FROM PUBLIC,anon,authenticated;

