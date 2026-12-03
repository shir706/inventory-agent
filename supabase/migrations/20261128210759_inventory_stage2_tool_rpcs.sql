-- Narrow read/write RPCs required by the deterministic Python tools in stage 2.
CREATE FUNCTION public.inventory_get_sales_history(p_sku text,p_start_date date,p_end_date date)
RETURNS TABLE(sale_id text,sku text,sale_date date,units integer,annotation text)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
DECLARE current_scenario text;
BEGIN
  IF p_sku IS NULL OR p_start_date IS NULL OR p_end_date IS NULL OR p_start_date>p_end_date
     OR p_end_date-p_start_date>365 THEN RAISE EXCEPTION 'invalid SKU or date window (maximum 366 days)'; END IF;
  SELECT scenario INTO STRICT current_scenario FROM demo_state WHERE singleton;
  IF NOT EXISTS(SELECT 1 FROM scenario_skus WHERE scenario=current_scenario AND scenario_skus.sku=p_sku) THEN
    RAISE EXCEPTION 'SKU is inactive for scenario';
  END IF;
  RETURN QUERY SELECT h.sku||':'||to_char(h.sale_date,'YYYY-MM-DD'),h.sku,h.sale_date,h.units,h.annotation
    FROM sales_history h WHERE h.sku=p_sku AND h.sale_date BETWEEN p_start_date AND p_end_date ORDER BY h.sale_date;
END $$;

CREATE FUNCTION public.inventory_get_supply_data(p_sku text DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
DECLARE s demo_state%ROWTYPE; result jsonb;
BEGIN
  SELECT * INTO STRICT s FROM demo_state WHERE singleton;
  IF p_sku IS NOT NULL AND NOT EXISTS(SELECT 1 FROM scenario_skus WHERE scenario=s.scenario AND sku=p_sku) THEN
    RAISE EXCEPTION 'SKU is inactive for scenario';
  END IF;
  SELECT jsonb_build_object(
    'context',public.inventory_get_context(),
    'supplier_terms',(SELECT coalesce(jsonb_agg(jsonb_build_object('supplier_id',su.supplier_id,'name',su.name,
      'order_fee',su.order_fee,'shipping_fee',su.shipping_fee,'free_shipping_threshold',su.free_shipping_threshold,
      'minimum_order_value',su.minimum_order_value,'currency',su.currency) ORDER BY su.supplier_id),'[]'::jsonb) FROM suppliers su),
    'stock_positions',(SELECT coalesce(jsonb_agg(jsonb_build_object('sku',sp.sku,'on_hand',sp.on_hand,
      'safety_stock',sp.safety_stock,'on_order',sp.on_order) ORDER BY sp.sku),'[]'::jsonb)
      FROM stock_position sp JOIN scenario_skus x ON x.sku=sp.sku AND x.scenario=s.scenario
      WHERE p_sku IS NULL OR sp.sku=p_sku),
    'scheduled_receipts',(SELECT coalesce(jsonb_agg(jsonb_build_object('sku',l.sku,'quantity',l.quantity,
      'expected_date',po.expected_date,'po_id',po.po_id) ORDER BY po.expected_date,po.po_id),'[]'::jsonb)
      FROM purchase_orders po JOIN po_lines l USING(po_id) WHERE po.run_id=s.run_id AND po.status='sent'
      AND po.expected_date IS NOT NULL AND (p_sku IS NULL OR l.sku=p_sku)),
    'budget_reserved',(SELECT coalesce(sum(total),0) FROM purchase_orders WHERE run_id=s.run_id)
  ) INTO result;
  RETURN result;
END $$;

CREATE FUNCTION public.inventory_log_decision(p_decision text,p_rationale text,p_evidence jsonb DEFAULT '{}'::jsonb)
RETURNS bigint LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
DECLARE s demo_state%ROWTYPE; new_id bigint;
BEGIN
  IF p_decision IS NULL OR length(p_decision) NOT BETWEEN 1 AND 80 OR p_rationale IS NULL
     OR length(p_rationale) NOT BETWEEN 1 AND 2000 OR p_evidence IS NULL
     OR jsonb_typeof(p_evidence)<>'object' OR pg_column_size(p_evidence)>32768 THEN
    RAISE EXCEPTION 'invalid decision payload';
  END IF;
  SELECT * INTO STRICT s FROM demo_state WHERE singleton FOR UPDATE;
  INSERT INTO agent_decisions(run_id,scenario,decided_at,decision,rationale,evidence)
  VALUES(s.run_id,s.scenario,s.simulated_date,p_decision,p_rationale,p_evidence) RETURNING decision_id INTO new_id;
  RETURN new_id;
END $$;

REVOKE ALL ON FUNCTION public.inventory_get_sales_history(text,date,date) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.inventory_get_supply_data(text) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.inventory_log_decision(text,text,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.inventory_get_sales_history(text,date,date) TO service_role;
GRANT EXECUTE ON FUNCTION public.inventory_get_supply_data(text) TO service_role;
GRANT EXECUTE ON FUNCTION public.inventory_log_decision(text,text,jsonb) TO service_role;
