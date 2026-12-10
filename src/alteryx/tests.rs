use std::collections::HashMap;

use super::{Flow, read};

use super::expr::{Cx, Ty, translate};
use crate::flowsql::sql::Quote;

fn translated(text: &str) -> String {
    let types: HashMap<&str, Ty> = HashMap::from([("name", Ty::Str), ("amount", Ty::Num)]);
    let field = |name: &str| {
        Some((
            crate::flowsql::sql::ident(name, Quote::Double),
            types.get(name).copied().unwrap_or(Ty::Unknown),
        ))
    };
    let row = |offset: i32, name: &str| {
        format!(
            "{}({}, {}) OVER ()",
            if offset < 0 { "LAG" } else { "LEAD" },
            name,
            offset.abs()
        )
    };
    let mut cx = Cx {
        quote: Quote::Double,
        field: &field,
        row: &row,
        row_dependent: false,
    };
    translate(text, &mut cx).map_or_else(|e| format!("!{e}"), |(sql, _)| sql)
}

#[test]
fn arithmetic_and_comparison() {
    assert_eq!(translated("[amount] * 2 + 1"), "((amount * 2) + 1)");
    assert_eq!(translated("[a] = 1 AND [b] != 2"), "((a = 1) AND (b <> 2))");
    assert_eq!(translated("-[amount]"), "(-amount)");
    assert_eq!(translated("[a] % 3"), "(a % 3)");
}

#[test]
fn plus_joins_strings_and_adds_numbers() {
    assert_eq!(
        translated("[name] + ' ' + [other]"),
        "((name || ' ') || other)"
    );
    assert_eq!(translated("[amount] + [other]"), "(amount + other)");
    assert_eq!(
        translated("'#' + ToString([amount])"),
        "('#' || CAST(amount AS VARCHAR))"
    );
}

#[test]
fn if_then_elseif_else_is_a_case() {
    assert_eq!(
        translated("IF [a] > 1 THEN 'hi' ELSEIF [a] > 0 THEN 'lo' ELSE 'none' ENDIF"),
        "CASE WHEN (a > 1) THEN 'hi' WHEN (a > 0) THEN 'lo' ELSE 'none' END"
    );
    assert_eq!(translated("IF [a] THEN 1 ENDIF"), "CASE WHEN a THEN 1 END");
}

#[test]
fn iif_and_switch() {
    assert_eq!(
        translated("IIF([a] > 1, 'x', 'y')"),
        "CASE WHEN (a > 1) THEN 'x' ELSE 'y' END"
    );
    assert_eq!(
        translated("Switch([code], 'other', 1, 'one', 2, 'two')"),
        "CASE code WHEN 1 THEN 'one' WHEN 2 THEN 'two' ELSE 'other' END"
    );
}

#[test]
fn nulls() {
    assert_eq!(translated("Null()"), "NULL");
    assert_eq!(translated("IsNull([a])"), "(a IS NULL)");
    assert_eq!(translated("IsEmpty([a])"), "(a IS NULL OR a = '')");
}

#[test]
fn strings() {
    assert_eq!(
        translated("Contains([name], 'ab')"),
        "(LOWER(name) LIKE '%ab%' ESCAPE '\\')"
    );
    assert_eq!(
        translated("Contains([name], 'x_%')"),
        "(LOWER(name) LIKE '%x\\_\\%%' ESCAPE '\\')"
    );
    assert_eq!(
        translated("Contains([name], [other])"),
        "(POSITION(LOWER(other) IN LOWER(name)) > 0)"
    );
    assert_eq!(
        translated("StartsWith([name], 'ab')"),
        "(LOWER(name) LIKE 'ab%' ESCAPE '\\')"
    );
    assert_eq!(
        translated("EndsWith([name], 'ab')"),
        "(LOWER(name) LIKE '%ab' ESCAPE '\\')"
    );
    assert_eq!(
        translated("StartsWith([name], 'AB')"),
        "(LOWER(name) LIKE 'ab%' ESCAPE '\\')"
    );
    assert_eq!(translated("Trim([name])"), "TRIM(name)");
    assert_eq!(translated("TrimLeft([name])"), "LTRIM(name)");
    assert_eq!(translated("TrimRight([name])"), "RTRIM(name)");
    assert_eq!(translated("Uppercase([name])"), "UPPER(name)");
    assert_eq!(translated("Lowercase([name])"), "LOWER(name)");
    assert_eq!(translated("TitleCase([name])"), "INITCAP(name)");
    assert_eq!(translated("Length([name])"), "LENGTH(name)");
    assert_eq!(translated("Left([name], 3)"), "LEFT(name, 3)");
    assert_eq!(translated("Right([name], 3)"), "RIGHT(name, 3)");
    assert_eq!(
        translated("Replace([name], 'a', 'b')"),
        "REPLACE(name, 'a', 'b')"
    );
    assert_eq!(translated("PadLeft([name], 5, '0')"), "LPAD(name, 5, '0')");
    assert_eq!(
        translated("FindString([name], 'x')"),
        "(POSITION('x' IN name) - 1)"
    );
}

#[test]
fn substring_starts_at_zero() {
    assert_eq!(
        translated("Substring([name], 0, 3)"),
        "SUBSTRING(name, 1, 3)"
    );
    assert_eq!(
        translated("Substring([name], [n])"),
        "SUBSTRING(name, (n + 1))"
    );
}

#[test]
fn conversions() {
    assert_eq!(translated("ToNumber([name])"), "CAST(name AS DOUBLE)");
    assert_eq!(translated("ToString([amount])"), "CAST(amount AS VARCHAR)");
}

#[test]
fn numbers() {
    assert_eq!(translated("Abs([a])"), "ABS(a)");
    assert_eq!(translated("Ceil([a])"), "CEIL(a)");
    assert_eq!(translated("Floor([a])"), "FLOOR(a)");
    assert_eq!(translated("Pow([a], 2)"), "POWER(a, 2)");
    assert_eq!(translated("Round([a], 0.01)"), "ROUND(a, 2)");
    assert_eq!(translated("Round([a], 1)"), "ROUND(a, 0)");
    assert_eq!(translated("Round([a], 5)"), "(ROUND((a / 5)) * 5)");
    assert_eq!(translated("Min([a], [b])"), "LEAST(a, b)");
    assert_eq!(translated("Max([a], [b], 3)"), "GREATEST(a, b, 3)");
    assert_eq!(translated("Mod([a], 4)"), "MOD(a, 4)");
}

#[test]
fn dates() {
    assert_eq!(
        translated("DateTimeAdd([d], 3, 'days')"),
        "DATEADD('day', 3, d)"
    );
    assert_eq!(
        translated("DateTimeDiff([a], [b], 'days')"),
        "DATEDIFF('day', b, a)"
    );
    assert_eq!(translated("DateTimeNow()"), "CURRENT_TIMESTAMP");
    assert_eq!(translated("DateTimeToday()"), "CURRENT_DATE");
}

#[test]
fn unknown_functions_keep_their_arguments_and_are_marked_opaque() {
    assert_eq!(
        translated("DateTimeFormat([d], '%Y')"),
        "ALTERYX_DATETIMEFORMAT(d, '%Y')"
    );
    assert_eq!(
        translated("Mystery([a], [b] + 1)"),
        "ALTERYX_MYSTERY(a, (b + 1))"
    );
}

#[test]
fn a_function_with_the_wrong_number_of_arguments_is_opaque() {
    assert_eq!(translated("Left([a])"), "ALTERYX_LEFT(a)");
}

