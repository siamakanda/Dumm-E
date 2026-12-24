-- Remember where a trunk's suggested billing cycle came from.
ALTER TABLE trunks ADD COLUMN default_billing_cycle_source TEXT;
