CREATE TABLE analytics.daily_orders AS
SELECT
    o.order_date,
    COUNT(*) AS orders,
    SUM(o.amount) AS revenue
FROM raw.orders AS o
GROUP BY o.order_date;

CREATE TABLE analytics.shipped_value AS
SELECT
    o.customer_id,
    SUM(o.amount) AS shipped
FROM raw.orders AS o
WHERE o.status = 'shipped'
GROUP BY o.customer_id;
