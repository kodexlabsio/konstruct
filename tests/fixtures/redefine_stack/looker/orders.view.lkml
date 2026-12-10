view: orders {
  sql_table_name: raw.orders ;;

  dimension: order_id {
    primary_key: yes
    sql: ${TABLE}.order_id ;;
  }

  measure: active_customers {
    type: count_distinct
    sql: CASE WHEN ${TABLE}.order_date >= current_date - 90 THEN ${TABLE}.customer_id END ;;
    description: "Customers with an order in the last 90 days."
  }
}
