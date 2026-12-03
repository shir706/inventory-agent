-- Child-side index for the product foreign key used by scenario active-SKU rows.
CREATE INDEX scenario_skus_sku_idx ON inventory.scenario_skus(sku);
