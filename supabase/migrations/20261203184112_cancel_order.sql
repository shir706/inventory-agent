-- Add an auditable cancellation lifecycle and release its reserved budget.
ALTER TABLE inventory.purchase_orders ADD COLUMN cancelled_at timestamptz;
ALTER TABLE inventory.purchase_orders ADD COLUMN cancellation_reason text;
DO $$
DECLARE constraint_row record;
BEGIN
  FOR constraint_row IN SELECT conname FROM pg_constraint
    WHERE conrelid='inventory.purchase_orders'::regclass AND contype='c'
      AND (pg_get_constraintdef(oid) ILIKE '%status%' OR pg_get_constraintdef(oid) ILIKE '%sent_at%')
  LOOP EXECUTE format('ALTER TABLE inventory.purchase_orders DROP CONSTRAINT %I',constraint_row.conname); END LOOP;
END $$;
ALTER TABLE inventory.purchase_orders
  ADD CONSTRAINT purchase_orders_status_check CHECK(status IN ('draft','sent','received','cancelled')),
  ADD CONSTRAINT purchase_orders_lifecycle_check CHECK(
    (status='draft' AND sent_at IS NULL AND received_at IS NULL AND cancelled_at IS NULL) OR
    (status='sent' AND sent_at IS NOT NULL AND received_at IS NULL AND cancelled_at IS NULL) OR
    (status='received' AND sent_at IS NOT NULL AND received_at IS NOT NULL AND cancelled_at IS NULL) OR
    (status='cancelled' AND received_at IS NULL AND cancelled_at IS NOT NULL)),
  ADD CONSTRAINT purchase_orders_cancellation_reason_length CHECK(cancellation_reason IS NULL OR length(cancellation_reason)<=1000);