#[test]
fn in_lists() {
    assert_eq!(translated("[a] IN (1, 2)"), "(a IN (1, 2))");
    assert_eq!(translated("[a] NOT IN ('x')"), "(a NOT IN ('x'))");
}

#[test]
fn fields_with_spaces_are_quoted() {
    assert_eq!(translated("[Order Id] + 1"), "(\"Order Id\" + 1)");
}

#[test]
fn rows_of_other_records_are_window_functions() {
    assert_eq!(
        translated("[Row-1:amount] + [amount]"),
        "(LAG(amount, 1) OVER () + amount)"
    );
}

#[test]
fn text_that_is_not_an_expression_is_an_error() {
    assert!(translated("[a] +").starts_with('!'));
    assert!(translated("IF [a] THEN 1").starts_with('!'));
}

#[test]
fn quotes_in_strings_are_doubled() {
    assert_eq!(translated("'it\\'s'"), "'it''s'");
}

// The tools.

const REVENUE: &str = include_str!("../../tests/fixtures/alteryx_workflows/revenue_by_region.yxmd");
const MASTER: &str = include_str!("../../tests/fixtures/alteryx_workflows/customer_master.yxmd");
const MASK: &str = include_str!("../../tests/fixtures/alteryx_workflows/macros/mask_email.yxmc");

fn macros() -> HashMap<String, String> {
    HashMap::from([("mask_email.yxmc".to_string(), MASK.to_string())])
}

fn tool(id: u32, plugin: &str, config: &str, meta: &str) -> String {
    format!(
        "<Node ToolID=\"{id}\"><GuiSettings Plugin=\"{plugin}\"/><Properties><Configuration>{config}</Configuration>{meta}</Properties></Node>"
    )
}

fn table(id: u32, name: &str, cols: &[(&str, &str)]) -> String {
    let fields: String = cols
        .iter()
        .map(|(n, t)| format!("<Field name=\"{n}\" type=\"{t}\"/>"))
        .collect();
    tool(
        id,
        "AlteryxBasePluginsGui.DbFileInput.DbFileInput",
        &format!("<File>odbc:DSN=wh|||{name}</File>"),
        &format!("<MetaInfo connection=\"Output\"><RecordInfo>{fields}</RecordInfo></MetaInfo>"),
    )
}

fn write(id: u32, name: &str) -> String {
    tool(
        id,
        "AlteryxBasePluginsGui.DbFileOutput.DbFileOutput",
        &format!("<File>odbc:DSN=wh|||{name}</File>"),
        "",
    )
}

fn link(from: u32, anchor: &str, to: u32, into: &str) -> String {
    format!(
        "<Connection><Origin ToolID=\"{from}\" Connection=\"{anchor}\"/><Destination ToolID=\"{to}\" Connection=\"{into}\"/></Connection>"
    )
}

fn doc(nodes: &[String], conns: &[String]) -> String {
    format!(
        "<AlteryxDocument><Nodes>{}</Nodes><Connections>{}</Connections></AlteryxDocument>",
        nodes.concat(),
        conns.concat()
    )
}

fn flow(nodes: &[String], conns: &[String]) -> Flow {
    read("t.yxmd", &doc(nodes, conns), &HashMap::new()).unwrap()
}

/// A tool between one input of columns a and b and one output.
fn through(plugin: &str, config: &str) -> Flow {
    flow(
        &[
            table(1, "s.t", &[("a", "Int32"), ("b", "V_String")]),
            tool(2, plugin, config, ""),
            write(3, "s.out"),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "Output", 3, "Input")],
    )
}

fn sql(flow: &Flow) -> &str {
    &flow.statements[0].sql
}

#[test]
fn a_database_table_is_read_with_the_columns_alteryx_recorded() {
    let f = through("AlteryxBasePluginsGui.Sort.Sort", "");
    assert!(
        sql(&f).starts_with("CREATE TABLE s.out AS WITH "),
        "{}",
        sql(&f)
    );
    assert!(sql(&f).contains("SELECT a, b FROM s.t"), "{}", sql(&f));
}

#[test]
fn select_renames_drops_and_retypes() {
    let f = through(
        "AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect",
        "<SelectFields><SelectField field=\"a\" selected=\"True\" rename=\"id\" type=\"Int64\"/><SelectField field=\"b\" selected=\"False\"/><SelectField field=\"*Unknown\" selected=\"False\"/></SelectFields>",
    );
    assert!(
        sql(&f).contains("SELECT CAST(a AS BIGINT) AS id FROM"),
        "{}",
        sql(&f)
    );
    assert!(!sql(&f).contains("SELECT a, b FROM s.t QUALIFY"));
}

#[test]
fn select_passes_unlisted_fields_when_unknown_is_selected() {
    let f = through(
        "AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect",
        "<SelectFields><SelectField field=\"a\" selected=\"True\" rename=\"id\"/><SelectField field=\"*Unknown\" selected=\"True\"/></SelectFields>",
    );
    assert!(sql(&f).contains("SELECT a AS id, b FROM"), "{}", sql(&f));
}

#[test]
fn a_formula_adds_a_field_and_replaces_one_in_place() {
    let f = through(
        "AlteryxBasePluginsGui.Formula.Formula",
        "<FormulaFields><FormulaField expression=\"[a] * 2\" field=\"double\"/><FormulaField expression=\"[double] + 1\" field=\"a\"/></FormulaFields>",
    );
    assert!(
        sql(&f).contains("SELECT a, b, (a * 2) AS double FROM")
            && sql(&f).contains("SELECT (double + 1) AS a, b, double FROM"),
        "{}",
        sql(&f)
    );
}

#[test]
fn a_formula_that_is_not_read_is_opaque_with_lineage_to_its_fields() {
    let f = through(
        "AlteryxBasePluginsGui.Formula.Formula",
        "<FormulaFields><FormulaField expression=\"[a] +\" field=\"x\"/></FormulaFields>",
    );
    assert!(sql(&f).contains("ALTERYX_UNPARSED(a) AS x"), "{}", sql(&f));
    assert!(
        f.warnings.iter().any(|w| w.contains("`x`")),
        "{:?}",
        f.warnings
    );
}

#[test]
fn a_filter_has_a_true_and_a_false_output() {
    let nodes = [
        table(1, "s.t", &[("a", "Int32")]),
        tool(
            2,
            "AlteryxBasePluginsGui.Filter.Filter",
            "<Expression>[a] &gt; 5</Expression>",
            "",
        ),
        write(3, "s.yes"),
        write(4, "s.no"),
    ];
    let f = flow(
        &nodes,
        &[
            link(1, "Output", 2, "Input"),
            link(2, "True", 3, "Input"),
            link(2, "False", 4, "Input"),
        ],
    );
    assert_eq!(f.statements.len(), 2);
    let by = |name: &str| {
        f.statements
            .iter()
            .find(|s| s.target == name)
            .unwrap()
            .sql
            .clone()
    };
    assert!(by("s.yes").contains("WHERE (a > 5)"), "{}", by("s.yes"));
    assert!(by("s.no").contains("WHERE NOT ((a > 5))"), "{}", by("s.no"));
}

#[test]
fn a_filter_in_basic_mode_reads_its_operands() {
    let f = flow(
        &[
            table(1, "s.t", &[("a", "Int32"), ("b", "V_String")]),
            tool(
                2,
                "AlteryxBasePluginsGui.Filter.Filter",
                "<Mode>Simple</Mode><Simple><Operator>=</Operator><Field>b</Field><Operands><Operand>open</Operand></Operands></Simple>",
                "",
            ),
            write(3, "s.o"),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "True", 3, "Input")],
    );
    assert!(sql(&f).contains("WHERE (b = 'open')"), "{}", sql(&f));
}

