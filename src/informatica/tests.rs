use super::{Export, read};

const SALES: &str = include_str!("../../tests/fixtures/informatica_export/sales_dw.xml");

fn sales() -> Export {
    read("sales_dw.xml", SALES).unwrap()
}

fn statement<'a>(export: &'a Export, target: &str) -> &'a str {
    export
        .folders
        .iter()
        .flat_map(|f| &f.mappings)
        .flat_map(|m| &m.statements)
        .find(|s| s.target == target)
        .map(|s| s.sql.as_str())
        .unwrap_or_else(|| panic!("no statement for {target}"))
}

#[test]
fn the_fixture_has_every_part() {
    let export = sales();
    assert_eq!(export.folders.len(), 1);
    let folder = &export.folders[0];
    assert_eq!(folder.name, "SALES_DW");
    assert_eq!(folder.mappings.len(), 2);
    assert_eq!(folder.sessions.len(), 2);
    assert_eq!(folder.workflows.len(), 1);
    assert_eq!(folder.mappings[0].dialect.as_deref(), Some("oracle"));
}

fn xml(body: &str) -> String {
    format!(
        "<POWERMART><REPOSITORY NAME=\"R\"><FOLDER NAME=\"F\">{body}</FOLDER></REPOSITORY></POWERMART>"
    )
}

#[test]
fn a_source_qualifier_override_is_read_as_sql() {
    let export = sales();
    let sql = statement(&export, "FCT_REGION_REVENUE");
    assert!(
        sql.contains(
            "i_sq_orders_1 (ORDER_ID, CUST_ID, STATUS, AMOUNT, TAX) AS (SELECT o.order_id"
        )
    );
    assert!(sql.contains("WHERE o.status <> 'X'"));
}

#[test]
fn a_source_filter_becomes_a_where() {
    let export = sales();
    let sql = statement(&export, "DIM_CUSTOMER");
    assert!(sql.contains("FROM SALES.CUSTOMERS AS CUSTOMERS WHERE (CUSTOMERS.REGION IS NOT NULL)"));
}

#[test]
fn an_expression_is_translated() {
    let export = sales();
    let sql = statement(&export, "DIM_CUSTOMER");
    assert!(
        sql.contains("COALESCE(LTRIM(RTRIM(i_sq_customers_0.FIRST_NAME)), '') || ' '"),
        "{sql}"
    );
    let export = sales();
    let sql = statement(&export, "FCT_REGION_REVENUE");
    assert!(sql.contains(
        "CASE i_sq_orders_1.STATUS WHEN 'P' THEN 'PAID' WHEN 'S' THEN 'SHIPPED' ELSE 'OPEN' END"
    ));
}

#[test]
fn a_filter_is_a_where() {
    let export = sales();
    let sql = statement(&export, "DIM_CUSTOMER");
    assert!(sql.contains("WHERE (i_sq_customers_0.ACTIVE_FLAG = 'Y')"));
}

#[test]
fn a_lookup_override_is_a_source_joined_to_the_rows_it_is_found_for() {
    let export = sales();
    let sql = statement(&export, "FCT_REGION_REVENUE");
    assert!(sql.contains("i_lookup_source_0 AS (SELECT cust_id, region FROM sales.customers)"));
    assert!(sql.contains(
        "LEFT JOIN i_lookup_source_0 AS lk_lkp_customer ON (lk_lkp_customer.CUST_ID = i_sq_orders_1.CUST_ID)"
    ));
    assert!(sql.contains("GROUP BY lk_lkp_customer.REGION"));
    assert!(!sql.contains("CROSS JOIN"), "{sql}");
}

#[test]
fn a_router_group_is_a_where_and_the_default_is_its_negation() {
    let export = sales();
    assert!(statement(&export, "FCT_REGION_REVENUE").contains("ELSE 'OPEN' END = 'PAID')"));
    assert!(statement(&export, "ORDERS_OPEN").contains("WHERE NOT ((CASE i_sq_orders_1.STATUS"));
}

#[test]
fn an_aggregator_groups_by_its_group_ports() {
    let export = sales();
    let sql = statement(&export, "FCT_REGION_REVENUE");
    assert!(sql.contains("AS TOTAL_REVENUE, COUNT(*) AS ORDER_COUNT"));
    assert!(sql.contains("GROUP BY lk_lkp_customer.REGION"));
}

#[test]
fn a_mapplet_is_expanded_into_the_mapping() {
    let export = sales();
    let sql = statement(&export, "FCT_REGION_REVENUE");
    assert!(sql.contains("SUM(CASE WHEN (i_sq_orders_1.TAX IS NULL) THEN i_sq_orders_1.AMOUNT ELSE (i_sq_orders_1.AMOUNT + i_sq_orders_1.TAX) END)"));
    assert!(
        !sql.contains("i_mplt"),
        "rows are kept, so a mapplet makes no CTE: {sql}"
    );
}

#[test]
fn a_sequence_is_marked_row_dependent() {
    let export = sales();
    let mapping = &export.folders[0].mappings[0];
    let orders_open = mapping
        .statements
        .iter()
        .find(|s| s.target == "ORDERS_OPEN")
        .unwrap();
    assert_eq!(
        orders_open.marks,
        vec![("ORDER_KEY".to_string(), "row_dependent".to_string())]
    );
}

#[test]
fn sessions_and_workflows_carry_their_links() {
    let export = sales();
    let folder = &export.folders[0];
    let session = folder
        .sessions
        .iter()
        .find(|s| s.name == "s_m_load_fct_orders")
        .unwrap();
    assert_eq!(session.mapping, "m_load_fct_orders");
    let workflow = &folder.workflows[0];
    assert_eq!(workflow.name, "wf_daily_sales");
    assert_eq!(workflow.tasks.len(), 4);
    let link = workflow
        .links
        .iter()
        .find(|l| l.to == "s_m_load_fct_orders")
        .unwrap();
    assert_eq!(link.from, "s_m_load_dim_customer");
    assert_eq!(link.condition, "$s_m_load_dim_customer.Status = SUCCEEDED");
}

