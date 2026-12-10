"""Rebuild the company's monthly KPI tables from the billing system's exports."""

from datetime import datetime

from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator
from airflow.sdk import DAG

with DAG(
    dag_id='company_monthly', schedule='@monthly', start_date=datetime(2026, 1, 1), catchup=False
) as dag:
    revenue = SQLExecuteQueryOperator(task_id='kpi_revenue', conn_id='billing', sql='sql/kpi_revenue.sql')
    arr = SQLExecuteQueryOperator(task_id='kpi_arr', conn_id='billing', sql='sql/kpi_arr.sql')
    retention = SQLExecuteQueryOperator(
        task_id='kpi_retention', conn_id='billing', sql='sql/kpi_retention.sql'
    )
    margin = SQLExecuteQueryOperator(task_id='kpi_margin', conn_id='billing', sql='sql/kpi_margin.sql')
    customers = SQLExecuteQueryOperator(
        task_id='customer_revenue', conn_id='billing', sql='sql/customer_revenue.sql'
    )
    concentration = SQLExecuteQueryOperator(
        task_id='kpi_concentration', conn_id='billing', sql='sql/kpi_concentration.sql'
    )
    top = SQLExecuteQueryOperator(task_id='top_customers', conn_id='billing', sql='sql/top_customers.sql')

    customers >> [concentration, top]