#[test]
fn a_join_has_left_join_and_right_outputs() {
    let config = "<JoinInfo connection=\"Left\"><Field field=\"k\"/></JoinInfo><JoinInfo connection=\"Right\"><Field field=\"k\"/></JoinInfo><SelectConfiguration><Configuration><SelectFields><SelectField field=\"Left_k\" selected=\"True\"/><SelectField field=\"Left_v\" selected=\"True\" rename=\"lv\"/><SelectField field=\"Right_k\" selected=\"False\"/><SelectField field=\"Right_v\" selected=\"True\" rename=\"rv\"/><SelectField field=\"*Unknown\" selected=\"False\"/></SelectFields></Configuration></SelectConfiguration>";
    let nodes = vec![
        table(1, "s.l", &[("k", "Int32"), ("v", "Int32")]),
        table(2, "s.r", &[("k", "Int32"), ("v", "Int32")]),
        tool(3, "AlteryxBasePluginsGui.Join.Join", config, ""),
        write(4, "s.l_only"),
        write(5, "s.j"),
        write(6, "s.r_only"),
    ];
    let f = flow(
        &nodes,
        &[
            link(1, "Output", 3, "Left"),
            link(2, "Output", 3, "Right"),
            link(3, "Left", 4, "Input"),
            link(3, "Join", 5, "Input"),
            link(3, "Right", 6, "Input"),
        ],
    );
    let by = |name: &str| {
        f.statements
            .iter()
            .find(|s| s.target == name)
            .unwrap()
            .sql
            .clone()
    };
    assert!(
        by("s.j").contains("SELECT l.k AS k, l.v AS lv, r.v AS rv FROM")
            && by("s.j").contains("INNER JOIN")
            && by("s.j").contains("ON l.k = r.k"),
        "{}",
        by("s.j")
    );
    assert!(
        by("s.l_only").contains("WHERE NOT EXISTS (SELECT 1 FROM"),
        "{}",
        by("s.l_only")
    );
    assert!(
        by("s.l_only").contains("SELECT l.k, l.v FROM"),
        "{}",
        by("s.l_only")
    );
    assert!(
        by("s.r_only").contains("SELECT r.k, r.v FROM"),
        "{}",
        by("s.r_only")
    );
}

#[test]
fn a_union_by_name_fills_what_an_input_lacks_with_null() {
    let f = flow(
        &[
            table(1, "s.x", &[("a", "Int32"), ("b", "Int32")]),
            table(2, "s.y", &[("b", "Int32"), ("c", "Int32")]),
            tool(
                3,
                "AlteryxBasePluginsGui.Union.Union",
                "<Mode>ByName</Mode>",
                "",
            ),
            write(4, "s.u"),
        ],
        &[
            link(1, "Output", 3, "Input"),
            link(2, "Output", 3, "Input"),
            link(3, "Output", 4, "Input"),
        ],
    );
    assert!(
        sql(&f).contains("SELECT a, b, NULL AS c FROM"),
        "{}",
        sql(&f)
    );
    assert!(
        sql(&f).contains("UNION ALL SELECT NULL AS a, b, c FROM"),
        "{}",
        sql(&f)
    );
}

#[test]
fn a_union_by_position_names_columns_by_the_first_input() {
    let f = flow(
        &[
            table(1, "s.x", &[("a", "Int32"), ("b", "Int32")]),
            table(2, "s.y", &[("p", "Int32"), ("q", "Int32")]),
            tool(
                3,
                "AlteryxBasePluginsGui.Union.Union",
                "<Mode>ByPos</Mode>",
                "",
            ),
            write(4, "s.u"),
        ],
        &[
            link(1, "Output", 3, "Input"),
            link(2, "Output", 3, "Input"),
            link(3, "Output", 4, "Input"),
        ],
    );
    assert!(
        sql(&f).contains("UNION ALL SELECT p AS a, q AS b FROM"),
        "{}",
        sql(&f)
    );
}

#[test]
fn summarize_reads_each_action() {
    let f = through(
        "AlteryxBasePluginsGui.Summarize.Summarize",
        "<SummarizeFields><SummarizeField field=\"b\" action=\"GroupBy\" rename=\"b\"/><SummarizeField field=\"a\" action=\"Sum\" rename=\"s\"/><SummarizeField field=\"a\" action=\"Count\" rename=\"n\"/><SummarizeField field=\"a\" action=\"CountDistinct\" rename=\"d\"/><SummarizeField field=\"a\" action=\"Avg\" rename=\"m\"/><SummarizeField field=\"a\" action=\"Min\" rename=\"lo\"/><SummarizeField field=\"a\" action=\"Max\" rename=\"hi\"/></SummarizeFields>",
    );
    assert!(
        sql(&f).contains("SELECT b, SUM(a) AS s, COUNT(*) AS n, COUNT(DISTINCT a) AS d, AVG(a) AS m, MIN(a) AS lo, MAX(a) AS hi FROM"),
        "{}",
        sql(&f)
    );
    assert!(sql(&f).contains("GROUP BY b"));
}

#[test]
fn unique_keeps_the_first_of_each_key_and_the_rest_are_duplicates() {
    let f = flow(
        &[
            table(1, "s.t", &[("a", "Int32"), ("b", "Int32")]),
            tool(
                2,
                "AlteryxBasePluginsGui.Unique.Unique",
                "<UniqueFields><Field field=\"a\"/></UniqueFields>",
                "",
            ),
            write(3, "s.first"),
            write(4, "s.rest"),
        ],
        &[
            link(1, "Output", 2, "Input"),
            link(2, "Unique", 3, "Input"),
            link(2, "Duplicate", 4, "Input"),
        ],
    );
    let by = |name: &str| {
        f.statements
            .iter()
            .find(|s| s.target == name)
            .unwrap()
            .sql
            .clone()
    };
    assert!(by("s.first").contains("QUALIFY ROW_NUMBER() OVER (PARTITION BY a ORDER BY a) = 1"));
    assert!(by("s.rest").contains("QUALIFY ROW_NUMBER() OVER (PARTITION BY a ORDER BY a) > 1"));
}

#[test]
fn sort_and_sample() {
    let f = through(
        "AlteryxBasePluginsGui.Sort.Sort",
        "<SortInfo><Field field=\"a\" order=\"Descending\"/></SortInfo>",
    );
    assert!(sql(&f).contains("ORDER BY a DESC"), "{}", sql(&f));
    let f = through(
        "AlteryxBasePluginsGui.Sample.Sample",
        "<Mode>First</Mode><N>10</N>",
    );
    assert!(sql(&f).contains("LIMIT 10"), "{}", sql(&f));
}

#[test]
fn append_fields_crosses_the_source_into_the_targets() {
    let f = flow(
        &[
            table(1, "s.t", &[("a", "Int32")]),
            table(2, "s.p", &[("rate", "Double")]),
            tool(3, "AlteryxBasePluginsGui.AppendFields.AppendFields", "", ""),
            write(4, "s.o"),
        ],
        &[
            link(1, "Output", 3, "Targets"),
            link(2, "Output", 3, "Source"),
            link(3, "Output", 4, "Input"),
        ],
    );
    assert!(
        sql(&f).contains("SELECT t.a AS a, s.rate AS rate FROM"),
        "{}",
        sql(&f)
    );
    assert!(sql(&f).contains("CROSS JOIN"));
}

