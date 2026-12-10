from datetime import datetime

from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.sdk import DAG

with DAG(dag_id='shop_daily', schedule='@daily', start_date=datetime(2026, 1, 1), catchup=False) as dag:
    totals = SQLExecuteQueryOperator(task_id='order_totals', conn_id='shop', sql='sql/orders.sql')
    value = SQLExecuteQueryOperator(task_id='customer_value', conn_id='shop', sql='sql/customers.sql')
    totals >> value
