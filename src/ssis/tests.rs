use super::*;
use crate::plan::{Flow, Pipeline, Task};

const SALES: &str = include_str!("../../tests/fixtures/ssis_project/LoadSales.dtsx");
const CUSTOMERS: &str = include_str!("../../tests/fixtures/ssis_project/LoadCustomers.dtsx");
const WAREHOUSE: &str = include_str!("../../tests/fixtures/ssis_project/Warehouse.conmgr");

fn project() -> Plan {
    read(&[
        ("etl/LoadCustomers.dtsx".to_string(), CUSTOMERS.to_string()),
        ("etl/LoadSales.dtsx".to_string(), SALES.to_string()),
        ("etl/Warehouse.conmgr".to_string(), WAREHOUSE.to_string()),
    ])
}

fn package<'a>(plan: &'a Plan, name: &str) -> &'a Pipeline {
    plan.pipelines
        .iter()
        .find(|p| p.name == name)
        .unwrap_or_else(|| panic!("no package {name}: {:?}", plan.warnings))
}

fn task<'a>(plan: &'a Plan, package_name: &str, name: &str) -> &'a Task {
    package(plan, package_name)
        .tasks
        .iter()
        .find(|t| t.name == name)
        .unwrap_or_else(|| panic!("no task {name}"))
}

fn sales_flow(plan: &Plan) -> &Flow {
    &task(plan, "LoadSales", "Load Sales").flows[0]
}

#[test]
fn a_package_is_a_pipeline_of_its_executables_ordered_by_precedence_constraints() {
    let plan = project();
    assert_eq!(plan.pipelines.len(), 2);
    let p = package(&plan, "LoadSales");
    assert_eq!(p.system, "ssis");
    let names: Vec<_> = p.tasks.iter().map(|t| t.name.as_str()).collect();
    assert_eq!(names, ["Truncate Target", "Load Sales", "Refresh Summary"]);
    assert_eq!(
        task(&plan, "LoadSales", "Load Sales").depends_on[0].task,
        "Truncate Target"
    );
    assert_eq!(
        task(&plan, "LoadSales", "Load Sales").depends_on[0].on,
        ["Success"]
    );
    assert_eq!(
        task(&plan, "LoadSales", "Refresh Summary").depends_on[0].task,
        "Load Sales"
    );
}

#[test]
fn an_execute_sql_task_gives_its_t_sql() {
    let plan = project();
    let t = task(&plan, "LoadSales", "Refresh Summary");
    assert_eq!(t.sql[0].dialect, Some("tsql"));
    assert!(t.sql[0].text.starts_with("INSERT INTO mart.daily_summary"));
}

#[test]
fn the_destination_is_the_table_its_connection_manager_and_open_rowset_name() {
    let plan = project();
    let flow = sales_flow(&plan);
    assert_eq!(flow.target.parts, ["sales", "mart", "segment_revenue"]);
    let names: Vec<_> = flow.columns.iter().map(|c| c.name.as_str()).collect();
    assert_eq!(names, ["segment", "revenue", "order_count"]);
}

#[test]
fn a_source_sql_command_is_a_query_table_in_t_sql() {
    let plan = project();
    let flow = sales_flow(&plan);
    let query = flow
        .reads
        .iter()
        .find(|t| t.kind == "query")
        .expect("query");
    assert_eq!(query.dialect, Some("tsql"));
    assert!(query.sql.as_deref().unwrap().contains("FROM dbo.orders o"));
}

#[test]
fn a_column_is_followed_through_derived_column_and_aggregate_by_lineage_id() {
    let plan = project();
    let flow = sales_flow(&plan);
    let revenue = flow.columns.iter().find(|c| c.name == "revenue").unwrap();
    assert_eq!(revenue.transform, "transformed");
    assert_eq!(
        revenue.expression.as_deref(),
        Some("SUM(\u{1}0\u{2} * \u{1}1\u{2})")
    );
    let read: Vec<_> = revenue.reads.iter().map(|r| r.column.as_str()).collect();
    assert_eq!(read, ["price", "qty"]);
    assert_eq!(flow.reads[revenue.reads[0].table].kind, "query");
}

#[test]
fn a_lookup_s_copied_column_reads_the_reference_table_and_its_join_key_decides_rows() {
    let plan = project();
    let flow = sales_flow(&plan);
    let segment = flow.columns.iter().find(|c| c.name == "segment").unwrap();
    assert_eq!(segment.transform, "direct");
    let table = &flow.reads[segment.reads[0].table];
    assert_eq!(segment.reads[0].column, "segment");
    assert!(table.parts.join(".").contains("dim_customer"), "{table:?}");
    let keys: Vec<_> = flow
        .references
        .iter()
        .map(|r| (flow.reads[r.table].kind, r.column.as_str()))
        .collect();
    assert!(keys.iter().any(|(_, c)| *c == "customer_id"), "{keys:?}");
    assert!(keys.iter().any(|(_, c)| *c == "id"), "{keys:?}");
}

