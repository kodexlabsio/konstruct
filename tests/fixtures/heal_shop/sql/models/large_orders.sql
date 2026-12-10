CREATE TABLE analytics.large_orders AS
SELECT
    c.order_id,
    c.customer_id,
    c.amount
FROM analytics.completed_orders AS c
WHERE c.amount > 100.0;
