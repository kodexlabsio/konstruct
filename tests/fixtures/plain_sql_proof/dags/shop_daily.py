"""Rebuild the shop's staging and revenue tables every day."""

from datetime import datetime

from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.sdk import DAG

with DAG(dag_id='shop_daily', schedule='@daily', start_date=datetime(2026, 1, 1), catchup=False) as dag:
    staging = SQLExecuteQueryOperator(task_id='stg_payments', conn_id='shop', sql='sql/stg_payments.sql')
    revenue = SQLExecuteQueryOperator(task_id='revenue', conn_id='shop', sql='sql/revenue.sql')
    daily = SQLExecuteQueryOperator(task_id='daily_revenue', conn_id='shop', sql='sql/daily_revenue.sql')
    best = SQLExecuteQueryOperator(task_id='best_day', conn_id='shop', sql='sql/best_day.sql')

    staging >> [revenue, daily]
    daily >> best
