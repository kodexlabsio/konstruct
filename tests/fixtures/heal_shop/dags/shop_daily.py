from datetime import datetime

from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.sdk import DAG

with DAG(dag_id='shop_daily', schedule='@daily', start_date=datetime(2026, 1, 1), catchup=False) as dag:
    daily = SQLExecuteQueryOperator(task_id='daily_orders', conn_id='shop', sql='sql/daily_orders.sql')
