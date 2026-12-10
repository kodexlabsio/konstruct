from datetime import datetime

from airflow import DAG
from airflow.operators.empty import EmptyOperator

with DAG('load_customers_b', start_date=datetime(2026, 1, 1), schedule='@daily') as dag:
    EmptyOperator(task_id='load')