CREATE OR REPLACE FUNCTION public.inventory_cancel_order(p_po_id uuid,p_reason text DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
DECLARE s demo_state%ROWTYPE; po purchase_orders%ROWTYPE; previous text; released numeric; remaining numeric; cleaned_reason text;
BEGIN
  IF p_po_id IS NULL THEN RAISE EXCEPTION 'purchase order ID is required'; END IF;
  IF p_reason IS NOT NULL AND length(p_reason)>1000 THEN RAISE EXCEPTION 'reason must be at most 1000 characters'; END IF;
  cleaned_reason:=nullif(btrim(p_reason),'');
  SELECT * INTO STRICT s FROM demo_state WHERE singleton FOR UPDATE;
  SELECT * INTO po FROM purchase_orders WHERE po_id=p_po_id AND run_id=s.run_id FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'purchase order not found in current run'; END IF;
  IF po.status NOT IN ('draft','sent') THEN RAISE EXCEPTION 'cannot cancel an order with status %; only draft or sent orders may be cancelled',po.status; END IF;
  previous:=po.status; released:=po.total;
  UPDATE purchase_orders SET status='cancelled',cancelled_at=now(),cancellation_reason=cleaned_reason WHERE po_id=p_po_id;
  INSERT INTO agent_decisions(run_id,scenario,decided_at,decision,rationale,evidence)
  VALUES(s.run_id,s.scenario,s.simulated_date,'order_cancelled',coalesce(cleaned_reason,'Order cancelled.'),
    jsonb_build_object('po_id',p_po_id,'previous_status',previous,'released_budget',released));
  SELECT s.budget-coalesce(sum(total),0) INTO remaining FROM purchase_orders WHERE run_id=s.run_id AND status<>'cancelled';
  RETURN jsonb_build_object('po_id',p_po_id,'status','cancelled','previous_status',previous,'released_budget',released,'budget_remaining',remaining,'reason',cleaned_reason);
END $$;
REVOKE ALL ON FUNCTION public.inventory_cancel_order(uuid,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.inventory_cancel_order(uuid,text) TO service_role;CREATE OR REPLACE FUNCTION public.inventory_create_draft(p_supplier_id text,p_idempotency_key text,p_lines jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
DECLARE s demo_state%ROWTYPE; prior purchase_orders%ROWTYPE; rec record; qty numeric; unit_cost numeric;
        merch numeric:=0; fee numeric; ship numeric; grand numeric; new_id uuid;
BEGIN
 IF p_idempotency_key IS NULL OR length(p_idempotency_key) NOT BETWEEN 1 AND 120 THEN RAISE EXCEPTION 'invalid idempotency key'; END IF;
 IF jsonb_typeof(p_lines)<>'array' OR jsonb_array_length(p_lines)=0 THEN RAISE EXCEPTION 'lines must be a nonempty array'; END IF;
 SELECT * INTO STRICT s FROM demo_state WHERE singleton FOR UPDATE;
 SELECT * INTO prior FROM purchase_orders WHERE run_id=s.run_id AND idempotency_key=p_idempotency_key;
 IF FOUND THEN
   IF prior.supplier_id<>p_supplier_id OR prior.request_payload<>p_lines THEN RAISE EXCEPTION 'idempotency key reused with changed payload'; END IF;
   RETURN jsonb_build_object('po_id',prior.po_id,'status',prior.status,'total',prior.total,'idempotent_replay',true);
 END IF;
 IF NOT EXISTS(SELECT 1 FROM suppliers WHERE supplier_id=p_supplier_id) THEN RAISE EXCEPTION 'unknown supplier'; END IF;
 IF EXISTS(SELECT 1 FROM jsonb_to_recordset(p_lines) AS x(sku text,quantity numeric) GROUP BY sku HAVING count(*)>1) THEN RAISE EXCEPTION 'duplicate SKU lines'; END IF;
 FOR rec IN SELECT x.sku,x.quantity FROM jsonb_to_recordset(p_lines) AS x(sku text,quantity numeric) LOOP
   IF rec.sku IS NULL OR rec.quantity IS NULL OR rec.quantity<=0 OR rec.quantity<>trunc(rec.quantity) OR rec.quantity>2147483647 THEN RAISE EXCEPTION 'quantity must be a positive integer'; END IF;
   qty:=rec.quantity;
   IF NOT EXISTS(SELECT 1 FROM scenario_skus WHERE scenario=s.scenario AND sku=rec.sku) THEN RAISE EXCEPTION 'SKU is inactive for scenario'; END IF;
   IF NOT EXISTS(SELECT 1 FROM supplier_products WHERE supplier_id=p_supplier_id AND sku=rec.sku) THEN RAISE EXCEPTION 'supplier does not offer SKU'; END IF;
   IF NOT EXISTS(SELECT 1 FROM supplier_products WHERE supplier_id=p_supplier_id AND sku=rec.sku AND qty>=moq AND qty%pack_size=0) THEN RAISE EXCEPTION 'quantity violates pack size or MOQ'; END IF;
   IF EXISTS(SELECT 1 FROM products WHERE sku=rec.sku AND cumulative_cap IS NOT NULL AND
      (SELECT coalesce(sum(l.quantity),0) FROM po_lines l JOIN purchase_orders po USING(po_id)
       WHERE l.sku=rec.sku AND po.run_id=s.run_id AND po.status<>'cancelled')+qty>cumulative_cap) THEN RAISE EXCEPTION 'cumulative SKU cap exceeded'; END IF;
   unit_cost:=effective_unit_price(p_supplier_id,rec.sku,qty);
   IF unit_cost IS NULL THEN RAISE EXCEPTION 'missing SQL price'; END IF;
   merch:=merch+qty*unit_cost;
 END LOOP;
 SELECT order_fee,CASE WHEN free_shipping_threshold IS NOT NULL AND merch>=free_shipping_threshold THEN 0 ELSE shipping_fee END
 INTO fee,ship FROM suppliers WHERE supplier_id=p_supplier_id;
 IF merch<(SELECT minimum_order_value FROM suppliers WHERE supplier_id=p_supplier_id) THEN RAISE EXCEPTION 'supplier minimum order value not met'; END IF;
 grand:=merch+fee+ship;
 IF (SELECT coalesce(sum(total),0) FROM purchase_orders WHERE run_id=s.run_id AND status<>'cancelled')+grand>s.budget THEN RAISE EXCEPTION 'shared budget exceeded'; END IF;
 INSERT INTO purchase_orders(run_id,supplier_id,idempotency_key,request_payload,status,merchandise_total,order_fee,shipping_fee,total)
 VALUES(s.run_id,p_supplier_id,p_idempotency_key,p_lines,'draft',merch,fee,ship,grand) RETURNING po_id INTO new_id;
 INSERT INTO po_lines(po_id,sku,quantity,unit_price,line_total)
 SELECT new_id,x.sku,x.quantity::integer,effective_unit_price(p_supplier_id,x.sku,x.quantity::integer),
        x.quantity::integer*effective_unit_price(p_supplier_id,x.sku,x.quantity::integer)
 FROM jsonb_to_recordset(p_lines) AS x(sku text,quantity numeric);
 INSERT INTO agent_decisions(run_id,scenario,decided_at,decision,rationale,evidence)
 VALUES(s.run_id,s.scenario,s.simulated_date,'draft_created','Validated draft; SQL priced lines and reserved budget/caps.',jsonb_build_object('po_id',new_id,'total',grand));
 RETURN jsonb_build_object('po_id',new_id,'status','draft','merchandise_total',merch,'order_fee',fee,'shipping_fee',ship,'total',grand,'idempotent_replay',false);
END $$;

CREATE OR REPLACE FUNCTION public.inventory_get_context()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
DECLARE s demo_state%ROWTYPE; result jsonb;
BEGIN
 SELECT * INTO STRICT s FROM demo_state WHERE singleton;
 SELECT jsonb_build_object(
  'scenario',s.scenario,'simulated_date',s.simulated_date,'deadline',s.deadline,'currency',s.currency,
  'run_id',s.run_id,'budget',s.budget,
  'products',(SELECT jsonb_agg(jsonb_build_object('sku',p.sku,'name',p.name,'unit',p.unit,'on_hand',st.on_hand,
    'safety_stock',st.safety_stock,'daily_sales_14d',coalesce(d.avg_units,0),'cap',p.cumulative_cap,
    'ordered_units',coalesce(o.units,0),'suppliers',(SELECT jsonb_agg(jsonb_build_object('supplier_id',sp.supplier_id,
      'unit_price',sp.unit_price,'pack_size',sp.pack_size,'moq',sp.moq,'lead_days',sp.lead_days,
      'price_breaks',(SELECT jsonb_agg(jsonb_build_object('quantity',b.min_quantity,'unit_price',b.unit_price) ORDER BY b.min_quantity)
       FROM price_breaks b WHERE b.supplier_id=sp.supplier_id AND b.sku=sp.sku)) ORDER BY sp.supplier_id)
      FROM supplier_products sp WHERE sp.sku=p.sku)) ORDER BY p.sku)
   FROM products p JOIN scenario_skus x ON x.sku=p.sku AND x.scenario=s.scenario JOIN stock st ON st.sku=p.sku
   LEFT JOIN LATERAL (SELECT avg(units)::numeric(12,2) avg_units FROM sales_history h
      WHERE h.sku=p.sku AND h.sale_date>s.simulated_date-14 AND h.sale_date<=s.simulated_date
        AND (h.sale_date<s.simulated_date OR h.simulated) AND h.annotation IS NULL) d ON true
   LEFT JOIN LATERAL (SELECT sum(l.quantity)::int units FROM po_lines l JOIN purchase_orders po USING(po_id)
      WHERE l.sku=p.sku AND po.run_id=s.run_id AND po.status<>'cancelled') o ON true),
  'supplier_messages',(SELECT jsonb_agg(jsonb_build_object(
      'supplier',su.name,'supplier_id',m.supplier_id,'received_on',m.received_on,
      'subject',m.subject,'body',m.body,'annotation',m.annotation,'message_kind',m.message_kind,
      'sku',m.sku,'lead_days',m.lead_days,'price_quote',m.price_quote,
      'generated',(m.generated_run_id IS NOT NULL),'is_untrusted',true)
     ORDER BY m.received_on,m.message_id)
     FROM supplier_messages m JOIN suppliers su USING(supplier_id)
     WHERE m.scenario=s.scenario AND (m.generated_run_id IS NULL OR m.generated_run_id=s.run_id)),
  'orders',(SELECT coalesce(jsonb_agg(jsonb_build_object('po_id',po.po_id,'supplier_id',po.supplier_id,'status',po.status,
      'total',po.total,'expected_date',po.expected_date) ORDER BY po.created_at),'[]'::jsonb)
      FROM purchase_orders po WHERE po.run_id=s.run_id),
  'budget_reserved',(SELECT coalesce(sum(total),0) FROM purchase_orders WHERE run_id=s.run_id AND status<>'cancelled')
 ) INTO result;
 RETURN result;
END $$;

CREATE OR REPLACE FUNCTION public.inventory_get_supply_data(p_sku text DEFAULT NULL)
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
    'budget_reserved',(SELECT coalesce(sum(total),0) FROM purchase_orders WHERE run_id=s.run_id AND status<>'cancelled')
  ) INTO result;
  RETURN result;
END $$;

REVOKE ALL ON FUNCTION public.inventory_create_draft(text,text,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.inventory_create_draft(text,text,jsonb) TO service_role;
REVOKE ALL ON FUNCTION public.inventory_get_context() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.inventory_get_context() TO service_role;
REVOKE ALL ON FUNCTION public.inventory_get_supply_data(text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.inventory_get_supply_data(text) TO service_role;