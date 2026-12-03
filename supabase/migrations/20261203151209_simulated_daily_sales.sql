-- Advance the simulation one day at a time: receive first, sell second.
ALTER TABLE inventory.sales_history
  ADD COLUMN unmet_units integer NOT NULL DEFAULT 0 CHECK (unmet_units >= 0),
  ADD COLUMN simulated boolean NOT NULL DEFAULT false;

CREATE TABLE inventory.simulation_demand_baselines (
  sku text PRIMARY KEY,
  base_amount integer NOT NULL CHECK (base_amount >= 0)
);
INSERT INTO inventory.simulation_demand_baselines(sku,base_amount) VALUES
  ('paper',20),('pens',8),('notebooks',5),('markers',3),('toner',1),('chairs',0),
  ('binders',2),('folders',4),('sticky_notes',3),('envelopes',2),('staplers',1),('file_boxes',1);

CREATE TABLE inventory.simulation_weekday_factors (
  iso_weekday integer PRIMARY KEY CHECK (iso_weekday BETWEEN 1 AND 7),
  factor numeric(4,2) NOT NULL CHECK (factor >= 0)
);
-- ISO 1=Monday .. 7=Sunday. This yields the exercise's PAP-A4 week: 22,20,20,22,24,12,20.
INSERT INTO inventory.simulation_weekday_factors(iso_weekday,factor) VALUES
  (1,1.10),(2,1.00),(3,1.00),(4,1.10),(5,1.20),(6,0.60),(7,1.00);

ALTER TABLE inventory.simulation_demand_baselines ENABLE ROW LEVEL SECURITY;
ALTER TABLE inventory.simulation_weekday_factors ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON inventory.simulation_demand_baselines,inventory.simulation_weekday_factors FROM PUBLIC,anon,authenticated;
GRANT SELECT ON inventory.simulation_demand_baselines,inventory.simulation_weekday_factors TO service_role;

-- Remove only the old deadline comparison; the deadline remains planning context.
DO $$
DECLARE c record;
BEGIN
  FOR c IN
    SELECT conname FROM pg_constraint
    WHERE conrelid='inventory.demo_state'::regclass AND contype='c'
      AND pg_get_constraintdef(oid) ILIKE '%simulated_date%deadline%'
  LOOP
    EXECUTE format('ALTER TABLE inventory.demo_state DROP CONSTRAINT %I',c.conname);
  END LOOP;
END $$;

-- Treat today's seeded observation as an unsold forecast until the clock processes it.
CREATE OR REPLACE FUNCTION public.inventory_get_sales_history(p_sku text,p_start_date date,p_end_date date)
RETURNS TABLE(sale_id text,sku text,sale_date date,units integer,annotation text)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
DECLARE current_scenario text; today date;
BEGIN
  IF p_sku IS NULL OR p_start_date IS NULL OR p_end_date IS NULL OR p_start_date>p_end_date
     OR p_end_date-p_start_date>365 THEN RAISE EXCEPTION 'invalid SKU or date window (maximum 366 days)'; END IF;
  SELECT scenario,simulated_date INTO STRICT current_scenario,today FROM demo_state WHERE singleton;
  IF NOT EXISTS(SELECT 1 FROM scenario_skus WHERE scenario=current_scenario AND scenario_skus.sku=p_sku) THEN
    RAISE EXCEPTION 'SKU is inactive for scenario';
  END IF;
  RETURN QUERY SELECT h.sku||':'||to_char(h.sale_date,'YYYY-MM-DD'),h.sku,h.sale_date,h.units,h.annotation
    FROM sales_history h WHERE h.sku=p_sku AND h.sale_date BETWEEN p_start_date AND p_end_date
      AND (h.sale_date<today OR h.simulated) ORDER BY h.sale_date;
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
      WHERE l.sku=p.sku AND po.run_id=s.run_id) o ON true),
  'supplier_messages',(SELECT jsonb_agg(jsonb_build_object('supplier',su.name,'subject',m.subject,'body',m.body,'annotation',m.annotation)
     ORDER BY m.message_id) FROM supplier_messages m JOIN suppliers su USING(supplier_id) WHERE m.scenario=s.scenario),
  'orders',(SELECT coalesce(jsonb_agg(jsonb_build_object('po_id',po.po_id,'supplier_id',po.supplier_id,'status',po.status,
      'total',po.total,'expected_date',po.expected_date) ORDER BY po.created_at),'[]'::jsonb)
      FROM purchase_orders po WHERE po.run_id=s.run_id),
  'budget_reserved',(SELECT coalesce(sum(total),0) FROM purchase_orders WHERE run_id=s.run_id)
 ) INTO result;
 RETURN result;
