CREATE TABLE analytics.order_totals AS
SELECT
    o.order_id,
    o.customer_id,
    CAST(o.ordered_at AS DATE) AS order_date,
    o.status,
    SUM(l.quantity * l.unit_price) AS merchandise_total,
    SUM(l.quantity * l.unit_price) + o.shipping_cents / 100.0 AS order_total
FROM raw.orders AS o
JOIN raw.order_lines AS l ON l.order_id = o.order_id
WHERE o.status <> 'cancelled'
GROUP BY o.order_id, o.customer_id, CAST(o.ordered_at AS DATE), o.status, o.shipping_cents;
