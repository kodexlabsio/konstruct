use serde_json::json;

use super::*;
use crate::plan::{Plan, Table, Task};

fn files(list: &[(&str, serde_json::Value)]) -> Vec<(String, String)> {
    list.iter()
        .map(|(p, v)| ((*p).to_string(), v.to_string()))
        .collect()
}

fn sql_dataset(name: &str, schema: &str, table: &str) -> serde_json::Value {
    json!({"name": name, "properties": {
        "linkedServiceName": {"referenceName": "Warehouse", "type": "LinkedServiceReference"},
        "type": "AzureSqlTable",
        "typeProperties": {"schema": schema, "table": table}}})
}

fn warehouse() -> serde_json::Value {
    json!({"name": "Warehouse", "properties": {"type": "AzureSqlDatabase", "typeProperties": {
        "connectionString": "Data Source=tcp:srv.database.windows.net;Initial Catalog=sales;Integrated Security=False"}}})
}

fn dataset_ref(name: &str) -> serde_json::Value {
    json!({"referenceName": name, "type": "DatasetReference"})
}

fn task<'a>(plan: &'a Plan, pipeline: &str, name: &str) -> &'a Task {
    let p = plan
        .pipelines
        .iter()
        .find(|p| p.name == pipeline)
        .expect("pipeline");
    p.tasks.iter().find(|t| t.name == name).unwrap_or_else(|| {
        panic!(
            "no task {name} in {:?}",
            p.tasks.iter().map(|t| &t.name).collect::<Vec<_>>()
        )
    })
}

fn copy_pipeline(translator: serde_json::Value) -> Vec<(String, String)> {
    files(&[
        ("factory/linkedService/Warehouse.json", warehouse()),
        (
            "factory/dataset/raw_orders.json",
            sql_dataset("raw_orders", "raw", "orders"),
        ),
        (
            "factory/dataset/stg_orders.json",
            sql_dataset("stg_orders", "staging", "orders"),
        ),
        (
            "factory/pipeline/load.json",
            json!({"name": "load", "properties": {"activities": [{
                "name": "CopyOrders", "type": "Copy",
                "typeProperties": {"source": {"type": "AzureSqlSource"}, "sink": {"type": "AzureSqlSink"}, "translator": translator},
                "inputs": [dataset_ref("raw_orders")], "outputs": [dataset_ref("stg_orders")]}]}}),
        ),
    ])
}

#[test]
fn a_copy_activity_maps_each_column_of_its_translator() {
    let plan = read(&copy_pipeline(
        json!({"type": "TabularTranslator", "mappings": [
        {"source": {"name": "id"}, "sink": {"name": "order_id"}},
        {"source": {"name": "amt"}, "sink": {"name": "amount"}}]}),
    ));
    let flow = &task(&plan, "load", "CopyOrders").flows[0];
    assert_eq!(flow.target.parts, ["sales", "staging", "orders"]);
    assert_eq!(flow.reads[0].parts, ["sales", "raw", "orders"]);
    assert_eq!(flow.columns.len(), 2);
    assert_eq!(flow.columns[0].name, "order_id");
    assert_eq!(flow.columns[0].reads[0].column, "id");
    assert_eq!(flow.columns[0].transform, "direct");
    assert!(!flow.auto_map);
}

#[test]
fn a_copy_activity_without_a_mapping_maps_the_columns_by_name_once_they_are_known() {
    let plan = read(&copy_pipeline(serde_json::Value::Null));
    let flow = &task(&plan, "load", "CopyOrders").flows[0];
    assert!(flow.auto_map);
    assert!(flow.columns.is_empty());
}

#[test]
fn a_copy_activity_maps_the_columns_a_dataset_declares_by_name() {
    let mut raw = sql_dataset("raw_orders", "raw", "orders");
    raw["properties"]["schema"] = json!([{"name": "id"}, {"name": "amt"}]);
    let mut list = copy_pipeline(serde_json::Value::Null);
    list[1] = (
        "factory/dataset/raw_orders.json".to_string(),
        raw.to_string(),
    );
    let flow = &task(&read(&list), "load", "CopyOrders").flows[0].clone();
    assert!(!flow.auto_map);
    assert_eq!(
        flow.columns
            .iter()
            .map(|c| c.name.as_str())
            .collect::<Vec<_>>(),
        ["id", "amt"]
    );
}

