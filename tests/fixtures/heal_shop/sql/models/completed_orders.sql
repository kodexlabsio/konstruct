CREATE TABLE analytics.completed_orders AS
SELECT
    o.order_id,
    o.customer_id,
    o.amount,
    o.order_date
FROM raw.orders AS o
WHERE o.status = 'completed';
