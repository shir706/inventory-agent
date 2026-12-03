-- The validated JSON quantity variable is numeric; this adapter narrows to integer after checking it.
CREATE FUNCTION inventory.effective_unit_price(p_supplier text,p_sku text,p_quantity numeric)
RETURNS numeric LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog,inventory AS $$
BEGIN
  IF p_quantity IS NULL OR p_quantity<=0 OR p_quantity<>trunc(p_quantity) OR p_quantity>2147483647 THEN
    RAISE EXCEPTION 'quantity must be a positive integer';
  END IF;
  RETURN inventory.effective_unit_price(p_supplier,p_sku,p_quantity::integer);
END $$;
REVOKE ALL ON FUNCTION inventory.effective_unit_price(text,text,numeric) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION inventory.effective_unit_price(text,text,numeric) TO service_role;
