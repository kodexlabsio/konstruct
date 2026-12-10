CREATE OR REPLACE TABLE reporting.recent_orders AS
SELECT
    COUNT(*) AS recent_orders
FROM raw.orders
WHERE order_date >= current_date - 90;