#[test]
fn count_all_has_a_formula_and_no_reads() {
    let plan = project();
    let orders = sales_flow(&plan)
        .columns
        .iter()
        .find(|c| c.name == "order_count")
        .unwrap()
        .clone();
    assert_eq!(orders.expression.as_deref(), Some("COUNT(*)"));
    assert!(orders.reads.is_empty());
}

#[test]
fn a_project_connection_manager_names_the_database_of_a_package_that_uses_it() {
    let plan = project();
    let flow = &task(&plan, "LoadCustomers", "Load Customers").flows[0];
    assert_eq!(flow.target.parts, ["dw", "dim", "customer"]);
    assert_eq!(flow.reads[0].parts, ["dw", "dbo", "customers"]);
}

#[test]
fn a_script_component_is_opaque_a_warning_naming_its_columns_and_its_outputs_read_all_inputs() {
    let plan = project();
    let t = task(&plan, "LoadCustomers", "Load Customers");
    let warning = t
        .warnings
        .iter()
        .find(|w| w.contains("Clean Names"))
        .expect("warning");
    assert!(warning.contains("Script Component"), "{warning}");
    assert!(
        warning.contains("name, email") && warning.contains("name_clean"),
        "{warning}"
    );
    let flow = &t.flows[0];
    let id = flow.columns.iter().find(|c| c.name == "id").unwrap();
    assert_eq!(id.transform, "direct");
    let name = flow.columns.iter().find(|c| c.name == "name").unwrap();
    assert_eq!(name.expression, None);
    let read: Vec<_> = name.reads.iter().map(|r| r.column.as_str()).collect();
    assert_eq!(read, ["name", "email"]);
}

#[test]
fn a_dtd_is_refused_so_no_entity_is_expanded_or_fetched() {
    let hostile = "<?xml version=\"1.0\"?><!DOCTYPE x [<!ENTITY a SYSTEM \"file:///etc/passwd\"><!ENTITY b \"&a;&a;\">]>\
        <DTS:Executable xmlns:DTS=\"www.microsoft.com/SqlServer/Dts\" DTS:ObjectName=\"&b;\"/>";
    let plan = read(&[("x.dtsx".to_string(), hostile.to_string())]);
    assert!(plan.pipelines.is_empty());
    assert!(plan.warnings[0].contains("DTD"), "{:?}", plan.warnings);
}

#[test]
fn a_billion_laughs_document_costs_nothing() {
    let mut doc = String::from("<?xml version=\"1.0\"?><!DOCTYPE lolz [<!ENTITY l0 \"lol\">");
    for i in 1..10 {
        doc.push_str(&format!(
            "<!ENTITY l{i} \"{}\">",
            format!("&l{};", i - 1).repeat(10)
        ));
    }
    doc.push_str("]><r>&l9;</r>");
    let plan = read(&[("x.dtsx".to_string(), doc)]);
    assert!(plan.pipelines.is_empty());
    assert!(!plan.warnings.is_empty());
}

#[test]
fn elements_nested_very_deeply_and_a_file_that_is_too_large_are_warnings() {
    let deep = format!("{}{}", "<a>".repeat(200_000), "</a>".repeat(200_000));
    // The tree is read without recursion, and a package that holds nothing has no tasks.
    let plan = read(&[("x.dtsx".to_string(), deep)]);
    assert!(plan.pipelines.iter().all(|p| p.tasks.is_empty()));
    let large = " ".repeat(MAX_BYTES + 1);
    let plan = read(&[("y.dtsx".to_string(), large)]);
    assert!(plan.warnings[0].contains("not read"), "{:?}", plan.warnings);
}

#[test]
fn an_expression_nested_deeply_is_refused() {
    let nested = format!("{}1{}", "(".repeat(100_000), ")".repeat(100_000));
    let xml = SALES.replace(
        "== \"late\" ? 1 : 0",
        &format!("== \"late\" ? {nested} : 0"),
    );
    let plan = read(&[("p/A.dtsx".to_string(), xml)]);
    assert_eq!(plan.pipelines.len(), 1);
}

#[test]
fn only_ssis_files_are_taken() {
    for taken in [
        "a/Load.dtsx",
        "a/Warehouse.conmgr",
        "a/Project.dtproj",
        "A/B.DTSX",
    ] {
        assert!(is_ssis_file(taken), "{taken}");
    }
    assert!(!is_ssis_file("a/b.xml"));
}

#[test]
fn many_packages_are_read_in_time_linear_in_their_number() {
    let build = |count: usize| -> Vec<(String, String)> {
        (0..count)
            .map(|i| {
                (
                    format!("p/P{i}.dtsx"),
                    SALES.replace("LoadSales", &format!("P{i}")),
                )
            })
            .collect()
    };
    let time = |count: usize| {
        let files = build(count);
        (0..3)
            .map(|_| {
                let started = std::time::Instant::now();
                let plan = read(&files);
                let elapsed = started.elapsed();
                assert_eq!(plan.pipelines.len(), count);
                elapsed
            })
            .min()
            .unwrap()
            .as_secs_f64()
    };
    let (small, large) = (time(20), time(200));
    assert!(large < small * 30.0, "{small} s, then {large} s");
}
