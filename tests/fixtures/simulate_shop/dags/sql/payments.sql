CREATE TABLE analytics.payment_mix AS
SELECT
    p.payment_method,
    COUNT(*) AS payments,
    SUM(p.paid) AS paid
FROM raw.payments AS p
WHERE p.payment_method IN ('credit_card', 'coupon', 'bank_transfer')
GROUP BY p.payment_method;

CREATE TABLE analytics.order_payments AS
SELECT
    o.order_id,
    SUM(p.paid) AS paid
FROM raw.orders AS o
JOIN raw.payments AS p ON p.order_id = o.order_id
GROUP BY o.order_id;
