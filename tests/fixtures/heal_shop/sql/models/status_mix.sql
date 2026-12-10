CREATE TABLE analytics.status_mix AS
SELECT
    status,
    COUNT(*) AS orders,
    SUM(amount) AS total
FROM raw.orders
GROUP BY status;