#[test]
fn a_mapping_that_is_built_at_run_time_is_a_warning_and_keeps_the_tables() {
    let plan = read(&copy_pipeline(
        json!({"value": "@json(activity('Lookup').output.mapping)", "type": "Expression"}),
    ));
    let t = task(&plan, "load", "CopyOrders");
    assert!(
        t.warnings
            .iter()
            .any(|w| w.contains("column mapping is built at run time")),
        "{:?}",
        t.warnings
    );
    assert_eq!(t.flows[0].target.parts, ["sales", "staging", "orders"]);
    assert!(t.flows[0].columns.is_empty());
    assert!(!t.flows[0].auto_map);
}

#[test]
fn a_copy_activity_with_a_query_reads_its_rows_from_the_query() {
    let mut list = copy_pipeline(
        json!({"mappings": [{"source": {"name": "total"}, "sink": {"name": "amount"}}]}),
    );
    let mut pipeline: serde_json::Value = serde_json::from_str(&list[3].1).unwrap();
    pipeline["properties"]["activities"][0]["typeProperties"]["source"]["sqlReaderQuery"] =
        json!("SELECT id, SUM(amt) AS total FROM raw.orders GROUP BY id");
    list[3].1 = pipeline.to_string();
    let flow = &task(&read(&list), "load", "CopyOrders").flows[0].clone();
    assert_eq!(flow.reads[0].kind, "query");
    assert_eq!(flow.reads[0].dialect, Some("tsql"));
    assert!(flow.reads[0].sql.as_deref().unwrap().contains("SUM(amt)"));
}

#[test]
fn a_dataset_parameter_resolves_through_pipeline_parameter_defaults() {
    let param_dataset = json!({"name": "ds", "properties": {
        "linkedServiceName": {"referenceName": "Warehouse"}, "type": "AzureSqlTable",
        "parameters": {"table": {"type": "string"}},
        "typeProperties": {"schema": "raw", "table": {"value": "@dataset().table", "type": "Expression"}}}});
    let pipeline = |default: serde_json::Value| {
        let mut parameters = json!({});
        if !default.is_null() {
            parameters = json!({"t": {"type": "string", "defaultValue": default}});
        }
        json!({"name": "p", "properties": {"parameters": parameters, "activities": [{
            "name": "C", "type": "Copy",
            "typeProperties": {"source": {"type": "AzureSqlSource"}, "sink": {"type": "AzureSqlSink"}},
            "inputs": [{"referenceName": "ds", "type": "DatasetReference",
                        "parameters": {"table": {"value": "@concat(pipeline().parameters.t, '_v2')", "type": "Expression"}}}],
            "outputs": [dataset_ref("ds2")]}]}})
    };
    let base = |default| {
        files(&[
            ("f/linkedService/Warehouse.json", warehouse()),
            ("f/dataset/ds.json", param_dataset.clone()),
            ("f/dataset/ds2.json", sql_dataset("ds2", "out", "t")),
            ("f/pipeline/p.json", pipeline(default)),
        ])
    };
    let plan = read(&base(json!("orders")));
    assert_eq!(
        task(&plan, "p", "C").flows[0].reads[0].parts,
        ["sales", "raw", "orders_v2"]
    );
    let plan = read(&base(serde_json::Value::Null));
    let t = task(&plan, "p", "C");
    assert!(t.flows.is_empty());
    assert!(
        t.warnings[0].contains("source: dataset ds: table is not a literal"),
        "{:?}",
        t.warnings
    );
    assert!(
        t.warnings[0].contains("has no default value"),
        "{:?}",
        t.warnings
    );
}

