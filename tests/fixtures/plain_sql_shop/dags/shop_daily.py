"""Daily shop run: load the payment export, then refresh reporting."""

from datetime import datetime

from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.sdk import DAG

with DAG(
    dag_id='shop_daily',
    schedule='@daily',
    start_date=datetime(2026, 1, 1),
    catchup=False,
) as dag:
    load_payments = SQLExecuteQueryOperator(
        task_id='load_payments', conn_id='shop_duckdb', sql='sql/load_payments.sql'
    )
    order_revenue = SQLExecuteQueryOperator(
        task_id='build_order_revenue', conn_id='shop_duckdb', sql='sql/order_revenue.sql'
    )
    daily_summary = SQLExecuteQueryOperator(
        task_id='build_daily_summary', conn_id='shop_duckdb', sql='sql/daily_summary.sql'
    )
    load_payments >> order_revenue >> daily_summary