fn one_mapping(transformations: &str, instances: &str, connectors: &str) -> String {
    xml(&format!(
        "<SOURCE NAME=\"S\" DATABASETYPE=\"Oracle\" OWNERNAME=\"DB\"><SOURCEFIELD NAME=\"A\" DATATYPE=\"number\"/><SOURCEFIELD NAME=\"B\" DATATYPE=\"number\"/></SOURCE>\
         <TARGET NAME=\"T\" DATABASETYPE=\"Oracle\"><TARGETFIELD NAME=\"X\" DATATYPE=\"number\"/><TARGETFIELD NAME=\"Y\" DATATYPE=\"number\"/></TARGET>\
         <MAPPING NAME=\"m\">\
         <TRANSFORMATION NAME=\"SQ\" TYPE=\"Source Qualifier\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT\"/><TRANSFORMFIELD NAME=\"B\" PORTTYPE=\"INPUT/OUTPUT\"/></TRANSFORMATION>\
         {transformations}\
         <INSTANCE NAME=\"S\" TRANSFORMATION_NAME=\"S\" TRANSFORMATION_TYPE=\"Source Definition\" TYPE=\"SOURCE\"/>\
         <INSTANCE NAME=\"SQ\" TRANSFORMATION_NAME=\"SQ\" TRANSFORMATION_TYPE=\"Source Qualifier\" TYPE=\"TRANSFORMATION\"><ASSOCIATED_SOURCE_INSTANCE NAME=\"S\"/></INSTANCE>\
         <INSTANCE NAME=\"T\" TRANSFORMATION_NAME=\"T\" TRANSFORMATION_TYPE=\"Target Definition\" TYPE=\"TARGET\"/>\
         {instances}\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"S\" TOFIELD=\"A\" TOINSTANCE=\"SQ\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"S\" TOFIELD=\"B\" TOINSTANCE=\"SQ\"/>\
         {connectors}\
         </MAPPING>"
    ))
}

fn only_sql(text: &str) -> String {
    let export = read("x.xml", text).unwrap();
    let mapping = &export.folders[0].mappings[0];
    assert_eq!(
        mapping.statements.len(),
        1,
        "warnings: {:?}",
        mapping.warnings
    );
    mapping.statements[0].sql.clone()
}

#[test]
fn a_joiner_joins_master_and_detail_on_its_condition() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"E\" TYPE=\"Expression\"><TRANSFORMFIELD NAME=\"B\" PORTTYPE=\"INPUT/OUTPUT\"/></TRANSFORMATION>\
         <TRANSFORMATION NAME=\"J\" TYPE=\"Joiner\">\
         <TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT/MASTER\"/><TRANSFORMFIELD NAME=\"B\" PORTTYPE=\"INPUT/OUTPUT\"/>\
         <TABLEATTRIBUTE NAME=\"Join Condition\" VALUE=\"A = B\"/><TABLEATTRIBUTE NAME=\"Join Type\" VALUE=\"Normal Join\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"E\" TRANSFORMATION_NAME=\"E\" TRANSFORMATION_TYPE=\"Expression\" TYPE=\"TRANSFORMATION\"/>\
         <INSTANCE NAME=\"J\" TRANSFORMATION_NAME=\"J\" TRANSFORMATION_TYPE=\"Joiner\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"J\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"SQ\" TOFIELD=\"B\" TOINSTANCE=\"E\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"E\" TOFIELD=\"B\" TOINSTANCE=\"J\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"J\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"J\" TOFIELD=\"Y\" TOINSTANCE=\"T\"/>",
    );
    let sql = only_sql(&text);
    assert!(sql.contains("JOIN"), "{sql}");
    assert!(sql.contains("ON ("), "{sql}");
}

#[test]
fn an_unknown_transformation_is_opaque_with_a_warning() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"H\" TYPE=\"Java\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"O\" PORTTYPE=\"OUTPUT\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"H\" TRANSFORMATION_NAME=\"H\" TRANSFORMATION_TYPE=\"Java\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"H\"/>\
         <CONNECTOR FROMFIELD=\"O\" FROMINSTANCE=\"H\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    let export = read("x.xml", &text).unwrap();
    let mapping = &export.folders[0].mappings[0];
    assert!(
        mapping.warnings.iter().any(|w| w.contains("(java)")),
        "{:?}",
        mapping.warnings
    );
}

#[test]
fn a_union_stacks_its_groups() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"U\" TYPE=\"Custom Transformation\">\
         <GROUP NAME=\"G1\" TYPE=\"INPUT\"/><GROUP NAME=\"G2\" TYPE=\"INPUT\"/><GROUP NAME=\"OUT\" TYPE=\"OUTPUT\"/>\
         <TRANSFORMFIELD NAME=\"A1\" GROUP=\"G1\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"A2\" GROUP=\"G2\" PORTTYPE=\"INPUT\"/>\
         <TRANSFORMFIELD NAME=\"A\" GROUP=\"OUT\" PORTTYPE=\"OUTPUT\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"U\" TRANSFORMATION_NAME=\"U\" TRANSFORMATION_TYPE=\"Union Transformation\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A1\" TOINSTANCE=\"U\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"SQ\" TOFIELD=\"A2\" TOINSTANCE=\"U\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"U\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    let sql = only_sql(&text);
    assert!(sql.contains("UNION ALL"), "{sql}");
}