#[test]
fn cross_tab_is_read_with_a_warning_for_its_dynamic_columns() {
    let f = through(
        "AlteryxBasePluginsGui.CrossTab.CrossTab",
        "<GroupFields><Field field=\"a\"/></GroupFields><HeaderField field=\"b\"/><DataField field=\"a\"/><Methods><Method method=\"Sum\"/></Methods>",
    );
    assert!(
        sql(&f).contains("SUM(CASE WHEN b IS NOT NULL THEN a END)"),
        "{}",
        sql(&f)
    );
    assert!(f.warnings.iter().any(|w| w.contains("Cross Tab")));
}

#[test]
fn transpose_gives_a_name_and_a_value_for_each_data_field() {
    let f = through(
        "AlteryxBasePluginsGui.Transpose.Transpose",
        "<KeyFields><Field field=\"a\"/></KeyFields><DataFields><Field field=\"b\" selected=\"True\"/></DataFields>",
    );
    assert!(
        sql(&f).contains("SELECT a, 'b' AS Name, b AS Value FROM"),
        "{}",
        sql(&f)
    );
}

#[test]
fn a_multi_row_formula_reads_other_rows_and_is_marked() {
    let f = through(
        "AlteryxBasePluginsGui.MultiRowFormula.MultiRowFormula",
        "<UpdateField value=\"False\"/><CreateField_Name>prev</CreateField_Name><Expression>[Row-1:a] + [a]</Expression><GroupByFields><Field field=\"b\"/></GroupByFields>",
    );
    assert!(
        sql(&f).contains("(LAG(a, 1) OVER (PARTITION BY b) + a) AS prev"),
        "{}",
        sql(&f)
    );
    assert_eq!(f.statements[0].row_dependent, vec!["prev".to_string()]);
}

#[test]
fn row_dependence_follows_the_column_through_later_tools() {
    let f = flow(
        &[
            table(1, "s.t", &[("a", "Int32")]),
            tool(
                2,
                "AlteryxBasePluginsGui.RecordID.RecordID",
                "<FieldName>rid</FieldName>",
                "",
            ),
            tool(
                3,
                "AlteryxBasePluginsGui.Formula.Formula",
                "<FormulaFields><FormulaField expression=\"[rid] * 2\" field=\"twice\"/></FormulaFields>",
                "",
            ),
            write(4, "s.o"),
        ],
        &[
            link(1, "Output", 2, "Input"),
            link(2, "Output", 3, "Input"),
            link(3, "Output", 4, "Input"),
        ],
    );
    assert_eq!(
        f.statements[0].row_dependent,
        vec!["rid".to_string(), "twice".to_string()]
    );
}

#[test]
fn a_file_input_is_a_file_relation_and_a_file_output_a_file_target() {
    let f = flow(
        &[
            tool(
                1,
                "AlteryxBasePluginsGui.DbFileInput.DbFileInput",
                "<File>C:\\data\\In.csv</File>",
                "",
            ),
            tool(
                2,
                "AlteryxBasePluginsGui.DbFileOutput.DbFileOutput",
                "<File>out\\r.xlsx</File>",
                "",
            ),
        ],
        &[link(1, "Output", 2, "Input")],
    );
    assert!(
        sql(&f).starts_with("CREATE TABLE \"file\".\"xlsx\".\"out/r%2exlsx\" AS WITH "),
        "{}",
        sql(&f)
    );
    assert!(
        sql(&f).contains("FROM \"file\".\"csv\".\"c:/data/in%2ecsv\""),
        "{}",
        sql(&f)
    );
}

#[test]
fn an_input_query_is_the_body_of_its_expression() {
    let f = flow(
        &[
            tool(
                1,
                "AlteryxBasePluginsGui.DbFileInput.DbFileInput",
                "<File>odbc:DSN=wh|||select a, b from s.t where a &gt; 1;</File>",
                "",
            ),
            write(2, "s.o"),
        ],
        &[link(1, "Output", 2, "Input")],
    );
    assert!(
        sql(&f).contains("AS (select a, b from s.t where a > 1)"),
        "{}",
        sql(&f)
    );
}

#[test]
fn an_input_query_of_several_statements_is_refused() {
    let f = flow(
        &[
            tool(
                1,
                "AlteryxBasePluginsGui.DbFileInput.DbFileInput",
                "<File>odbc:DSN=wh|||select 1; drop table x</File>",
                "",
            ),
            write(2, "s.o"),
        ],
        &[link(1, "Output", 2, "Input")],
    );
    assert!(f.statements.is_empty());
    assert!(
        f.warnings
            .iter()
            .any(|w| w.contains("more than one statement"))
    );
}

#[test]
fn in_database_tools_are_sql() {
    let f = flow(
        &[
            tool(
                1,
                "LockInGui.LockInInput.LockInInput",
                "<Connection>odbc:DSN=wh</Connection><Query>SELECT id, amount FROM s.orders</Query>",
                "",
            ),
            tool(
                2,
                "LockInGui.LockInSelect.LockInSelect",
                "<SelectFields><SelectField field=\"id\" selected=\"True\"/><SelectField field=\"amount\" selected=\"True\" rename=\"amt\"/></SelectFields>",
                "",
            ),
            tool(
                3,
                "LockInGui.LockInFormula.LockInFormula",
                "<FormulaFields><FormulaField field=\"double\" expression=\"amt * 2\"/></FormulaFields>",
                "",
            ),
            tool(
                4,
                "LockInGui.LockInWrite.LockInWrite",
                "<TableName>s.doubled</TableName>",
                "",
            ),
        ],
        &[
            link(1, "Output", 2, "Input"),
            link(2, "Output", 3, "Input"),
            link(3, "Output", 4, "Input"),
        ],
    );
    assert!(
        sql(&f).starts_with("CREATE TABLE s.doubled AS WITH "),
        "{}",
        sql(&f)
    );
    assert!(sql(&f).contains("(amt * 2) AS double"), "{}", sql(&f));
}

#[test]
fn a_tool_that_is_not_read_is_opaque_and_a_warning() {
    let f = flow(
        &[
            table(1, "s.t", &[("a", "Int32")]),
            tool(
                2,
                "JupyterCode.JupyterCode",
                "",
                "<MetaInfo connection=\"Output\"><RecordInfo><Field name=\"a\" type=\"Int32\"/><Field name=\"score\" type=\"Double\"/></RecordInfo></MetaInfo>",
            ),
            write(3, "s.o"),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "Output", 3, "Input")],
    );
    assert!(
        sql(&f).contains("SELECT a, ALTERYX_OPAQUE_JUPYTERCODE(a) AS score FROM"),
        "{}",
        sql(&f)
    );
    assert_eq!(f.opaque.len(), 1);
    assert_eq!(
        f.opaque[0].columns,
        vec!["a".to_string(), "score".to_string()]
    );
    assert!(
        f.warnings
            .iter()
            .any(|w| w.contains("tool 2") && w.contains("score"))
    );
}

#[test]
fn a_macro_is_expanded_where_its_file_is_present() {
    let f = read("customer_master.yxmd", MASTER, &macros()).unwrap();
    assert_eq!(f.macros, vec!["mask_email.yxmc".to_string()]);
    let main = f
        .statements
        .iter()
        .find(|s| s.target == "analytics.core.customer_master")
        .unwrap();
    assert!(main.sql.contains("AS masked_email"), "{}", main.sql);
    assert!(
        !f.warnings.iter().any(|w| w.contains("not expanded")),
        "{:?}",
        f.warnings
    );
}

