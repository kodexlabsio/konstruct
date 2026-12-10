select customer_id, email, sum(revenue) as revenue
from customers
group by customer_id, email
