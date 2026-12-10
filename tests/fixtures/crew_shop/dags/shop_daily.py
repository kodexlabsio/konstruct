"""Daily shop run: stage the payments export, then rebuild orders and the reporting tables."""

from datetime import datetime

from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.sdk import DAG

with DAG(
    dag_id='shop_daily',
    schedule='@daily',
    start_date=datetime(2026, 1, 1),
    catchup=False,
) as dag:
    stage_payments = SQLExecuteQueryOperator(
        task_id='stage_payments', conn_id='shop_duckdb', sql='sql/stg_payments.sql'
    )
    build_orders = SQLExecuteQueryOperator(
        task_id='build_orders', conn_id='shop_duckdb', sql='sql/orders.sql'
    )
    build_revenue = SQLExecuteQueryOperator(
        task_id='build_monthly_revenue', conn_id='shop_duckdb', sql='sql/monthly_revenue.sql'
    )
    build_regions = SQLExecuteQueryOperator(
        task_id='build_region_customers', conn_id='shop_duckdb', sql='sql/region_customers.sql'
    )
    stage_payments >> build_orders >> [build_revenue, build_regions]