#[test]
fn a_macro_that_is_missing_is_opaque_with_a_warning() {
    let f = read("customer_master.yxmd", MASTER, &HashMap::new()).unwrap();
    assert!(
        f.warnings
            .iter()
            .any(|w| w.contains("mask_email.yxmc") && w.contains("not expanded"))
    );
    assert_eq!(f.opaque.len(), 1);
}

#[test]
fn the_revenue_workflow_is_read_end_to_end() {
    let f = read("revenue_by_region.yxmd", REVENUE, &HashMap::new()).unwrap();
    assert_eq!(f.kind, "workflow");
    assert_eq!(f.dialect.as_deref(), Some("tsql"));
    assert_eq!(f.statements.len(), 2);
    let main = f
        .statements
        .iter()
        .find(|s| s.target == "analytics.revenue_by_region")
        .unwrap();
    for part in [
        "FROM dbo.orders",
        "WHERE (status <> 'cancelled')",
        "(amount - discount) AS net_amount",
        "CASE WHEN (net_amount > 1000) THEN 'large'",
        "customer_id AS cust_id",
        "INNER JOIN",
        "SUM(net_amount) AS revenue",
        "COUNT(DISTINCT customer_id) AS customers",
        "GROUP BY region",
        "\"file\".\"csv\".\"data/customers%2ecsv\"",
    ] {
        assert!(main.sql.contains(part), "{part} is not in {}", main.sql);
    }
    assert_eq!(f.opaque.len(), 1);
}

#[test]
fn a_password_in_a_connection_string_is_never_kept() {
    let f = read("revenue_by_region.yxmd", REVENUE, &HashMap::new()).unwrap();
    let json = serde_json::to_string(&f).unwrap();
    assert!(!json.contains("hunter2"), "{json}");
    assert!(!json.contains("svc_alteryx"));
}

// Documents that are hostile.

#[test]
fn a_document_type_declaration_is_refused() {
    let text = format!(
        "<!DOCTYPE AlteryxDocument [<!ENTITY x SYSTEM \"file:///etc/passwd\">]>{}",
        doc(&[], &[])
    );
    let error = read("t.yxmd", &text, &HashMap::new()).unwrap_err();
    assert!(error.contains("document type"), "{error}");
}

#[test]
fn an_external_entity_in_a_value_is_refused() {
    let text = doc(
        &[tool(
            1,
            "AlteryxBasePluginsGui.Sort.Sort",
            "<A>&xxe;</A>",
            "",
        )],
        &[],
    );
    assert!(read("t.yxmd", &text, &HashMap::new()).is_err());
}

#[test]
fn deep_nesting_is_refused() {
    let text = format!(
        "<AlteryxDocument><Nodes>{}{}</Nodes></AlteryxDocument>",
        "<Node ToolID=\"1\"><ChildNodes>".repeat(50_000),
        "</ChildNodes></Node>".repeat(50_000)
    );
    let error = read("t.yxmd", &text, &HashMap::new()).unwrap_err();
    assert!(error.contains("deeper"), "{error}");
}

#[test]
fn a_file_that_is_not_an_alteryx_document_is_refused() {
    assert!(
        read("t.yxmd", "<a/>", &HashMap::new())
            .unwrap_err()
            .contains("not an Alteryx document")
    );
    assert!(read("t.yxmd", "not xml", &HashMap::new()).is_err());
}

#[test]
fn more_tools_than_the_limit_are_refused() {
    let nodes: Vec<String> = (0..20_001)
        .map(|i| tool(i, "AlteryxBasePluginsGui.Sort.Sort", "", ""))
        .collect();
    let error = read("t.yxmd", &doc(&nodes, &[]), &HashMap::new()).unwrap_err();
    assert!(error.contains("more than"), "{error}");
}

#[test]
fn tools_in_a_loop_are_reported_not_followed() {
    let f = flow(
        &[
            tool(1, "AlteryxBasePluginsGui.Sort.Sort", "", ""),
            tool(2, "AlteryxBasePluginsGui.Sort.Sort", "", ""),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "Output", 1, "Input")],
    );
    assert!(f.warnings.iter().any(|w| w.contains("loop")));
}

#[test]
fn a_macro_that_names_itself_stops_at_the_depth_limit() {
    let selfish = doc(
        &[
            tool(
                1,
                "AlteryxBasePluginsGui.MacroInput.MacroInput",
                "<Name>Input</Name>",
                "",
            ),
            "<Node ToolID=\"2\"><GuiSettings Plugin=\"x.Macro\"/><Properties><Configuration/></Properties><EngineSettings Macro=\"loop.yxmc\"/></Node>".to_string(),
            tool(
                3,
                "AlteryxBasePluginsGui.MacroOutput.MacroOutput",
                "<Name>Output</Name>",
                "",
            ),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "Output", 3, "Input")],
    );
    let files = HashMap::from([("loop.yxmc".to_string(), selfish.clone())]);
    let top = doc(
        &[
            table(1, "s.t", &[("a", "Int32")]),
            "<Node ToolID=\"2\"><GuiSettings Plugin=\"x.Macro\"/><Properties><Configuration/></Properties><EngineSettings Macro=\"loop.yxmc\"/></Node>".to_string(),
            write(3, "s.o"),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "Output", 3, "Input")],
    );
    let f = read("t.yxmd", &top, &files).unwrap();
    assert!(
        f.warnings.iter().any(|w| w.contains("nest too deeply")),
        "{:?}",
        f.warnings
    );
}

#[test]
fn work_grows_in_proportion_to_the_tools() {
    // A size ratio, not a clock: ten times the tools cost at most about ten times the SQL.
    let chain = |n: u32| {
        let mut nodes = vec![table(1, "s.t", &[("a", "Int32")])];
        let mut conns = Vec::new();
        for i in 2..=n {
            nodes.push(tool(
                i,
                "AlteryxBasePluginsGui.Sort.Sort",
                "<SortInfo><Field field=\"a\"/></SortInfo>",
                "",
            ));
            conns.push(link(i - 1, "Output", i, "Input"));
        }
        nodes.push(write(n + 1, "s.o"));
        conns.push(link(n, "Output", n + 1, "Input"));
        flow(&nodes, &conns).statements[0].sql.len()
    };
    let (small, large) = (chain(100), chain(1000));
    assert!(large < small * 14, "{small} -> {large}");
}

fn doubling(n: usize) -> usize {
    let fields: String = (1..=n)
        .map(|i| {
            let from = if i == 1 {
                "a".to_string()
            } else {
                format!("f{}", i - 1)
            };
            format!(
                "<FormulaField expression=\"[{from}] + [{from}]\" field=\"f{i}\" type=\"Int32\"/>"
            )
        })
        .collect();
    let f = through(
        "AlteryxBasePluginsGui.Formula.Formula",
        &format!("<FormulaFields>{fields}</FormulaFields>"),
    );
    sql(&f).len()
}

#[test]
fn fields_that_double_each_other_do_not_double_the_sql() {
    let (small, large) = (doubling(10), doubling(20));
    assert!(large < small * 3, "{small} then {large}");
    assert!(doubling(300) < 2_000_000);
}

