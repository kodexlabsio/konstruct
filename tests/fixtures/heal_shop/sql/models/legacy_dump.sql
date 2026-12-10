-- Every column but the customer, as the legacy export wants it.
CREATE TABLE analytics.legacy_dump AS
SELECT * EXCLUDE (customer_id) FROM raw.orders;
