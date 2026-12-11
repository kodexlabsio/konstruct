-- Trade receivables at the end of each fiscal period: the open items of the receivables subledger.
create table main.fs_receivables as
select
    period,
    sum(open_amount) as receivables
from raw.ar_ledger
group by period
