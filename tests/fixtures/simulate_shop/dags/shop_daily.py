from datetime import datetime

from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.sdk import DAG

with DAG(dag_id='shop_daily', schedule='@daily', start_date=datetime(2026, 1, 1), catchup=False) as dag:
    orders = SQLExecuteQueryOperator(task_id='orders', conn_id='shop', sql='sql/orders.sql')
    customers = SQLExecuteQueryOperator(task_id='customers', conn_id='shop', sql='sql/customers.sql')
    payments = SQLExecuteQueryOperator(task_id='payments', conn_id='shop', sql='sql/payments.sql')
    traffic = SQLExecuteQueryOperator(task_id='traffic', conn_id='shop', sql='sql/traffic.sql')
    orders >> customers
    orders >> payments