#[test]
fn a_foreach_over_a_literal_list_reads_each_item() {
    let ds = json!({"name": "ds", "properties": {
        "linkedServiceName": {"referenceName": "Warehouse"}, "type": "AzureSqlTable",
        "parameters": {"table": {"type": "string"}},
        "typeProperties": {"schema": "raw", "table": {"value": "@dataset().table", "type": "Expression"}}}});
    let sink = json!({"name": "sink", "properties": {
        "linkedServiceName": {"referenceName": "Warehouse"}, "type": "AzureSqlTable",
        "parameters": {"table": {"type": "string"}},
        "typeProperties": {"schema": "stg", "table": {"value": "@dataset().table", "type": "Expression"}}}});
    let by = |name| {
        json!({"referenceName": name, "type": "DatasetReference",
        "parameters": {"table": {"value": "@item().name", "type": "Expression"}}})
    };
    let list = files(&[
        ("f/linkedService/Warehouse.json", warehouse()),
        ("f/dataset/ds.json", ds),
        ("f/dataset/sink.json", sink),
        (
            "f/pipeline/p.json",
            json!({"name": "p", "properties": {
            "parameters": {"tables": {"type": "array", "defaultValue": [{"name": "a"}, {"name": "b"}]}},
            "activities": [{"name": "Each", "type": "ForEach", "typeProperties": {
                "items": {"value": "@pipeline().parameters.tables", "type": "Expression"},
                "activities": [{"name": "Inner", "type": "Copy",
                    "typeProperties": {"source": {"type": "AzureSqlSource"}, "sink": {"type": "AzureSqlSink"}},
                    "inputs": [by("ds")], "outputs": [by("sink")]}]}}]}}),
        ),
    ]);
    let plan = read(&list);
    let inner = task(&plan, "p", "Inner");
    assert_eq!(inner.parent.as_deref(), Some("Each"));
    let targets: Vec<_> = inner
        .flows
        .iter()
        .map(|f| f.target.parts.join("."))
        .collect();
    assert_eq!(targets, ["sales.stg.a", "sales.stg.b"]);
}

#[test]
fn a_foreach_over_a_list_built_at_run_time_warns_for_the_item_it_cannot_read() {
    let list = files(&[
        ("f/linkedService/Warehouse.json", warehouse()),
        (
            "f/dataset/raw_orders.json",
            json!({"name": "raw_orders", "properties": {
            "linkedServiceName": {"referenceName": "Warehouse"}, "type": "AzureSqlTable",
            "typeProperties": {"schema": "raw", "table": {"value": "@item().name", "type": "Expression"}}}}),
        ),
        ("f/dataset/out.json", sql_dataset("out", "o", "t")),
        (
            "f/pipeline/p.json",
            json!({"name": "p", "properties": {"activities": [
            {"name": "Each", "type": "ForEach", "typeProperties": {
                "items": {"value": "@activity('Lookup').output.value", "type": "Expression"},
                "activities": [{"name": "Inner", "type": "Copy",
                    "typeProperties": {"source": {}, "sink": {}},
                    "inputs": [dataset_ref("raw_orders")], "outputs": [dataset_ref("out")]}]}}]}}),
        ),
    ]);
    let plan = read(&list);
    let inner = task(&plan, "p", "Inner");
    assert!(
        inner
            .warnings
            .iter()
            .any(|w| w.contains("`item()` is not a literal here")),
        "{:?}",
        inner.warnings
    );
    assert!(inner.flows.is_empty());
    assert_eq!(inner.writes[0].parts, ["sales", "o", "t"]);
}

fn dataflow_factory(script: &[&str], extra: serde_json::Value) -> Vec<(String, String)> {
    let mut sources = json!([
        {"name": "Orders", "dataset": dataset_ref("raw_orders")},
        {"name": "Customers", "dataset": dataset_ref("raw_customers")}]);
    if let Some(s) = extra.get("sources") {
        sources = s.clone();
    }
    files(&[
        ("f/linkedService/Warehouse.json", warehouse()),
        (
            "f/dataset/raw_orders.json",
            sql_dataset("raw_orders", "raw", "orders"),
        ),
        (
            "f/dataset/raw_customers.json",
            sql_dataset("raw_customers", "raw", "customers"),
        ),
        (
            "f/dataset/mart_sales.json",
            sql_dataset("mart_sales", "mart", "sales"),
        ),
        (
            "f/dataflow/sales.json",
            json!({"name": "sales", "properties": {"type": "MappingDataFlow", "typeProperties": {
            "sources": sources,
            "sinks": [{"name": "Out", "dataset": dataset_ref("mart_sales")}],
            "scriptLines": script}}}),
        ),
        (
            "f/pipeline/p.json",
            json!({"name": "p", "properties": {"activities": [{
            "name": "Run", "type": "ExecuteDataFlow",
            "typeProperties": {"dataflow": {"referenceName": "sales", "type": "DataFlowReference"}}}]}}),
        ),
    ])
}

