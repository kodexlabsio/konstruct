CREATE TABLE analytics.customer_value AS
SELECT
    c.customer_id,
    c.segment,
    COUNT(t.order_id) AS orders,
    COALESCE(SUM(t.amount), 0) AS lifetime_value
FROM raw.customers AS c
LEFT JOIN analytics.completed_orders AS t ON t.customer_id = c.customer_id
WHERE c.segment IN ('smb', 'mid_market', 'enterprise')
GROUP BY c.customer_id, c.segment;

CREATE TABLE analytics.segment_value AS
SELECT
    v.segment,
    COUNT(*) AS customers,
    SUM(v.lifetime_value) / COUNT(*) AS revenue_per_customer
FROM analytics.customer_value AS v
GROUP BY v.segment;
