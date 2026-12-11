-- Every line of the journal in each fiscal period, totalled: the population of the journal tests.
create table main.fs_journal as
select
    period,
    sum(amount) as journal_total
from raw.journal_entries
group by period