const SALES: [&str; 8] = [
    "source(output(id as integer, customer_id as integer, price as decimal(10,2), qty as integer, status as string),",
    "     allowSchemaDrift: false) ~> Orders",
    "source(output(id as integer, name as string, country as string), allowSchemaDrift: false) ~> Customers",
    "Orders derive(total = price * qty, label = iif(status == 'x', 'late', 'ok')) ~> Totals",
    "Totals, Customers join(Totals@customer_id == Customers@id, joinType:'inner', matchType:'exact') ~> Joined",
    "Joined filter(qty > 0) ~> Positive",
    "Positive aggregate(groupBy(country), revenue = sum(total), orders = count()) ~> ByCountry",
    "ByCountry sink(allowSchemaDrift: false, input(country as string, revenue as decimal(10,2)), format: 'table') ~> Out",
];

#[test]
fn a_data_flow_derives_joins_filters_and_aggregates_with_composed_formulas() {
    let plan = read(&dataflow_factory(&SALES, json!({})));
    let t = task(&plan, "p", "Run");
    assert!(t.warnings.is_empty(), "{:?}", t.warnings);
    let flow = &t.flows[0];
    assert_eq!(flow.target.parts, ["sales", "mart", "sales"]);
    let col = |name: &str| {
        flow.columns
            .iter()
            .find(|c| c.name == name)
            .unwrap_or_else(|| panic!("{name}"))
    };
    let country = col("country");
    assert_eq!(country.transform, "direct");
    assert_eq!(
        flow.reads[country.reads[0].table].parts,
        ["sales", "raw", "customers"]
    );
    let revenue = col("revenue");
    assert_eq!(revenue.transform, "transformed");
    assert_eq!(
        revenue.expression.as_deref(),
        Some("SUM(\u{1}0\u{2} * \u{1}1\u{2})")
    );
    let names: Vec<_> = revenue.reads.iter().map(|r| r.column.as_str()).collect();
    assert_eq!(names, ["price", "qty"]);
    assert_eq!(col("orders").expression.as_deref(), Some("COUNT(*)"));
    assert!(col("orders").reads.is_empty());
    // The join key and the filter decide which rows reach the target.
    let decided: Vec<_> = flow.references.iter().map(|r| r.column.as_str()).collect();
    for expected in ["customer_id", "id", "qty"] {
        assert!(decided.contains(&expected), "{decided:?}");
    }
}

#[test]
fn a_derived_column_goes_through_to_the_sink_with_its_formula() {
    let script = [
        "source(output(price as decimal(10,2), qty as integer, status as string)) ~> Orders",
        "Orders derive(total = price * qty, label = iif(status == 'x', 'late', 'ok'), n = toInteger(qty), full = status + '-' + toString(qty)) ~> D",
        "D sink(input(total as decimal)) ~> Out",
    ];
    let plan = read(&dataflow_factory(
        &script,
        json!({"sources": [{"name": "Orders", "dataset": dataset_ref("raw_orders")}]}),
    ));
    let flow = &task(&plan, "p", "Run").flows[0];
    let get = |n: &str| {
        flow.columns
            .iter()
            .find(|c| c.name == n)
            .unwrap()
            .expression
            .clone()
    };
    assert_eq!(get("total").as_deref(), Some("\u{1}0\u{2} * \u{1}1\u{2}"));
    assert_eq!(
        get("label").as_deref(),
        Some("CASE WHEN (\u{1}0\u{2} = 'x') THEN 'late' ELSE 'ok' END")
    );
    assert_eq!(get("n").as_deref(), Some("CAST(\u{1}0\u{2} AS INT)"));
    assert_eq!(
        get("full").as_deref(),
        Some("(\u{1}0\u{2} || '-') || CAST(\u{1}1\u{2} AS VARCHAR)")
    );
}

#[test]
fn schema_drift_reads_a_column_the_script_never_declared() {
    let script = [
        "source(allowSchemaDrift: true, validateSchema: false) ~> Orders",
        "Orders derive(total = price * 2) ~> D",
        "D sink(allowSchemaDrift: true, input(total as decimal, id as integer)) ~> Out",
    ];
    let plan = read(&dataflow_factory(
        &script,
        json!({"sources": [{"name": "Orders", "dataset": dataset_ref("raw_orders")}]}),
    ));
    let flow = &task(&plan, "p", "Run").flows[0];
    let total = flow.columns.iter().find(|c| c.name == "total").unwrap();
    assert_eq!(total.reads[0].column, "price");
    let id = flow.columns.iter().find(|c| c.name == "id").unwrap();
    assert_eq!(id.reads[0].column, "id");
    assert_eq!(id.transform, "direct");
}

