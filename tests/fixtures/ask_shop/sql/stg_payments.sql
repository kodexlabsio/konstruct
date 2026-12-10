-- Settled payments, in currency units rather than cents.
create table main.stg_payments as
select
    id as payment_id,
    order_id,
    cast(amount_cents as decimal(14, 2)) / 100 as amount
from read_csv('data/payments.csv')
where status = 'settled'