#[test]
fn a_normalizer_is_marked() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"N\" TYPE=\"Normalizer\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"O\" PORTTYPE=\"OUTPUT\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"N\" TRANSFORMATION_NAME=\"N\" TRANSFORMATION_TYPE=\"Normalizer\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"N\"/>\
         <CONNECTOR FROMFIELD=\"O\" FROMINSTANCE=\"N\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    let export = read("x.xml", &text).unwrap();
    let statement = &export.folders[0].mappings[0].statements[0];
    assert!(
        statement
            .marks
            .iter()
            .any(|(c, m)| c == "X" && m == "normalized"),
        "{:?}",
        statement.marks
    );
}

#[test]
fn an_update_strategy_passes_its_columns_through() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"US\" TYPE=\"Update Strategy\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT\"/>\
         <TABLEATTRIBUTE NAME=\"Update Strategy Expression\" VALUE=\"IIF(A &gt; 0, DD_INSERT, DD_UPDATE)\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"US\" TRANSFORMATION_NAME=\"US\" TRANSFORMATION_TYPE=\"Update Strategy\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"US\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"US\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    let sql = only_sql(&text);
    assert!(sql.contains("SELECT"), "{sql}");
    assert!(sql.contains(".A AS X"), "{sql}");
}

#[test]
fn a_file_that_is_not_an_export_is_refused() {
    assert!(read("x.xml", "<html/>").is_err());
}

#[test]
fn a_document_type_declaration_is_refused() {
    let text = format!(
        "<!DOCTYPE POWERMART [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>{}",
        xml("<A>&x;</A>")
    );
    assert!(read("x.xml", &text).is_err());
}

#[test]
fn a_billion_laughs_is_refused() {
    let text = "<!DOCTYPE POWERMART [<!ENTITY a \"aaaa\"><!ENTITY b \"&a;&a;&a;&a;\">]><POWERMART>&b;</POWERMART>";
    assert!(read("x.xml", text).is_err());
}

#[test]
fn deep_nesting_is_refused_without_overflowing() {
    let n = 50_000;
    let text = format!(
        "<POWERMART>{}{}</POWERMART>",
        "<A>".repeat(n),
        "</A>".repeat(n)
    );
    assert!(read("x.xml", &text).is_err());
}

#[test]
fn a_connector_loop_is_not_followed_forever() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"E1\" TYPE=\"Expression\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"O\" PORTTYPE=\"OUTPUT\" EXPRESSION=\"A\"/></TRANSFORMATION>\
         <TRANSFORMATION NAME=\"E2\" TYPE=\"Expression\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"O\" PORTTYPE=\"OUTPUT\" EXPRESSION=\"A\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"E1\" TRANSFORMATION_NAME=\"E1\" TRANSFORMATION_TYPE=\"Expression\" TYPE=\"TRANSFORMATION\"/>\
         <INSTANCE NAME=\"E2\" TRANSFORMATION_NAME=\"E2\" TRANSFORMATION_TYPE=\"Expression\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"O\" FROMINSTANCE=\"E1\" TOFIELD=\"A\" TOINSTANCE=\"E2\"/>\
         <CONNECTOR FROMFIELD=\"O\" FROMINSTANCE=\"E2\" TOFIELD=\"A\" TOINSTANCE=\"E1\"/>\
         <CONNECTOR FROMFIELD=\"O\" FROMINSTANCE=\"E1\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    // Either a refusal or a warning, never a hang or a stack overflow.
    let _ = read("x.xml", &text);
}

fn chain(n: usize) -> String {
    let mut transformations = String::new();
    let mut instances = String::new();
    let mut connectors = String::new();
    let mut previous = "SQ".to_string();
    for i in 0..n {
        transformations.push_str(&format!(
            "<TRANSFORMATION NAME=\"E{i}\" TYPE=\"Expression\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT\"/>\
             <TRANSFORMFIELD NAME=\"O\" PORTTYPE=\"OUTPUT\" EXPRESSION=\"A + 1\"/></TRANSFORMATION>"
        ));
        instances.push_str(&format!(
            "<INSTANCE NAME=\"E{i}\" TRANSFORMATION_NAME=\"E{i}\" TRANSFORMATION_TYPE=\"Expression\" TYPE=\"TRANSFORMATION\"/>"
        ));
        let from = if i == 0 { "A" } else { "O" };
        connectors.push_str(&format!(
            "<CONNECTOR FROMFIELD=\"{from}\" FROMINSTANCE=\"{previous}\" TOFIELD=\"A\" TOINSTANCE=\"E{i}\"/>"
        ));
        previous = format!("E{i}");
    }
    connectors.push_str(&format!(
        "<CONNECTOR FROMFIELD=\"O\" FROMINSTANCE=\"{previous}\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>"
    ));
    one_mapping(&transformations, &instances, &connectors)
}

#[test]
fn work_grows_in_proportion_to_the_mapping() {
    use std::time::Instant;
    let (small, large) = (chain(100), chain(1000));
    let start = Instant::now();
    read("x.xml", &small).unwrap();
    let a = start.elapsed().as_secs_f64().max(1e-6);
    let start = Instant::now();
    read("x.xml", &large).unwrap();
    let b = start.elapsed().as_secs_f64();
    // Ten times the transformations, with room for noise, well under the hundred of a quadratic read.
    assert!(b / a < 40.0, "ratio {}", b / a);
}

#[test]
fn transformations_that_keep_rows_never_join_them_to_themselves() {
    let export = sales();
    for m in &export.folders[0].mappings {
        for s in &m.statements {
            assert!(!s.sql.contains("CROSS JOIN"), "{}", s.sql);
        }
    }
}