#[test]
fn select_renames_and_union_keeps_the_reads_of_both_sides() {
    let script = [
        "source(output(id as integer, amt as decimal)) ~> Orders",
        "source(output(id as integer, amt as decimal)) ~> Customers",
        "Orders select(mapColumn(order_id = id, amount = amt)) ~> A",
        "Customers select(mapColumn(order_id = id, amount = amt)) ~> B",
        "A, B union(byName: true) ~> U",
        "U sink(input(order_id as integer)) ~> Out",
    ];
    let plan = read(&dataflow_factory(&script, json!({})));
    let flow = &task(&plan, "p", "Run").flows[0];
    let order_id = flow.columns.iter().find(|c| c.name == "order_id").unwrap();
    assert_eq!(order_id.reads.len(), 2);
    let tables: Vec<_> = order_id
        .reads
        .iter()
        .map(|r| flow.reads[r.table].parts.join("."))
        .collect();
    assert_eq!(tables, ["sales.raw.orders", "sales.raw.customers"]);
}

#[test]
fn a_pattern_rule_and_an_expression_that_is_not_read_are_warnings() {
    let script = [
        "source(output(id as integer, amt as decimal)) ~> Orders",
        "Orders derive(each(match(type=='string'), $$ = trim($$)), x = amt -> 2, y = amt * 2) ~> D",
        "D sink(input(id as integer)) ~> Out",
    ];
    let plan = read(&dataflow_factory(
        &script,
        json!({"sources": [{"name": "Orders", "dataset": dataset_ref("raw_orders")}]}),
    ));
    let t = task(&plan, "p", "Run");
    assert!(
        t.warnings
            .iter()
            .any(|w| w.contains("a pattern rule is not followed")),
        "{:?}",
        t.warnings
    );
    let flow = &t.flows[0];
    assert!(
        flow.columns
            .iter()
            .any(|c| c.name == "y" && c.expression.is_some())
    );
}

#[test]
fn a_source_query_becomes_a_query_table() {
    let script = [
        "source(output(id as integer), query: 'select id from dbo.legacy', format: 'query') ~> Orders",
        "Orders sink(input(id as integer)) ~> Out",
    ];
    let plan = read(&dataflow_factory(
        &script,
        json!({"sources": [{"name": "Orders", "dataset": dataset_ref("raw_orders")}]}),
    ));
    let flow = &task(&plan, "p", "Run").flows[0];
    assert_eq!(flow.reads[0].kind, "query");
    assert_eq!(
        flow.reads[0].sql.as_deref(),
        Some("select id from dbo.legacy")
    );
    assert_eq!(flow.columns[0].reads[0].column, "id");
}

#[test]
fn a_script_that_is_not_read_is_a_warning_of_its_activity() {
    let plan = read(&dataflow_factory(
        &["source(output(id as integer)", "~> Orders"],
        json!({}),
    ));
    let t = task(&plan, "p", "Run");
    assert!(t.flows.is_empty());
    assert!(
        t.warnings[0].contains("script is not read"),
        "{:?}",
        t.warnings
    );
}

#[test]
fn data_flow_parameters_with_literal_defaults_are_literals() {
    let script = [
        "parameters{ region as string ('EU') }",
        "source(output(id as integer, region as string)) ~> Orders",
        "Orders derive(is_home = region == $region) ~> D",
        "D sink(input(is_home as boolean)) ~> Out",
    ];
    let plan = read(&dataflow_factory(
        &script,
        json!({"sources": [{"name": "Orders", "dataset": dataset_ref("raw_orders")}]}),
    ));
    let flow = &task(&plan, "p", "Run").flows[0];
    let home = flow.columns.iter().find(|c| c.name == "is_home").unwrap();
    assert_eq!(home.expression.as_deref(), Some("\u{1}0\u{2} = 'EU'"));
}

