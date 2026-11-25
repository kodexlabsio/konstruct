### Konstruct: 2 business numbers change meaning, 1 departing from an approved definition.

**Customer lifetime value** (approved, owner Priya Shah (Head of Finance)): the rows it is computed over changed.

- No longer: on the side a left join may find no match in, rows are joined only where [status] has a value that is not one of ('return_pending', 'returned').
- SQL: `SUM(raw_payments.amount / 100)`, no longer `LEFT JOIN WHERE: NOT raw_orders.status IN ('return_pending', 'returned')`
- Definition: "Total value of every payment a customer has made, across all orders and payment methods, in Australian dollars." Exceptions: Returned orders, and orders waiting to be returned, are left out. Approved on 2026-10-30. **The change departs from it**: Priya Shah (Head of Finance) needs to approve it again.
- Data: On the project's seeds: 100 rows in both; the sum of customer_lifetime_value rises from 1,585 to 1,672 (+5.5%); 6 of 100 rows with the same customer_id change customer_lifetime_value (measured at customers.customer_lifetime_value). Example: customer_id 1: customer_lifetime_value 23 before, 33 after.
- Read by: Customer dashboard (dbt dashboard, owner Analytics).

<details><summary>1 more, ranked lower: number of orders</summary>

- **number of orders** (proposed by Konstruct from the SQL): the rows it is computed over changed. On the project's seeds: 100 rows in both; the sum of number_of_orders is 99 in both; 0 of 100 rows with the same customer_id change number_of_orders (measured at customers.number_of_orders). Read by Customer dashboard.

</details>

<details><summary>Column-level changes: Row logic changed in 1 relation, 1 exposure affected.</summary>

| Column | Change | Detail | Downstream |
|--------|--------|--------|------------|
| `customers` rows | condition removed | `LEFT JOIN WHERE: NOT jaffle_shop.main."stg_orders#1/1".status IN ('returned', 'return_pending')` | 5 columns, 1 relation, 3 tests, 1 exposure, 3 tasks and 2 business terms downstream (exposures: customer_dashboard) |

**dbt:** Build 1 of the 1 model state:modified+ would, and 3 tests.

```
dbt build --select customers not_null_customers_customer_id relationships_orders_customer_id__customer_id__ref_customers_ unique_customers_customer_id
```

<sub>1 file compared between `main` and `working tree` by Konstruct. Expressions are compared with CTEs and aliases inlined, so formatting and renames do not count.</sub>

</details>

<details><summary>Notes</summary>

- the columns of models whose files differ from today's are read from their SQL, not dbt's catalog: customers

</details>

<sub>Meaning compared between `main` and `HEAD` by Konstruct; the data effect ran on the project's seeds, read only.</sub>
