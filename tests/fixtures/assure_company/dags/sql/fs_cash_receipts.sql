-- Cash received from customers in each fiscal period, as the cash book records it.
create table main.fs_cash_receipts as
select
    period,
    sum(amount) as cash_receipts
from raw.cash_receipts
group by period
