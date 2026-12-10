CREATE TABLE analytics.customer_value AS
SELECT
    c.customer_id,
    c.segment,
    COUNT(t.order_id) AS orders,
    SUM(t.order_total) AS lifetime_value
FROM raw.customers AS c
LEFT JOIN analytics.order_totals AS t ON t.customer_id = c.customer_id
GROUP BY c.customer_id, c.segment;
