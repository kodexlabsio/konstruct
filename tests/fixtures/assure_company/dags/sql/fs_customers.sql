-- The customer master: every customer the company has approved.
create table main.fs_customers as
select count(*) as customers
from raw.customers
