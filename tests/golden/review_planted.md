### Konstruct: Customer lifetime value now includes orders whose status is 'return_pending' or 'returned', against its approved definition; its total rises by 5.5%, from 1,585 to 1,672 AUD

**Customer lifetime value** no longer leaves out payments on orders whose status is 'return_pending' or 'returned'.

- **Effect on the repository's sample data (dbt seeds, not production):** the total rises from 1,585 to 1,672 AUD (+5.5%), and 6 of 100 customers get a new value. For example, customer 1 goes from 23 to 33.
- **Sign-off needed:** the approved definition (Priya Shah, Head of Finance, 30 Oct 2026) says "Returned orders, and orders waiting to be returned, are left out." This change alters what it computes since that approval, so Priya Shah needs to approve it again, or the definition must be updated.
- **Shown on:** Customer dashboard (owner: Analytics).
- **The change:** In `models/customers.sql`, the filter `NOT orders.status IN ('return_pending', 'returned')` was removed. The formula `SUM(payments.amount / 100)` is unchanged.

<details><summary>For engineers: column-level changes, dbt build command, notes</summary>

**Column-level changes:** Row logic changed in 1 relation, 1 exposure affected.

| Column | Change | Detail | Downstream |
|--------|--------|--------|------------|
| `customers` rows | condition removed | `LEFT JOIN WHERE: NOT jaffle_shop.main."stg_orders#1/1".status IN ('returned', 'return_pending')` | 5 columns, 1 relation, 3 tests, 1 exposure, 3 tasks and 2 business terms downstream (exposures: customer_dashboard) |

**dbt:** Build 1 of the 1 model state:modified+ would, and 3 tests.

```
dbt build --select customers not_null_customers_customer_id relationships_orders_customer_id__customer_id__ref_customers_ unique_customers_customer_id
```

<sub>1 file compared between `main` and `working tree` by Konstruct. Expressions are compared with CTEs and aliases inlined, so formatting and renames do not count.</sub>

**Customer lifetime value**, composed down to its sources:
- no longer: on the side a left join may find no match in, rows are joined only where \[status (jaffle_shop.main.raw_orders, as read through the first reading of jaffle_shop.main.stg_orders, through the first reference to its CTE)\] has a value that is not one of ('return_pending', 'returned')

Notes:

- the columns of models whose files differ from today's are read from their SQL, not dbt's catalog: customers

</details>

<sub>Konstruct compared `main` with `working tree`; the data effect ran on the repository's sample data (dbt seeds, not production), read only.</sub>