#[test]
fn a_formula_of_too_many_fields_is_not_read_and_says_so() {
    let fields: String = (1..=12_000)
        .map(|i| {
            let from = if i == 1 {
                "a".to_string()
            } else {
                format!("f{}", i - 1)
            };
            format!("<FormulaField expression=\"[{from}] + 1\" field=\"f{i}\" type=\"Int32\"/>")
        })
        .collect();
    let text = doc(
        &[
            table(1, "t", &[("a", "Int32")]),
            tool(
                2,
                "AlteryxBasePluginsGui.Formula.Formula",
                &format!("<FormulaFields>{fields}</FormulaFields>"),
                "",
            ),
            write(3, "o"),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "Output", 3, "Input")],
    );
    let f = read("w.yxmd", &text, &macros()).unwrap();
    assert!(
        f.warnings.iter().any(|w| w.contains("is not read")),
        "{:?}",
        f.warnings
    );
    assert!(f.statements.iter().all(|s| s.sql.len() < 1_000_000));
    assert!(!f.opaque.is_empty());
}

#[test]
fn a_connection_string_without_a_table_is_never_kept_as_a_path() {
    for text in [
        "odbc:DSN=prod;UID=svc;PWD=hunter2",
        "Driver={SQL Server};Server=db;Uid=svc;Pwd=hunter2",
    ] {
        let page = doc(
            &[
                tool(
                    1,
                    "AlteryxBasePluginsGui.DbFileInput.DbFileInput",
                    &format!("<File>{text}</File>"),
                    "",
                ),
                tool(
                    2,
                    "AlteryxBasePluginsGui.DbFileOutput.DbFileOutput",
                    &format!("<File>{text}</File>"),
                    "",
                ),
            ],
            &[link(1, "Output", 2, "Input")],
        );
        let flow = read("w.yxmd", &page, &macros()).unwrap();
        let all = format!("{:?}", (&flow.statements, &flow.warnings, &flow.opaque));
        assert!(!all.contains("hunter2"), "{all}");
        assert!(flow.statements.is_empty(), "{all}");
    }
}

#[test]
fn an_opaque_tool_with_two_inputs_reads_both_every_time() {
    for _ in 0..8 {
        let f = flow(
            &[
                table(1, "s.l", &[("a", "Int32")]),
                table(2, "s.r", &[("k", "Int32")]),
                tool(
                    3,
                    "Some.Fuzzy.FuzzyMatch",
                    "",
                    "<MetaInfo connection=\"Output\"><RecordInfo><Field name=\"a\" type=\"Int32\"/><Field name=\"score\" type=\"Double\"/></RecordInfo></MetaInfo>",
                ),
                write(4, "s.o"),
            ],
            &[
                link(1, "Output", 3, "Left"),
                link(2, "Output", 3, "Right"),
                link(3, "Output", 4, "Input"),
            ],
        );
        assert!(
            sql(&f).contains("ALTERYX_OPAQUE_FUZZYMATCH(t1_output_0.a, t2_output_1.k) AS score"),
            "{}",
            sql(&f)
        );
        assert!(sql(&f).contains("CROSS JOIN"), "{}", sql(&f));
    }
}

#[test]
fn fields_of_both_sides_with_one_name_are_not_one_column() {
    let fields = "<SelectField field=\"Left_id\" selected=\"True\"/><SelectField field=\"Left_a\" selected=\"True\"/><SelectField field=\"Right_id\" selected=\"True\"/><SelectField field=\"Right_a\" selected=\"True\"/><SelectField field=\"*Unknown\" selected=\"True\"/>";
    let config = format!(
        "<JoinInfo connection=\"Left\"><Field field=\"id\"/></JoinInfo><JoinInfo connection=\"Right\"><Field field=\"id\"/></JoinInfo><SelectConfiguration><Configuration><SelectFields>{fields}</SelectFields></Configuration></SelectConfiguration>"
    );
    let f = flow(
        &[
            table(1, "s.l", &[("id", "Int32"), ("a", "Int32")]),
            table(2, "s.r", &[("id", "Int32"), ("a", "Int32"), ("c", "Int32")]),
            tool(3, "AlteryxBasePluginsGui.Join.Join", &config, ""),
            write(4, "s.j"),
        ],
        &[
            link(1, "Output", 3, "Left"),
            link(2, "Output", 3, "Right"),
            link(3, "Join", 4, "Input"),
        ],
    );
    assert!(
        sql(&f).contains("l.id AS id, l.a AS a, r.id AS Right_id, r.a AS Right_a, r.c AS c"),
        "{}",
        sql(&f)
    );
}

#[test]
fn a_select_over_unknown_fields_says_what_it_cannot_know() {
    let sel = "<SelectFields><SelectField field=\"a\" selected=\"True\" rename=\"a2\"/><SelectField field=\"b\" selected=\"False\"/><SelectField field=\"*Unknown\" selected=\"True\"/></SelectFields>";
    let f = flow(
        &[
            tool(
                1,
                "AlteryxBasePluginsGui.DbFileInput.DbFileInput",
                "<File>odbc:DSN=x|||SELECT a, b, id FROM s.t</File>",
                "",
            ),
            tool(
                2,
                "AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect",
                sel,
                "",
            ),
            write(3, "s.o"),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "Output", 3, "Input")],
    );
    assert!(
        f.warnings
            .iter()
            .any(|w| w.contains("may still pass through")),
        "{:?}",
        f.warnings
    );
}

#[test]
fn a_formula_over_unknown_fields_says_what_it_cannot_know() {
    let f = flow(
        &[
            tool(
                1,
                "AlteryxBasePluginsGui.DbFileInput.DbFileInput",
                "<File>odbc:DSN=x|||s.t</File>",
                "",
            ),
            tool(
                2,
                "AlteryxBasePluginsGui.Formula.Formula",
                "<FormulaFields><FormulaField expression=\"1\" field=\"a\"/></FormulaFields>",
                "",
            ),
            write(3, "s.o"),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "Output", 3, "Input")],
    );
    assert!(
        f.warnings.iter().any(|w| w.contains("of the same name")),
        "{:?}",
        f.warnings
    );
}

fn macro_tool_node(id: u32, path: &str) -> String {
    format!(
        "<Node ToolID=\"{id}\"><GuiSettings Plugin=\"AlteryxGuiToolkit.Macro.Macro\"/><Properties><Configuration/></Properties><EngineSettings Macro=\"{path}\"/></Node>"
    )
}

fn macro_of(inputs: &[&str], from: &str, formula_over: &str) -> String {
    let mut nodes: Vec<String> = inputs
        .iter()
        .enumerate()
        .map(|(i, n)| {
            tool(
                i as u32 + 1,
                "AlteryxBasePluginsGui.MacroInput.MacroInput",
                &format!("<Name>{n}</Name>"),
                "",
            )
        })
        .collect();
    nodes.push(tool(
        20,
        "AlteryxBasePluginsGui.Formula.Formula",
        &format!(
            "<FormulaFields><FormulaField expression=\"[{formula_over}]\" field=\"copied\" type=\"Int32\"/></FormulaFields>"
        ),
        "",
    ));
    nodes.push(tool(
        21,
        "AlteryxBasePluginsGui.MacroOutput.MacroOutput",
        "<Name>Output</Name>",
        "",
    ));
    let source = inputs.iter().position(|n| *n == from).unwrap() as u32 + 1;
    doc(
        &nodes,
        &[
            link(source, "Output", 20, "Input"),
            link(20, "Output", 21, "Input"),
        ],
    )
}

