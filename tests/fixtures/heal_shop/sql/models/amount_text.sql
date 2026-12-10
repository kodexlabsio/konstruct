CREATE TABLE analytics.amount_text AS
SELECT
    order_id,
    CAST(amount AS VARCHAR) AS amount_text
FROM raw.orders;