#[test]
fn a_lookup_on_a_table_joins_that_table() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"L\" TYPE=\"Lookup Procedure\">\
         <TRANSFORMFIELD NAME=\"IN_A\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"K\" PORTTYPE=\"LOOKUP\"/>\
         <TRANSFORMFIELD NAME=\"V\" PORTTYPE=\"LOOKUP/OUTPUT\"/>\
         <TABLEATTRIBUTE NAME=\"Lookup table name\" VALUE=\"REF.RATES\"/>\
         <TABLEATTRIBUTE NAME=\"Lookup condition\" VALUE=\"K = IN_A\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"L\" TRANSFORMATION_NAME=\"L\" TRANSFORMATION_TYPE=\"Lookup Procedure\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"IN_A\" TOINSTANCE=\"L\"/>\
         <CONNECTOR FROMFIELD=\"V\" FROMINSTANCE=\"L\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    let sql = only_sql(&text);
    assert!(
        sql.contains("LEFT JOIN REF.RATES AS lk_l ON (lk_l.K = i_sq_0.A)"),
        "{sql}"
    );
    assert!(sql.contains("lk_l.V AS X"), "{sql}");
}

fn expression_with(ports: &str) -> String {
    one_mapping(
        &format!(
            "<TRANSFORMATION NAME=\"EXP\" TYPE=\"Expression\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT\"/>{ports}</TRANSFORMATION>"
        ),
        "<INSTANCE NAME=\"EXP\" TRANSFORMATION_NAME=\"EXP\" TRANSFORMATION_TYPE=\"Expression\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"EXP\"/>\
         <CONNECTOR FROMFIELD=\"X\" FROMINSTANCE=\"EXP\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    )
}

fn sql_len(text: &str) -> usize {
    let export = read("x.xml", text).unwrap();
    export.folders[0].mappings[0]
        .statements
        .iter()
        .map(|s| s.sql.len())
        .sum()
}

#[test]
fn variables_that_double_each_other_do_not_double_the_sql() {
    let doubling = |n: usize| {
        let mut ports = String::from(
            "<TRANSFORMFIELD NAME=\"v1\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"A + A\"/>",
        );
        for i in 2..=n {
            ports.push_str(&format!(
                "<TRANSFORMFIELD NAME=\"v{i}\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"v{} + v{}\"/>",
                i - 1,
                i - 1
            ));
        }
        ports.push_str(&format!(
            "<TRANSFORMFIELD NAME=\"X\" PORTTYPE=\"OUTPUT\" EXPRESSION=\"v{n}\"/>"
        ));
        sql_len(&expression_with(&ports))
    };
    assert!(doubling(40) < 1 << 20, "{}", doubling(40));
}

#[test]
fn a_chain_of_variables_larger_than_any_real_one_is_not_read_not_copied() {
    let n = 16_000;
    let mut ports =
        String::from("<TRANSFORMFIELD NAME=\"v0\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"A\"/>");
    for i in 1..n {
        ports.push_str(&format!(
            "<TRANSFORMFIELD NAME=\"v{i}\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"v{} + 1\"/>",
            i - 1
        ));
    }
    ports.push_str(&format!(
        "<TRANSFORMFIELD NAME=\"X\" PORTTYPE=\"OUTPUT\" EXPRESSION=\"v{}\"/>",
        n - 1
    ));
    let export = read("x.xml", &expression_with(&ports)).unwrap();
    let mapping = &export.folders[0].mappings[0];
    assert!(
        mapping.warnings.iter().any(|w| w.contains("is not read")),
        "{:?}",
        mapping.warnings.len()
    );
    assert!(mapping.statements.iter().all(|s| s.sql.len() < 1 << 20));
}

#[test]
fn a_chain_of_expressions_is_cut_into_ctes_not_nested() {
    let sql = only_sql(&chain(2000));
    assert!(sql.matches(" AS (SELECT").count() > 2, "{}", sql.len());
}

fn folder_export(body: &str) -> String {
    xml(body)
}

const SRC_T: &str = "<SOURCE NAME=\"T\" DATABASETYPE=\"Oracle\" OWNERNAME=\"DB\"><SOURCEFIELD NAME=\"A\" DATATYPE=\"number\"/></SOURCE>\
    <TARGET NAME=\"O\" DATABASETYPE=\"Oracle\"><TARGETFIELD NAME=\"X\" DATATYPE=\"number\"/></TARGET>";

#[test]
fn a_reusable_transformation_of_the_folder_is_read() {
    let text = folder_export(&format!(
        "{SRC_T}<TRANSFORMATION NAME=\"EXP_R\" TYPE=\"Expression\" REUSABLE=\"YES\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"X\" PORTTYPE=\"OUTPUT\" EXPRESSION=\"A * 100\"/></TRANSFORMATION>\
         <MAPPING NAME=\"m\">\
         <TRANSFORMATION NAME=\"SQ_T\" TYPE=\"Source Qualifier\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT\"/></TRANSFORMATION>\
         <INSTANCE NAME=\"T\" TRANSFORMATION_NAME=\"T\" TRANSFORMATION_TYPE=\"Source Definition\" TYPE=\"SOURCE\"/>\
         <INSTANCE NAME=\"SQ_T\" TRANSFORMATION_NAME=\"SQ_T\" TRANSFORMATION_TYPE=\"Source Qualifier\" TYPE=\"TRANSFORMATION\"><ASSOCIATED_SOURCE_INSTANCE NAME=\"T\"/></INSTANCE>\
         <INSTANCE NAME=\"EXP_R1\" TRANSFORMATION_NAME=\"EXP_R\" TRANSFORMATION_TYPE=\"Expression\" TYPE=\"TRANSFORMATION\" REUSABLE=\"YES\"/>\
         <INSTANCE NAME=\"O\" TRANSFORMATION_NAME=\"O\" TRANSFORMATION_TYPE=\"Target Definition\" TYPE=\"TARGET\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"T\" TOFIELD=\"A\" TOINSTANCE=\"SQ_T\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ_T\" TOFIELD=\"A\" TOINSTANCE=\"EXP_R1\"/>\
         <CONNECTOR FROMFIELD=\"X\" FROMINSTANCE=\"EXP_R1\" TOFIELD=\"X\" TOINSTANCE=\"O\"/>\
         </MAPPING>"
    ));
    let sql = only_sql(&text);
    assert!(
        sql.contains("(SQ_T.A * 100) AS X") || sql.contains("* 100"),
        "{sql}"
    );
    assert!(!sql.contains("EXP_R1.A"), "{sql}");
}

#[test]
fn shortcuts_to_definitions_of_the_export_are_followed() {
    let text = folder_export(
        "<SOURCE NAME=\"ORDERS\" DATABASETYPE=\"Oracle\" OWNERNAME=\"DB\"><SOURCEFIELD NAME=\"A\" DATATYPE=\"number\"/></SOURCE>\
         <TARGET NAME=\"FACT\" DATABASETYPE=\"Oracle\"><TARGETFIELD NAME=\"A\" DATATYPE=\"number\"/></TARGET>\
         <SHORTCUT NAME=\"Shortcut_to_ORDERS\" REFOBJECTNAME=\"ORDERS\" FOLDERNAME=\"SHARED\"/>\
         <SHORTCUT NAME=\"Shortcut_to_FACT\" REFOBJECTNAME=\"FACT\" FOLDERNAME=\"SHARED\"/>\
         <MAPPING NAME=\"m\">\
         <TRANSFORMATION NAME=\"SQ\" TYPE=\"Source Qualifier\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT\"/></TRANSFORMATION>\
         <INSTANCE NAME=\"Shortcut_to_ORDERS\" TRANSFORMATION_NAME=\"Shortcut_to_ORDERS\" TRANSFORMATION_TYPE=\"Source Definition\" TYPE=\"SOURCE\"/>\
         <INSTANCE NAME=\"SQ\" TRANSFORMATION_NAME=\"SQ\" TRANSFORMATION_TYPE=\"Source Qualifier\" TYPE=\"TRANSFORMATION\"><ASSOCIATED_SOURCE_INSTANCE NAME=\"Shortcut_to_ORDERS\"/></INSTANCE>\
         <INSTANCE NAME=\"Shortcut_to_FACT\" TRANSFORMATION_NAME=\"Shortcut_to_FACT\" TRANSFORMATION_TYPE=\"Target Definition\" TYPE=\"TARGET\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"Shortcut_to_ORDERS\" TOFIELD=\"A\" TOINSTANCE=\"SQ\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"Shortcut_to_FACT\"/>\
         </MAPPING>",
    );
    let sql = only_sql(&text);
    assert!(sql.contains("ORDERS"), "{sql}");
}

#[test]
fn an_instance_whose_definition_is_missing_is_not_a_source() {
    let text = one_mapping(
        "",
        "<INSTANCE NAME=\"GHOST\" TRANSFORMATION_NAME=\"GHOST\" TRANSFORMATION_TYPE=\"Expression\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"GHOST\"/>\
         <CONNECTOR FROMFIELD=\"X\" FROMINSTANCE=\"GHOST\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"Y\" TOINSTANCE=\"T\"/>",
    );
    let export = read("x.xml", &text).unwrap();
    let mapping = &export.folders[0].mappings[0];
    assert!(
        mapping
            .warnings
            .iter()
            .any(|w| w.contains("GHOST") && w.contains("neither in the mapping")),
        "{:?}",
        mapping.warnings
    );
    let sql = &mapping.statements[0].sql;
    assert!(!sql.contains("GHOST"), "{sql}");
}

fn variable_mapping() -> String {
    expression_with(
        "<TRANSFORMFIELD NAME=\"K\" PORTTYPE=\"INPUT/OUTPUT\"/>\
         <TRANSFORMFIELD NAME=\"v_prev\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"v_cur\"/>\
         <TRANSFORMFIELD NAME=\"v_cur\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"A\"/>\
         <TRANSFORMFIELD NAME=\"v_sum\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"v_sum + A\"/>\
         <TRANSFORMFIELD NAME=\"v_ok\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"v_cur + 1\"/>\
         <TRANSFORMFIELD NAME=\"X\" PORTTYPE=\"OUTPUT\" EXPRESSION=\"IIF(A = v_prev, v_sum, v_ok)\"/>",
    )
}

#[test]
fn a_variable_read_before_it_is_set_holds_the_row_before() {
    let export = read("x.xml", &variable_mapping()).unwrap();
    let mapping = &export.folders[0].mappings[0];
    let sql = &mapping.statements[0].sql;
    assert!(sql.contains("INFA_PREVIOUS_ROW("), "{sql}");
    assert!(!sql.contains("(SQ_T.A + SQ_T.A)"), "{sql}");
    assert_eq!(
        mapping.statements[0].marks,
        vec![("X".to_string(), "row_dependent".to_string())]
    );
    assert!(
        mapping
            .warnings
            .iter()
            .any(|w| w.contains("`v_sum`") && w.contains("row dependent")),
        "{:?}",
        mapping.warnings
    );
    assert!(
        mapping
            .warnings
            .iter()
            .any(|w| w.contains("`v_cur`") && w.contains("`v_prev`")),
        "{:?}",
        mapping.warnings
    );
}

#[test]
fn a_variable_read_after_it_is_set_is_the_value_of_this_row() {
    let text = expression_with(
        "<TRANSFORMFIELD NAME=\"v_a\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"A\"/>\
         <TRANSFORMFIELD NAME=\"v_b\" PORTTYPE=\"LOCAL VARIABLE\" EXPRESSION=\"v_a + 1\"/>\
         <TRANSFORMFIELD NAME=\"X\" PORTTYPE=\"OUTPUT\" EXPRESSION=\"v_b\"/>",
    );
    let sql = only_sql(&text);
    assert!(!sql.contains("INFA_PREVIOUS_ROW"), "{sql}");
}

fn filter_then_join(kind: &str, condition: &str) -> String {
    one_mapping(
        &format!(
            "<TRANSFORMATION NAME=\"F\" TYPE=\"Filter\"><TRANSFORMFIELD NAME=\"B\" PORTTYPE=\"INPUT/OUTPUT\"/><TABLEATTRIBUTE NAME=\"Filter Condition\" VALUE=\"B &gt; 10\"/></TRANSFORMATION>\
             <TRANSFORMATION NAME=\"J\" TYPE=\"Joiner\">\
             <TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT/MASTER\"/><TRANSFORMFIELD NAME=\"B\" PORTTYPE=\"INPUT/OUTPUT\"/>\
             <TABLEATTRIBUTE NAME=\"Join Condition\" VALUE=\"{condition}\"/><TABLEATTRIBUTE NAME=\"Join Type\" VALUE=\"{kind}\"/></TRANSFORMATION>"
        ),
        "<INSTANCE NAME=\"F\" TRANSFORMATION_NAME=\"F\" TRANSFORMATION_TYPE=\"Filter\" TYPE=\"TRANSFORMATION\"/>\
         <INSTANCE NAME=\"J\" TRANSFORMATION_NAME=\"J\" TRANSFORMATION_TYPE=\"Joiner\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"J\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"SQ\" TOFIELD=\"B\" TOINSTANCE=\"F\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"F\" TOFIELD=\"B\" TOINSTANCE=\"J\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"J\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"J\" TOFIELD=\"Y\" TOINSTANCE=\"T\"/>",
    )
}

#[test]
fn a_filter_before_an_outer_join_stays_inside_its_side() {
    let sql = only_sql(&filter_then_join("Detail Outer Join", "A = B"));
    let join = sql.find("LEFT JOIN").unwrap_or_else(|| panic!("{sql}"));
    assert_eq!(sql.matches("WHERE").count(), 1, "{sql}");
    assert!(sql.find("WHERE").unwrap() < join, "{sql}");
}

#[test]
fn a_join_condition_that_is_not_read_is_said_so_and_the_join_is_opaque() {
    let text = filter_then_join("Master Outer Join", "A = B @@");
    let export = read("x.xml", &text).unwrap();
    let mapping = &export.folders[0].mappings[0];
    assert!(
        mapping
            .warnings
            .iter()
            .any(|w| w.contains("join condition")),
        "{:?}",
        mapping.warnings
    );
    assert!(
        mapping.warnings.iter().any(|w| w.contains("is not read")),
        "{:?}",
        mapping.warnings
    );
}

#[test]
fn an_update_strategy_that_deletes_or_rejects_does_not_load_those_rows() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"U\" TYPE=\"Update Strategy\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT\"/><TABLEATTRIBUTE NAME=\"Update Strategy Expression\" VALUE=\"IIF(A &gt; 0, DD_INSERT, DD_DELETE)\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"U\" TRANSFORMATION_NAME=\"U\" TRANSFORMATION_TYPE=\"Update Strategy\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"U\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"U\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    let sql = only_sql(&text);
    assert!(sql.contains("WHERE"), "{sql}");
    assert!(sql.contains("<> 2") && sql.contains("<> 3"), "{sql}");
    assert!(!sql.contains("DD_DELETE"), "{sql}");
}

