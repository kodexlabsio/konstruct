"""Nightly customer marts built with plain SQL."""

from datetime import datetime

from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.sdk import DAG

with DAG(dag_id='customer_marts', schedule='@daily', start_date=datetime(2026, 1, 1), catchup=False) as dag:
    active = SQLExecuteQueryOperator(
        task_id='build_active_customers',
        conn_id='warehouse',
        sql='sql/active_customers.sql',
    )
    recent = SQLExecuteQueryOperator(
        task_id='build_recent_orders',
        conn_id='warehouse',
        sql='sql/recent_orders.sql',
    )
    active >> recent
