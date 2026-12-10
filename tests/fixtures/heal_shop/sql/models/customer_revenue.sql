-- Revenue and payments for each customer segment, over a chain of joins.
CREATE TABLE analytics.customer_revenue AS
SELECT
    c.segment,
    COUNT(DISTINCT o.order_id) AS orders,
    SUM(o.amount) AS revenue,
    SUM(p.paid) AS paid,
    AVG(o.amount) AS average_order
FROM raw.customers AS c
JOIN raw.orders AS o ON o.customer_id = c.customer_id
LEFT JOIN raw.payments AS p ON p.order_id = o.order_id
WHERE o.status IN ('completed', 'shipped')
GROUP BY c.segment;
