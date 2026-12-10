CREATE SCHEMA IF NOT EXISTS raw;
CREATE TABLE raw.customers (
    customer_id BIGINT NOT NULL,
    full_name VARCHAR,
    email VARCHAR,
    segment VARCHAR,
    signed_up_at TIMESTAMP
);
CREATE TABLE raw.orders (
    order_id BIGINT NOT NULL,
    customer_id BIGINT NOT NULL,
    status VARCHAR,
    ordered_at TIMESTAMP,
    shipping_cents BIGINT
);
CREATE TABLE raw.order_lines (
    line_id BIGINT NOT NULL,
    order_id BIGINT NOT NULL,
    sku VARCHAR,
    quantity INTEGER,
    unit_price DECIMAL(12,2)
);