#[test]
fn two_macros_of_one_name_are_told_apart_by_the_path_from_the_workflow() {
    let one = macro_of(&["Input"], "Input", "x");
    let two = macro_of(&["Input"], "Input", "y");
    let files = HashMap::from([
        ("a/macros/m.yxmc".to_string(), one),
        ("b/macros/m.yxmc".to_string(), two),
    ]);
    let workflow = doc(
        &[
            table(1, "s.t", &[("x", "Int32"), ("y", "Int32")]),
            macro_tool_node(2, "macros\\m.yxmc"),
            write(3, "s.o"),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "Output", 3, "Input")],
    );
    let f = read("b/w.yxmd", &workflow, &files).unwrap();
    assert!(sql(&f).contains("y AS copied"), "{}", sql(&f));
    assert_eq!(f.macros, vec!["b/macros/m.yxmc".to_string()]);
    // From the root the path is ambiguous, so the macro is not guessed.
    let f = read("w.yxmd", &workflow, &files).unwrap();
    assert!(
        f.warnings
            .iter()
            .any(|w| w.contains("more than one file has that name")),
        "{:?}",
        f.warnings
    );
    assert_eq!(f.opaque.len(), 1);
}

#[test]
fn a_macro_input_is_matched_by_name_and_never_to_another_stream() {
    let m = macro_of(&["Main", "Lookup"], "Lookup", "z");
    let files = HashMap::from([("m.yxmc".to_string(), m)]);
    let workflow = doc(
        &[
            table(1, "s.main", &[("z", "Int32")]),
            macro_tool_node(2, "m.yxmc"),
            write(3, "s.o"),
        ],
        &[link(1, "Output", 2, "Main"), link(2, "Output", 3, "Input")],
    );
    let f = read("w.yxmd", &workflow, &files).unwrap();
    assert!(
        f.warnings
            .iter()
            .any(|w| w.contains("`lookup` is not connected")),
        "{:?}",
        f.warnings
    );
    assert!(
        f.statements.iter().all(|s| !s.sql.contains("AS copied")),
        "the Lookup input must not read the Main stream"
    );
}

#[test]
fn macro_inputs_are_matched_by_place_when_the_names_differ() {
    let m = macro_of(&["Left", "Right"], "Right", "z");
    let files = HashMap::from([("m.yxmc".to_string(), m)]);
    let workflow = doc(
        &[
            table(1, "s.l", &[("a", "Int32")]),
            table(2, "s.r", &[("z", "Int32")]),
            macro_tool_node(3, "m.yxmc"),
            write(4, "s.o"),
        ],
        &[
            link(1, "Output", 3, "Input1"),
            link(2, "Output", 3, "Input2"),
            link(3, "Output", 4, "Input"),
        ],
    );
    let f = read("w.yxmd", &workflow, &files).unwrap();
    assert!(sql(&f).contains("s.r"), "{}", sql(&f));
    assert!(sql(&f).contains("z AS copied"), "{}", sql(&f));
}

#[test]
fn a_multi_row_formula_over_a_field_it_does_not_receive_is_not_kept() {
    let f = through(
        "AlteryxBasePluginsGui.MultiRowFormula.MultiRowFormula",
        "<UpdateField value=\"False\"/><CreateField_Name>total</CreateField_Name><Expression>IIF(IsNull([Row-1:total]), [a], [Row-1:total] + [a])</Expression>",
    );
    assert!(!sql(&f).contains("LAG(total"), "{}", sql(&f));
    assert!(
        sql(&f).contains("ALTERYX_UNPARSED(a) AS total"),
        "{}",
        sql(&f)
    );
    assert!(
        f.warnings
            .iter()
            .any(|w| w.contains("`total` of another row")),
        "{:?}",
        f.warnings
    );
    assert_eq!(f.statements[0].row_dependent, vec!["total".to_string()]);
}

#[test]
fn a_sample_of_each_group_is_not_a_limit_of_the_stream() {
    let f = through(
        "AlteryxBasePluginsGui.Sample.Sample",
        "<Mode>First</Mode><N>3</N><GroupFields orderChanged=\"False\"><Field field=\"b\"/></GroupFields>",
    );
    assert!(!sql(&f).contains("LIMIT"), "{}", sql(&f));
    assert!(
        f.warnings.iter().any(|w| w.contains("each group")),
        "{:?}",
        f.warnings
    );
}

#[test]
fn a_union_set_to_the_common_fields_keeps_only_those() {
    let f = flow(
        &[
            table(1, "s.l", &[("a", "Int32"), ("b", "Int32")]),
            table(2, "s.r", &[("a", "Int32"), ("c", "Int32")]),
            tool(
                3,
                "AlteryxBasePluginsGui.Union.Union",
                "<Mode>ByName</Mode><ByName_OutputMode>Subset</ByName_OutputMode>",
                "",
            ),
            write(4, "s.o"),
        ],
        &[
            link(1, "Output", 3, "Input"),
            link(2, "Output", 3, "Input"),
            link(3, "Output", 4, "Input"),
        ],
    );
    assert!(
        sql(&f).contains("SELECT a FROM t1_output_0 UNION ALL SELECT a FROM t2_output_1"),
        "{}",
        sql(&f)
    );
}

fn with_files(input: &str, output: &str) -> Flow {
    let file = |id: u32, plugin: &str, text: &str, meta: &str| {
        tool(
            id,
            plugin,
            &format!("<File>{}</File>", escape_xml(text)),
            meta,
        )
    };
    flow(
        &[
            file(
                1,
                "AlteryxBasePluginsGui.DbFileInput.DbFileInput",
                input,
                "<MetaInfo connection=\"Output\"><RecordInfo><Field name=\"a\" type=\"Int32\"/></RecordInfo></MetaInfo>",
            ),
            file(
                2,
                "AlteryxBasePluginsGui.DbFileOutput.DbFileOutput",
                output,
                "",
            ),
        ],
        &[link(1, "Output", 2, "Input")],
    )
}

fn escape_xml(text: &str) -> String {
    text.replace('&', "&amp;").replace('<', "&lt;")
}

fn everything(flow: &Flow) -> String {
    format!(
        "{} {:?} {:?}",
        flow.statements
            .iter()
            .map(|s| format!("{} {}", s.sql, s.target))
            .collect::<String>(),
        flow.warnings,
        flow.macros
    )
}

#[test]
fn a_credential_in_a_connection_is_never_kept() {
    for text in [
        "Provider=SQLOLEDB.1;Password=hunter2;User ID=sa;Data Source=srv|||dbo.t",
        "Data Source=srv;Password=hunter2|||t",
        "ssvb:Data Source=srv;Password=hunter2|||t",
        "pgx:host=srv;password=hunter2|||t",
        "sde:sa:hunter2@srv|||t",
        "Provider=SQLOLEDB.1;Password=hunter2;Data Source=srv",
        "\\\\sa:hunter2@srv\\share\\x.csv",
        "C:\\data\\x.csv|||Password=hunter2",
        "password = hunter2|||t",
    ] {
        for (input, output) in [(text, "odbc:DSN=wh|||s.o"), ("odbc:DSN=wh|||s.t", text)] {
            let f = with_files(input, output);
            let seen = everything(&f);
            assert!(!seen.contains("hunter2"), "{text}: {seen}");
        }
    }
}

#[test]
fn a_file_with_a_sheet_and_a_plain_path_are_still_files() {
    let f = with_files("C:\\data\\x.xlsx|||Sheet1$", "odbc:DSN=wh|||s.o");
    assert!(everything(&f).contains("x%2exlsx"), "{}", everything(&f));
    let f = with_files("data/in.csv", "odbc:DSN=wh|||s.o");
    assert!(everything(&f).contains("in%2ecsv"), "{}", everything(&f));
}

