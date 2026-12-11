"""Rebuild the company's financial statement lines from the ledger at each close."""

from datetime import datetime

from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.sdk import DAG

with DAG(dag_id='company_close', schedule='@monthly', start_date=datetime(2026, 1, 1), catchup=False) as dag:
    revenue = SQLExecuteQueryOperator(task_id='fs_revenue', conn_id='ledger', sql='sql/fs_revenue.sql')
    cost = SQLExecuteQueryOperator(
        task_id='fs_cost_of_sales', conn_id='ledger', sql='sql/fs_cost_of_sales.sql'
    )
    receivables = SQLExecuteQueryOperator(
        task_id='fs_receivables', conn_id='ledger', sql='sql/fs_receivables.sql'
    )
    deferred = SQLExecuteQueryOperator(
        task_id='fs_deferred_revenue', conn_id='ledger', sql='sql/fs_deferred_revenue.sql'
    )
    cash = SQLExecuteQueryOperator(
        task_id='fs_cash_receipts', conn_id='ledger', sql='sql/fs_cash_receipts.sql'
    )
    journal = SQLExecuteQueryOperator(task_id='fs_journal', conn_id='ledger', sql='sql/fs_journal.sql')
    customers = SQLExecuteQueryOperator(task_id='fs_customers', conn_id='ledger', sql='sql/fs_customers.sql')
