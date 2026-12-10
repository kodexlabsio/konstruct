CREATE TABLE analytics.monthly_revenue AS
WITH base AS (
    SELECT order_id, amount, DATE_TRUNC('month', order_date) AS month
    FROM raw.orders
),
agg AS (
    SELECT month, SUM(amount) AS revenue, COUNT(*) AS orders
    FROM base
    GROUP BY month
)
SELECT
    month,
    revenue,
    orders,
    revenue - LAG(revenue) OVER (ORDER BY month) AS change
FROM agg;
