-- Fix the local supplier variable passed to the SQL-owned price function.
CREATE OR REPLACE FUNCTION public.inventory_create_draft(p_supplier_id text,p_idempotency_key text,p_lines jsonb)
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
       WHERE l.sku=rec.sku AND po.run_id=s.run_id)+qty>cumulative_cap) THEN RAISE EXCEPTION 'cumulative SKU cap exceeded'; END IF;
   unit_cost:=effective_unit_price(p_supplier_id,rec.sku,qty);
   IF unit_cost IS NULL THEN RAISE EXCEPTION 'missing SQL price'; END IF;
   merch:=merch+qty*unit_cost;
 END LOOP;
 SELECT order_fee,CASE WHEN free_shipping_threshold IS NOT NULL AND merch>=free_shipping_threshold THEN 0 ELSE shipping_fee END
 INTO fee,ship FROM suppliers WHERE supplier_id=p_supplier_id;
 IF merch<(SELECT minimum_order_value FROM suppliers WHERE supplier_id=p_supplier_id) THEN RAISE EXCEPTION 'supplier minimum order value not met'; END IF;
 grand:=merch+fee+ship;
 IF (SELECT coalesce(sum(total),0) FROM purchase_orders WHERE run_id=s.run_id)+grand>s.budget THEN RAISE EXCEPTION 'shared budget exceeded'; END IF;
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