#[test]
fn a_union_saved_as_a_custom_transformation_of_the_union_template_is_read() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"U\" TYPE=\"Custom Transformation\" TEMPLATENAME=\"Union Transformation\">\
         <GROUP NAME=\"G1\" TYPE=\"INPUT\"/><GROUP NAME=\"G2\" TYPE=\"INPUT\"/><GROUP NAME=\"OUT\" TYPE=\"OUTPUT\"/>\
         <TRANSFORMFIELD NAME=\"A1\" GROUP=\"G1\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"A2\" GROUP=\"G2\" PORTTYPE=\"INPUT\"/>\
         <TRANSFORMFIELD NAME=\"A\" GROUP=\"OUT\" PORTTYPE=\"OUTPUT\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"U\" TRANSFORMATION_NAME=\"U\" TRANSFORMATION_TYPE=\"Custom Transformation\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A1\" TOINSTANCE=\"U\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"SQ\" TOFIELD=\"A2\" TOINSTANCE=\"U\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"U\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    assert!(only_sql(&text).contains("UNION ALL"));
}

#[test]
fn a_shortcut_to_a_source_and_a_target_is_the_table_of_the_object() {
    let text = folder_export(
        "<SOURCE NAME=\"ORDERS\" DATABASETYPE=\"Oracle\" OWNERNAME=\"DB\"><SOURCEFIELD NAME=\"A\" DATATYPE=\"number\"/></SOURCE>\
         <TARGET NAME=\"FACT\" DATABASETYPE=\"Oracle\"><TARGETFIELD NAME=\"A\" DATATYPE=\"number\"/></TARGET>\
         <SHORTCUT NAME=\"Shortcut_to_ORDERS\" REFOBJECTNAME=\"ORDERS\" FOLDERNAME=\"SHARED\"/>\
         <SHORTCUT NAME=\"Shortcut_to_FACT\" REFOBJECTNAME=\"FACT\" FOLDERNAME=\"SHARED\"/>\
         <MAPPING NAME=\"m\">\
         <TRANSFORMATION NAME=\"SQ\" TYPE=\"Source Qualifier\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT\"/></TRANSFORMATION>\
         <INSTANCE NAME=\"Shortcut_to_ORDERS\" TRANSFORMATION_NAME=\"Shortcut_to_ORDERS\" TRANSFORMATION_TYPE=\"Source Definition\" TYPE=\"SOURCE\"/>\
         <INSTANCE NAME=\"SQ\" TRANSFORMATION_NAME=\"SQ\" TRANSFORMATION_TYPE=\"Source Qualifier\" TYPE=\"TRANSFORMATION\"><ASSOCIATED_SOURCE_INSTANCE NAME=\"Shortcut_to_ORDERS\"/></INSTANCE>\
         <INSTANCE NAME=\"Shortcut_to_FACT\" TRANSFORMATION_NAME=\"Shortcut_to_FACT\" TRANSFORMATION_TYPE=\"Target Definition\" TYPE=\"TARGET\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"Shortcut_to_ORDERS\" TOFIELD=\"A\" TOINSTANCE=\"SQ\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"Shortcut_to_FACT\"/>\
         </MAPPING>",
    );
    let export = read("x.xml", &text).unwrap();
    let statement = &export.folders[0].mappings[0].statements[0];
    assert_eq!(statement.target, "FACT");
    assert!(
        statement.sql.starts_with("CREATE TABLE FACT AS"),
        "{}",
        statement.sql
    );
    assert!(
        statement.sql.contains("FROM DB.ORDERS AS"),
        "{}",
        statement.sql
    );
}