END $$;

CREATE OR REPLACE FUNCTION public.inventory_advance_clock(p_days integer)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
DECLARE
  s demo_state%ROWTYPE;
  start_day date;
  end_day date;
  process_day date;
  day_offset integer;
  product_row record;
  daily_demand integer;
  sold_units integer;
  received_total integer := 0;
  sales_rows integer := 0;
  total_sold integer := 0;
  total_unmet integer := 0;
  received jsonb;
BEGIN
  IF p_days IS NULL OR p_days<=0 OR p_days>30 THEN RAISE EXCEPTION 'advance must be 1 to 30 days'; END IF;
  SELECT * INTO STRICT s FROM demo_state WHERE singleton FOR UPDATE;
  start_day := s.simulated_date;
  end_day := start_day+p_days;

  IF EXISTS (
    SELECT 1 FROM scenario_skus x JOIN products p USING(sku)
    LEFT JOIN simulation_demand_baselines b USING(sku)
    WHERE x.scenario=s.scenario AND p.active AND b.sku IS NULL
  ) THEN RAISE EXCEPTION 'active product has no simulated demand baseline'; END IF;

  FOR day_offset IN 0..p_days-1 LOOP
    process_day := start_day+day_offset;
    UPDATE demo_state SET simulated_date=process_day WHERE singleton RETURNING * INTO s;

    -- A receipt due on this date is available to satisfy the same day's demand.
    received := public.inventory_receive_due();
    received_total := received_total + coalesce((received->>'received_count')::integer,0);

    FOR product_row IN
      SELECT p.sku,b.base_amount,f.factor,st.on_hand
      FROM scenario_skus x
      JOIN products p ON p.sku=x.sku AND p.active
      JOIN simulation_demand_baselines b ON b.sku=p.sku
      JOIN simulation_weekday_factors f ON f.iso_weekday=extract(isodow FROM process_day)::integer
      JOIN stock st ON st.sku=p.sku
      WHERE x.scenario=s.scenario
      ORDER BY p.sku
    LOOP
      daily_demand := round(product_row.base_amount*product_row.factor)::integer;
      sold_units := least(product_row.on_hand,daily_demand);
      total_unmet := total_unmet+(daily_demand-sold_units);
      total_sold := total_sold+sold_units;

      UPDATE stock SET on_hand=on_hand-sold_units,updated_at=process_day WHERE sku=product_row.sku;
      INSERT INTO sales_history(sku,sale_date,units,unmet_units,simulated)
      VALUES(product_row.sku,process_day,sold_units,daily_demand-sold_units,true)
      ON CONFLICT(sku,sale_date) DO UPDATE SET units=excluded.units,
        unmet_units=excluded.unmet_units,simulated=true,annotation=NULL;
      sales_rows := sales_rows+1;
    END LOOP;
  END LOOP;

  UPDATE demo_state SET simulated_date=end_day WHERE singleton RETURNING * INTO s;
  RETURN jsonb_build_object('simulated_date',s.simulated_date,'run_id',s.run_id,
    'received_count',received_total,'sales_rows',sales_rows,'units_sold',total_sold,
    'unmet_units',total_unmet);
END $$;
REVOKE ALL ON FUNCTION public.inventory_advance_clock(integer) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.inventory_advance_clock(integer) TO service_role;
