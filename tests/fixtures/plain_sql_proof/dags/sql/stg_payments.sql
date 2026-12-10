-- Payments that settled, in currency units rather than cents.
create table main.stg_payments as
select
    id as payment_id,
    order_id,
    method,
    cast(amount_cents as decimal(14, 2)) * 0.01 as amount
from raw.payments
where status = 'settled'