#[test]
fn script_stored_procedure_notebook_and_execute_pipeline_activities_are_tasks() {
    let list = files(&[
        ("f/linkedService/Warehouse.json", warehouse()),
        (
            "f/pipeline/etl.json",
            json!({"name": "etl", "properties": {"folder": {"name": "daily"}, "activities": [
            {"name": "Build", "type": "Script", "linkedServiceName": {"referenceName": "Warehouse"},
             "typeProperties": {"scripts": [{"type": "NonQuery", "text": "INSERT INTO mart.s SELECT id FROM raw.o"}]}},
            {"name": "Proc", "type": "SqlServerStoredProcedure", "dependsOn": [{"activity": "Build", "dependencyConditions": ["Succeeded"]}],
             "typeProperties": {"storedProcedureName": "[dbo].[usp_refresh]"}},
            {"name": "Nb", "type": "DatabricksNotebook", "dependsOn": [{"activity": "Proc", "dependencyConditions": ["Failed", "Succeeded"]}],
             "typeProperties": {"notebookPath": "/Shared/enrich"}},
            {"name": "Sub", "type": "ExecutePipeline", "typeProperties": {"pipeline": {"referenceName": "child", "type": "PipelineReference"}}}]}}),
        ),
        (
            "f/pipeline/child.json",
            json!({"name": "child", "properties": {"activities": []}}),
        ),
    ]);
    let plan = read(&list);
    let build = task(&plan, "etl", "Build");
    assert_eq!(build.sql[0].dialect, Some("tsql"));
    assert!(build.sql[0].text.starts_with("INSERT INTO mart.s"));
    assert_eq!(
        task(&plan, "etl", "Proc").procedure.as_deref(),
        Some("[dbo].[usp_refresh]")
    );
    assert_eq!(task(&plan, "etl", "Proc").depends_on[0].task, "Build");
    let nb = task(&plan, "etl", "Nb");
    assert_eq!(nb.notebook.as_deref(), Some("/Shared/enrich"));
    assert_eq!(nb.depends_on[0].on, ["Failed", "Succeeded"]);
    assert_eq!(task(&plan, "etl", "Sub").calls.as_deref(), Some("child"));
    assert_eq!(plan.pipelines[1].folder.as_deref(), Some("daily"));
}

#[test]
fn triggers_name_the_pipelines_they_start() {
    let list = files(&[
        (
            "f/pipeline/p.json",
            json!({"name": "p", "properties": {"activities": []}}),
        ),
        (
            "f/trigger/daily.json",
            json!({"name": "daily", "properties": {"type": "ScheduleTrigger",
            "typeProperties": {"recurrence": {"frequency": "Day", "interval": 1, "schedule": {"hours": [2], "minutes": [30]}}},
            "pipelines": [{"pipelineReference": {"referenceName": "p", "type": "PipelineReference"}}]}}),
        ),
        (
            "f/trigger/files.json",
            json!({"name": "files", "properties": {"type": "BlobEventsTrigger",
            "pipelines": [{"pipelineReference": {"referenceName": "p"}}]}}),
        ),
    ]);
    let plan = read(&list);
    assert_eq!(
        plan.triggers[0].schedule,
        "every 1 day at hours 2 minutes 30"
    );
    assert_eq!(plan.triggers[0].pipelines, ["p"]);
    assert_eq!(plan.triggers[1].schedule, "blobevents event");
}

#[test]
fn an_arm_template_holds_the_same_resources() {
    let arm = json!({"$schema": "x", "resources": [
        {"name": "[concat(parameters('factoryName'), '/Warehouse')]", "type": "Microsoft.DataFactory/factories/linkedServices",
         "properties": warehouse()["properties"].clone()},
        {"name": "[concat(parameters('factoryName'), '/raw_orders')]", "type": "Microsoft.DataFactory/factories/datasets",
         "properties": sql_dataset("raw_orders", "raw", "orders")["properties"].clone()},
        {"name": "[concat(parameters('factoryName'), '/out')]", "type": "Microsoft.DataFactory/factories/datasets",
         "properties": sql_dataset("out", "o", "t")["properties"].clone()},
        {"name": "[concat(parameters('factoryName'), '/arm_pipe')]", "type": "Microsoft.DataFactory/factories/pipelines",
         "properties": {"activities": [{"name": "C", "type": "Copy",
            "typeProperties": {"source": {}, "sink": {}, "translator": {"mappings": [{"source": {"name": "a"}, "sink": {"name": "b"}}]}},
            "inputs": [dataset_ref("raw_orders")], "outputs": [dataset_ref("out")]}]}}]});
    let plan = read(&files(&[("arm/ARMTemplateForFactory.json", arm)]));
    let flow = &task(&plan, "arm_pipe", "C").flows[0];
    assert_eq!(flow.columns[0].name, "b");
    assert_eq!(plan.pipelines[0].system, "adf");
}