fn normalizer_mapping(output: &str) -> String {
    one_mapping(
        &format!(
            "<TRANSFORMATION NAME=\"N\" TYPE=\"Normalizer\"><TRANSFORMFIELD NAME=\"A_in1\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"A_in2\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"{output}\" PORTTYPE=\"OUTPUT\"/></TRANSFORMATION>"
        ),
        "<INSTANCE NAME=\"N\" TRANSFORMATION_NAME=\"N\" TRANSFORMATION_TYPE=\"Normalizer\" TYPE=\"TRANSFORMATION\"/>",
        &format!(
            "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A_in1\" TOINSTANCE=\"N\"/>\
             <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"SQ\" TOFIELD=\"A_in2\" TOINSTANCE=\"N\"/>\
             <CONNECTOR FROMFIELD=\"{output}\" FROMINSTANCE=\"N\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>"
        ),
    )
}

#[test]
fn a_normalizer_output_reads_the_occurrences_the_designer_numbers() {
    let sql = only_sql(&normalizer_mapping("A"));
    assert!(sql.contains("NORMALIZE("), "{sql}");
    assert!(!sql.contains("NORMALIZER_GENERATED"), "{sql}");
}

#[test]
fn a_normalizer_output_with_no_input_is_reported() {
    let export = read("x.xml", &normalizer_mapping("Z")).unwrap();
    let warnings = &export.folders[0].mappings[0].warnings;
    assert!(
        warnings
            .iter()
            .any(|w| w.contains("`Z`") && w.contains("no input")),
        "{warnings:?}"
    );
}

