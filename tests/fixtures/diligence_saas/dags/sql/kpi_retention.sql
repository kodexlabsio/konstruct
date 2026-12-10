-- Retention over twelve months, from the billing system's snapshot of each customer's MRR now
-- and twelve months before. A customer with no MRR twelve months ago is new and left out.
create table main.kpi_retention as
select
    period,
    sum(mrr_now) / sum(mrr_year_ago) as net_revenue_retention,
    sum(case when mrr_now = 0 then 0 else mrr_year_ago end) / sum(mrr_year_ago) as gross_revenue_retention,
    sum(case when mrr_now = 0 then 1 else 0 end) / count(*) as logo_churn
from raw.customer_mrr
where mrr_year_ago > 0
group by period
