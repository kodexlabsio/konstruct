-- The best day: an aggregate of the daily aggregates.
create table main.best_day as
select max(revenue) as best_day_revenue from main.daily_revenue