#[test]
fn an_input_port_nothing_feeds_is_null_not_a_column_of_its_name() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"E\" TYPE=\"Expression\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"DISCOUNT\" PORTTYPE=\"INPUT\"/>\
         <TRANSFORMFIELD NAME=\"O\" PORTTYPE=\"OUTPUT\" EXPRESSION=\"A - DISCOUNT\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"E\" TRANSFORMATION_NAME=\"E\" TRANSFORMATION_TYPE=\"Expression\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"E\"/>\
         <CONNECTOR FROMFIELD=\"O\" FROMINSTANCE=\"E\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    let export = read("x.xml", &text).unwrap();
    let mapping = &export.folders[0].mappings[0];
    let sql = &mapping.statements[0].sql;
    assert!(sql.contains("- NULL)"), "{sql}");
    assert!(
        mapping
            .warnings
            .iter()
            .any(|w| w.contains("`DISCOUNT`") && w.contains("not connected")),
        "{:?}",
        mapping.warnings
    );
}

#[test]
fn a_session_override_of_the_query_or_the_target_is_reported() {
    let text = one_mapping("", "", "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>")
        .replace(
            "</MAPPING>",
            "</MAPPING><SESSION NAME=\"s_m\" MAPPINGNAME=\"m\"><SESSTRANSFORMATIONINST SINSTANCENAME=\"SQ\" TRANSFORMATIONNAME=\"SQ\" TRANSFORMATIONTYPE=\"Source Qualifier\">\
             <ATTRIBUTE NAME=\"Sql Query\" VALUE=\"SELECT 1\"/><ATTRIBUTE NAME=\"Tracing Level\" VALUE=\"Normal\"/></SESSTRANSFORMATIONINST>\
             <SESSTRANSFORMATIONINST SINSTANCENAME=\"T\" TRANSFORMATIONNAME=\"T\" TRANSFORMATIONTYPE=\"Target Definition\">\
             <ATTRIBUTE NAME=\"Target Table Name\" VALUE=\"OTHER\"/></SESSTRANSFORMATIONINST></SESSION>",
        );
    let export = read("x.xml", &text).unwrap();
    let warnings = &export.folders[0].mappings[0].warnings;
    assert!(
        warnings.iter().any(|w| w.contains("`Sql Query` on `SQ`")),
        "{warnings:?}"
    );
    assert!(
        warnings
            .iter()
            .any(|w| w.contains("`Target Table Name` on `T`")),
        "{warnings:?}"
    );
    assert_eq!(warnings.len(), 2, "{warnings:?}");
}