#[test]
fn a_synapse_workspace_and_a_fabric_item_are_told_by_what_they_hold() {
    let synapse = files(&[(
        "synapse/pipeline/p.json",
        json!({"name": "p", "properties": {"activities": [
        {"name": "Nb", "type": "SynapseNotebook", "typeProperties": {"notebook": {"referenceName": "prep", "type": "NotebookReference"}}}]}}),
    )]);
    let plan = read(&synapse);
    assert_eq!(plan.pipelines[0].system, "synapse");
    assert_eq!(task(&plan, "p", "Nb").notebook.as_deref(), Some("prep"));

    let fabric = files(&[(
        "ws/Daily.DataPipeline/pipeline-content.json",
        json!({"properties": {"activities": [{
            "name": "C", "type": "Copy",
            "typeProperties": {
                "source": {"type": "AzureSqlSource", "datasetSettings": {"type": "AzureSqlTable", "typeProperties": {"schema": "dbo", "table": "orders", "database": "sales"}}},
                "sink": {"type": "LakehouseTableSink", "datasetSettings": {"type": "LakehouseTable", "typeProperties": {"schema": "dbo", "table": "orders_bronze"}}},
                "translator": {"type": "TabularTranslator", "mappings": [{"source": {"name": "id"}, "sink": {"name": "id"}}]}}}]}}),
    )]);
    let plan = read(&fabric);
    assert_eq!(plan.pipelines[0].system, "fabric");
    assert_eq!(plan.pipelines[0].name, "Daily");
    let flow = &task(&plan, "Daily", "C").flows[0];
    assert_eq!(flow.reads[0].parts, ["sales", "dbo", "orders"]);
    assert_eq!(flow.target.parts, ["dbo", "orders_bronze"]);
}

#[test]
fn file_datasets_are_files_of_their_storage_account() {
    let list = files(&[
        (
            "f/linkedService/lake.json",
            json!({"name": "lake", "properties": {"type": "AzureBlobFS", "typeProperties": {"url": "https://acct.dfs.core.windows.net/"}}}),
        ),
        (
            "f/dataset/csv.json",
            json!({"name": "csv", "properties": {"linkedServiceName": {"referenceName": "lake"}, "type": "DelimitedText",
            "typeProperties": {"location": {"type": "AzureBlobFSLocation", "fileSystem": "raw", "folderPath": "sales/2024", "fileName": "orders.csv"}}}}),
        ),
        ("f/dataset/out.json", sql_dataset("out", "stg", "orders")),
        ("f/linkedService/Warehouse.json", warehouse()),
        (
            "f/pipeline/p.json",
            json!({"name": "p", "properties": {"activities": [{
            "name": "C", "type": "Copy", "typeProperties": {"source": {}, "sink": {}, "translator": {"mappings": [{"source": {"name": "Prop_0"}, "sink": {"name": "id"}}]}},
            "inputs": [dataset_ref("csv")], "outputs": [dataset_ref("out")]}]}}),
        ),
    ]);
    let plan = read(&list);
    let source: &Table = &task(&plan, "p", "C").flows[0].reads[0];
    assert_eq!(source.kind, "file");
    assert_eq!(
        source.parts,
        [
            "adls_gen2",
            "acct.dfs.core.windows.net",
            "raw/sales/2024/orders.csv"
        ]
    );
}

// Hostile input.

#[test]
fn json_nested_past_the_parser_s_limit_is_a_warning_not_a_crash() {
    let deep = format!("{}{}", "[".repeat(100_000), "]".repeat(100_000));
    let plan = read(&[("f/pipeline/p.json".to_string(), deep)]);
    // A walked file that is not a resource of a factory is not the factory's to complain of.
    assert!(
        plan.pipelines.is_empty() && plan.warnings.is_empty(),
        "{plan:?}"
    );
}

#[test]
fn a_file_larger_than_the_limit_is_not_read() {
    let big = format!(
        "{{\"name\":\"p\",\"properties\":{{\"description\":\"{}\"}}}}",
        "x".repeat(MAX_BYTES + 1)
    );
    let plan = read(&[("f/pipeline/p.json".to_string(), big)]);
    assert!(
        plan.pipelines.is_empty() && plan.warnings.is_empty(),
        "{plan:?}"
    );
}

