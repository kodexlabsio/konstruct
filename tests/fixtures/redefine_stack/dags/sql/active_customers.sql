-- Customers with an order in the last 90 days.
CREATE OR REPLACE TABLE reporting.active_customers AS
SELECT
    COUNT(DISTINCT customer_id) AS active_customers
FROM raw.orders
WHERE order_date >= current_date - 90;