#[test]
fn a_comment_at_the_end_of_a_source_filter_does_not_take_the_closing_parenthesis() {
    let text = one_mapping("", "", "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>")
        .replace(
            "<TRANSFORMATION NAME=\"SQ\" TYPE=\"Source Qualifier\">",
            "<TRANSFORMATION NAME=\"SQ\" TYPE=\"Source Qualifier\"><TABLEATTRIBUTE NAME=\"Source Filter\" VALUE=\"S.B = 1 -- only one\"/>",
        );
    let sql = only_sql(&text);
    assert!(sql.contains("-- only one\n)"), "{sql}");
}

#[test]
fn a_router_condition_that_is_not_read_is_opaque_and_reported_not_dropped() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"R\" TYPE=\"Router\"><GROUP NAME=\"INPUT\" TYPE=\"INPUT\"/><GROUP NAME=\"G1\" TYPE=\"OUTPUT\" EXPRESSION=\"A &gt; (\"/><GROUP NAME=\"DEFAULT1\" TYPE=\"OUTPUT/DEFAULT\"/>\
         <TRANSFORMFIELD NAME=\"A\" GROUP=\"INPUT\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"A1\" GROUP=\"G1\" PORTTYPE=\"OUTPUT\"/>\
         <TRANSFORMFIELD NAME=\"A2\" GROUP=\"DEFAULT1\" PORTTYPE=\"OUTPUT\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"R\" TRANSFORMATION_NAME=\"R\" TRANSFORMATION_TYPE=\"Router\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"R\"/>\
         <CONNECTOR FROMFIELD=\"A1\" FROMINSTANCE=\"R\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>\
         <CONNECTOR FROMFIELD=\"A2\" FROMINSTANCE=\"R\" TOFIELD=\"Y\" TOINSTANCE=\"T\"/>",
    );
    let export = read("x.xml", &text).unwrap();
    let mapping = &export.folders[0].mappings[0];
    let sql = &mapping.statements[0].sql;
    assert!(sql.contains("INFA_UNPARSED("), "{sql}");
    assert!(
        mapping
            .warnings
            .iter()
            .any(|w| w.contains("group `G1`") && w.contains("not read")),
        "{:?}",
        mapping.warnings
    );
}

#[test]
fn a_lookup_condition_that_is_not_read_is_not_a_join_on_true() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"L\" TYPE=\"Lookup Procedure\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT\"/><TRANSFORMFIELD NAME=\"K\" PORTTYPE=\"LOOKUP/OUTPUT\"/>\
         <TABLEATTRIBUTE NAME=\"Lookup condition\" VALUE=\"K = (\"/><TABLEATTRIBUTE NAME=\"Lookup table name\" VALUE=\"DB.S\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"L\" TRANSFORMATION_NAME=\"L\" TRANSFORMATION_TYPE=\"Lookup Procedure\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"L\"/>\
         <CONNECTOR FROMFIELD=\"K\" FROMINSTANCE=\"L\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    let export = read("x.xml", &text).unwrap();
    let mapping = &export.folders[0].mappings[0];
    let all: String = mapping.statements.iter().map(|s| s.sql.as_str()).collect();
    assert!(!all.contains("ON TRUE"), "{all}");
    assert!(
        mapping
            .warnings
            .iter()
            .any(|w| w.contains("lookup condition")),
        "{:?}",
        mapping.warnings
    );
}

#[test]
fn an_aggregator_port_that_is_not_grouped_on_holds_the_last_row_under_a_group() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"AG\" TYPE=\"Aggregator\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT\" EXPRESSIONTYPE=\"GROUPBY\"/>\
         <TRANSFORMFIELD NAME=\"B\" PORTTYPE=\"INPUT/OUTPUT\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"AG\" TRANSFORMATION_NAME=\"AG\" TRANSFORMATION_TYPE=\"Aggregator\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"AG\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"SQ\" TOFIELD=\"B\" TOINSTANCE=\"AG\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"AG\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"AG\" TOFIELD=\"Y\" TOINSTANCE=\"T\"/>",
    );
    let sql = only_sql(&text);
    assert!(sql.contains("INFA_LAST_ROW(i_sq_0.B) AS B"), "{sql}");
    assert!(sql.contains("GROUP BY i_sq_0.A"), "{sql}");
    assert!(!sql.contains("INFA_LAST_ROW(i_sq_0.A)"), "{sql}");
}

#[test]
fn a_joiner_that_joins_an_upstream_to_itself_says_its_sides_are_not_told_apart() {
    let text = one_mapping(
        "<TRANSFORMATION NAME=\"J\" TYPE=\"Joiner\"><TRANSFORMFIELD NAME=\"A\" PORTTYPE=\"INPUT/OUTPUT\" EXPRESSIONTYPE=\"GENERAL\"/>\
         <TRANSFORMFIELD NAME=\"M_A\" PORTTYPE=\"INPUT/OUTPUT/MASTER\"/>\
         <TABLEATTRIBUTE NAME=\"Join Condition\" VALUE=\"A = M_A\"/><TABLEATTRIBUTE NAME=\"Join Type\" VALUE=\"Normal Join\"/></TRANSFORMATION>",
        "<INSTANCE NAME=\"J\" TRANSFORMATION_NAME=\"J\" TRANSFORMATION_TYPE=\"Joiner\" TYPE=\"TRANSFORMATION\"/>",
        "<CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"SQ\" TOFIELD=\"A\" TOINSTANCE=\"J\"/>\
         <CONNECTOR FROMFIELD=\"B\" FROMINSTANCE=\"SQ\" TOFIELD=\"M_A\" TOINSTANCE=\"J\"/>\
         <CONNECTOR FROMFIELD=\"A\" FROMINSTANCE=\"J\" TOFIELD=\"X\" TOINSTANCE=\"T\"/>",
    );
    let export = read("x.xml", &text).unwrap();
    let warnings = &export.folders[0].mappings[0].warnings;
    assert!(
        warnings.iter().any(|w| w.contains("same upstream")),
        "{warnings:?}"
    );
}