#[test]
fn an_expression_nested_deeply_is_refused_not_overflowed() {
    let nested = format!("@{}1{}", "concat(".repeat(100_000), ")".repeat(100_000));
    let ds = json!({"name": "ds", "properties": {"linkedServiceName": {"referenceName": "Warehouse"}, "type": "AzureSqlTable",
        "typeProperties": {"schema": "s", "table": {"value": nested, "type": "Expression"}}}});
    let list = files(&[
        ("f/linkedService/Warehouse.json", warehouse()),
        ("f/dataset/ds.json", ds),
        (
            "f/pipeline/p.json",
            json!({"name": "p", "properties": {"activities": [{"name": "C", "type": "Copy",
            "typeProperties": {"source": {}, "sink": {}}, "inputs": [dataset_ref("ds")], "outputs": [dataset_ref("ds")]}]}}),
        ),
    ]);
    let plan = read(&list);
    assert!(
        task(&plan, "p", "C").warnings[0].contains("nests too deeply"),
        "{:?}",
        task(&plan, "p", "C").warnings
    );
}

#[test]
fn a_data_flow_expression_nested_deeply_is_refused_not_overflowed() {
    let nested = format!("{}1{}", "(".repeat(100_000), ")".repeat(100_000));
    let script = [
        "source(output(id as integer)) ~> Orders".to_string(),
        format!("Orders derive(x = {nested}) ~> D"),
        "D sink(input(id as integer)) ~> Out".to_string(),
    ];
    let lines: Vec<&str> = script.iter().map(String::as_str).collect();
    let plan = read(&dataflow_factory(
        &lines,
        json!({"sources": [{"name": "Orders", "dataset": dataset_ref("raw_orders")}]}),
    ));
    let t = task(&plan, "p", "Run");
    assert!(
        t.warnings.iter().any(|w| w.contains("nests too deeply")),
        "{:?}",
        t.warnings
    );
}

#[test]
fn activities_nested_past_the_limit_are_a_warning() {
    let mut inner = json!({"name": "leaf", "type": "Wait"});
    for i in 0..40 {
        inner = json!({"name": format!("f{i}"), "type": "ForEach", "typeProperties": {"items": "@createArray('a')", "activities": [inner]}});
    }
    let plan = read(&files(&[(
        "f/pipeline/p.json",
        json!({"name": "p", "properties": {"activities": [inner]}}),
    )]));
    assert!(
        plan.pipelines[0]
            .warnings
            .iter()
            .any(|w| w.contains("nest more than")),
        "{:?}",
        plan.pipelines[0].warnings
    );
}

#[test]
fn a_script_of_unclosed_brackets_is_refused() {
    for script in ["source(((((", "source(output(", "x ~> y", "source() ~>"] {
        assert!(super::script::parse(script).is_err(), "{script}");
    }
}

#[test]
fn a_pipeline_with_many_activities_is_read_in_time_linear_in_their_number() {
    let build = |count: usize| {
        let activities: Vec<_> = (0..count)
            .map(|i| json!({"name": format!("a{i}"), "type": "Copy",
                "dependsOn": if i > 0 { json!([{"activity": format!("a{}", i - 1), "dependencyConditions": ["Succeeded"]}]) } else { json!([]) },
                "typeProperties": {"source": {}, "sink": {}, "translator": {"mappings": [{"source": {"name": "a"}, "sink": {"name": "b"}}]}},
                "inputs": [dataset_ref("raw_orders")], "outputs": [dataset_ref("stg_orders")]}))
            .collect();
        let mut list = copy_pipeline(serde_json::Value::Null);
        list[3] = (
            "factory/pipeline/load.json".to_string(),
            json!({"name": "load", "properties": {"activities": activities}}).to_string(),
        );
        list
    };
    let time = |count: usize| {
        let list = build(count);
        (0..3)
            .map(|_| {
                let started = std::time::Instant::now();
                let plan = read(&list);
                let elapsed = started.elapsed();
                assert_eq!(plan.pipelines[0].tasks.len(), count);
                elapsed
            })
            .min()
            .unwrap()
            .as_secs_f64()
    };
    let (small, large) = (time(500), time(5_000));
    assert!(large < small * 30.0, "{small} s, then {large} s");
}

#[test]
fn only_the_files_of_a_factory_are_taken() {
    for taken in [
        "a/pipeline/p.json",
        "x/ARMTemplateForFactory.json",
        "w/Daily.DataPipeline/pipeline-content.json",
        "a/linkedService/l.json",
    ] {
        assert!(is_factory_file(taken), "{taken}");
    }
    for left in ["package.json", "a/pipeline/readme.md", "src/data/p.json"] {
        assert!(!is_factory_file(left), "{left}");
    }
}
