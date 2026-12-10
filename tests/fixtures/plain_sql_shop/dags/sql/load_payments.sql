-- Loads the payment processor's export into the raw layer.
create or replace table raw.payments as
select payment_id, order_id, method, amount, paid_at
from landing.payments_export;
