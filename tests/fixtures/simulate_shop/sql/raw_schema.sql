CREATE SCHEMA IF NOT EXISTS raw;
CREATE TABLE raw.customers (
    customer_id BIGINT NOT NULL,
    segment VARCHAR,
    signed_up_at TIMESTAMP
);
CREATE TABLE raw.orders (
    order_id BIGINT NOT NULL,
    customer_id BIGINT NOT NULL,
    status VARCHAR,
    amount DECIMAL(12,2),
    order_date DATE
);
CREATE TABLE raw.payments (
    payment_id BIGINT NOT NULL,
    order_id BIGINT NOT NULL,
    payment_method VARCHAR,
    paid DECIMAL(12,2)
);
CREATE TABLE raw.web_sessions (
    session_id BIGINT NOT NULL,
    device VARCHAR,
    pages BIGINT
);
