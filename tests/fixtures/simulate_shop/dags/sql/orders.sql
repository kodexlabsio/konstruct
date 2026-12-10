CREATE TABLE analytics.completed_orders AS
SELECT
    o.order_id,
    o.customer_id,
    o.amount,
    o.order_date
FROM raw.orders AS o
WHERE o.status = 'completed';

CREATE TABLE analytics.large_orders AS
SELECT
    c.order_id,
    c.customer_id,
    c.amount
FROM analytics.completed_orders AS c
WHERE c.amount > 100.0;

CREATE TABLE analytics.order_status AS
SELECT
    o.status,
    COUNT(*) AS orders
FROM raw.orders AS o
WHERE o.status IN ('completed', 'pending', 'cancelled')
GROUP BY o.status;

CREATE TABLE analytics.order_amounts AS
SELECT
    o.order_id,
    o.amount
FROM raw.orders AS o;

CREATE TABLE analytics.order_ratio AS
SELECT
    o.order_id,
    o.amount / NULLIF(o.amount, 0) AS ratio
FROM raw.orders AS o;
