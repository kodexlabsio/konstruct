CREATE TABLE analytics.order_emails AS
SELECT
    o.order_id,
    o.email,
    LOWER(o.email) AS email_lower
FROM raw.orders AS o
WHERE o.amount > 0;