fn formula_chain(n: usize) -> Flow {
    let mut fields = String::from("<FormulaField expression=\"[a]\" field=\"f0\"/>");
    for i in 1..n {
        fields.push_str(&format!(
            "<FormulaField expression=\"[f{}] + 1\" field=\"f{i}\"/>",
            i - 1
        ));
    }
    through(
        "AlteryxBasePluginsGui.Formula.Formula",
        &format!("<FormulaFields>{fields}</FormulaFields>"),
    )
}

#[test]
fn a_chain_of_formula_fields_that_read_each_other_is_linear_in_size() {
    let small = sql(&formula_chain(1000)).len();
    let large = sql(&formula_chain(2000)).len();
    assert!(large < small * 5 / 2, "{small} then {large}");
}

#[test]
fn a_formula_chain_too_deep_to_stage_is_opaque_with_lineage_to_where_it_starts() {
    let f = formula_chain(200);
    assert!(
        f.warnings.iter().any(|w| w.contains("steps deep")),
        "{:?}",
        f.warnings
    );
    assert!(
        sql(&f).contains("ALTERYX_UNPARSED(f62)"),
        "{}",
        &sql(&f)[sql(&f).len() - 300..]
    );
}

#[test]
fn a_short_formula_chain_is_still_read_exactly() {
    let f = formula_chain(5);
    assert!(f.warnings.is_empty(), "{:?}", f.warnings);
    assert!(sql(&f).contains("(f3 + 1) AS f4"), "{}", sql(&f));
}

#[test]
fn a_line_comment_at_the_end_of_embedded_sql_does_not_take_the_closing_parenthesis() {
    let f = with_files(
        "odbc:DSN=wh|||SELECT a FROM s.t -- the source",
        "odbc:DSN=wh|||s.o",
    );
    assert!(sql(&f).contains("-- the source\n)"), "{}", sql(&f));
}

#[test]
fn a_connection_from_an_anchor_the_tool_does_not_have_is_reported() {
    let f = flow(
        &[
            table(1, "s.t", &[("a", "Int32")]),
            tool(
                2,
                "AlteryxBasePluginsGui.Unique.Unique",
                "<UniqueFields><Field field=\"a\"/></UniqueFields>",
                "",
            ),
            write(3, "s.out"),
        ],
        &[
            link(1, "Output", 2, "Input"),
            link(2, "Nonsense", 3, "Input"),
        ],
    );
    assert!(
        f.warnings
            .iter()
            .any(|w| w.contains("`nonsense`") && w.contains("not followed")),
        "{:?}",
        f.warnings
    );
}

#[test]
fn the_unique_tools_own_anchor_names_are_read() {
    for anchor in ["U", "Unique"] {
        let f = flow(
            &[
                table(1, "s.t", &[("a", "Int32")]),
                tool(
                    2,
                    "AlteryxBasePluginsGui.Unique.Unique",
                    "<UniqueFields><Field field=\"a\"/></UniqueFields>",
                    "",
                ),
                write(3, "s.out"),
            ],
            &[link(1, "Output", 2, "Input"), link(2, anchor, 3, "Input")],
        );
        assert!(f.warnings.is_empty(), "{anchor}: {:?}", f.warnings);
        assert!(sql(&f).contains("= 1"), "{}", sql(&f));
    }
    let f = flow(
        &[
            table(1, "s.t", &[("a", "Int32")]),
            tool(
                2,
                "AlteryxBasePluginsGui.Unique.Unique",
                "<UniqueFields><Field field=\"a\"/></UniqueFields>",
                "",
            ),
            write(3, "s.out"),
        ],
        &[link(1, "Output", 2, "Input"), link(2, "D", 3, "Input")],
    );
    assert!(sql(&f).contains("> 1"), "{}", sql(&f));
}

#[test]
fn a_union_by_position_follows_the_numbers_of_its_connections_not_the_file() {
    let c = |n: u32, from: u32| {
        format!(
            "<Connection name=\"#{n}\"><Origin ToolID=\"{from}\" Connection=\"Output\"/><Destination ToolID=\"3\" Connection=\"Input\"/></Connection>"
        )
    };
    let f = flow(
        &[
            table(
                1,
                "s.first",
                &[("amount", "Double"), ("region", "V_String")],
            ),
            table(
                2,
                "s.second",
                &[("region", "V_String"), ("amount", "Double")],
            ),
            tool(
                3,
                "AlteryxBasePluginsGui.Union.Union",
                "<Mode>ByPos</Mode>",
                "",
            ),
            write(4, "s.o"),
        ],
        &[c(2, 2), c(1, 1), link(3, "Output", 4, "Input")],
    );
    // The first input by number is s.first: its names are the output's, and s.second is read
    // by position under them.
    assert!(
        sql(&f).contains("SELECT region AS amount, amount AS region"),
        "{}",
        sql(&f)
    );
}

#[test]
fn a_dialect_comes_from_the_driver_and_the_scheme_not_from_names_a_user_chose() {
    use crate::flowsql::sql::dialect_of;
    assert_eq!(dialect_of("odbc:DSN=SalesArchive"), None);
    assert_eq!(dialect_of("odbc:DSN=x;Server=sparkle01"), None);
    assert_eq!(
        dialect_of("odbc:Driver={Simba Spark ODBC Driver};Host=h"),
        Some("databricks")
    );
    assert_eq!(
        dialect_of("Provider=SQLOLEDB.1;Data Source=srv"),
        Some("tsql")
    );
    assert_eq!(dialect_of("snowflake:account=a"), Some("snowflake"));
    assert_eq!(
        dialect_of("odbc:DRIVER={PostgreSQL Unicode};Server=h"),
        Some("postgres")
    );
}

#[test]
fn a_tool_with_many_fields_costs_in_proportion_to_them() {
    let time = |n: usize| {
        let cols: Vec<(String, &str)> = (0..n).map(|i| (format!("c{i}"), "Int32")).collect();
        let cols: Vec<(&str, &str)> = cols.iter().map(|(a, b)| (a.as_str(), *b)).collect();
        let renames: String = (0..n)
            .map(|i| format!("<SelectField field=\"c{i}\" selected=\"True\" rename=\"d{i}\"/>"))
            .collect();
        let text = doc(
            &[
                table(1, "s.t", &cols),
                tool(
                    2,
                    "AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect",
                    &format!("<SelectFields>{renames}</SelectFields>"),
                    "",
                ),
                write(3, "s.o"),
            ],
            &[link(1, "Output", 2, "Input"), link(2, "Output", 3, "Input")],
        );
        let start = std::time::Instant::now();
        read("w.yxmd", &text, &macros()).unwrap();
        start.elapsed().as_secs_f64()
    };
    let small = time(10_000).max(0.002);
    let large = time(40_000);
    assert!(
        large < small * 9.0,
        "{small} s then {large} s for four times the fields"
    );
}

#[test]
fn an_apps_action_tool_is_reported_as_a_replacement_made_at_run_time() {
    let f = flow(
        &[
            table(1, "s.t", &[("a", "Int32")]),
            tool(5, "AlteryxGuiToolkit.Action.Action", "", ""),
            write(3, "s.o"),
        ],
        &[link(1, "Output", 3, "Input")],
    );
    assert!(
        f.warnings
            .iter()
            .any(|w| w.contains("Action tool") && w.contains("when the app runs")),
        "{:?}",
        f.warnings
    );
    assert!(
        !f.warnings.iter().any(|w| w.contains("is not read")),
        "{:?}",
        f.warnings
    );
}
