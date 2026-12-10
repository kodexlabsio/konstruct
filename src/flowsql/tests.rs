use super::expr::{Kind, Lang, MAX_DEPTH, Op, parse};
use super::sql;

fn alteryx(text: &str) -> Kind {
    parse(text, Lang::Alteryx).unwrap().kind
}

fn informatica(text: &str) -> Kind {
    parse(text, Lang::Informatica).unwrap().kind
}

#[test]
fn alteryx_fields_numbers_and_strings() {
    assert_eq!(alteryx("[Order Id]"), Kind::Field("Order Id".into()));
    assert_eq!(alteryx("12.5"), Kind::Num("12.5".into()));
    assert_eq!(alteryx("\"it's\""), Kind::Str("it's".into()));
    assert_eq!(alteryx("'say \"hi\"'"), Kind::Str("say \"hi\"".into()));
    assert_eq!(alteryx("'a\\'b'"), Kind::Str("a'b".into()));
}

#[test]
fn alteryx_row_references() {
    assert_eq!(alteryx("[Row-1:amount]"), Kind::Row(-1, "amount".into()));
    assert_eq!(alteryx("[Row+2:amount]"), Kind::Row(2, "amount".into()));
}

#[test]
fn alteryx_arithmetic_binds_tighter_than_comparison() {
    match alteryx("[a] + 2 * [b] > 3") {
        Kind::Bin(Op::Gt, left, _) => match left.kind {
            Kind::Bin(Op::Add, _, right) => assert!(matches!(right.kind, Kind::Bin(Op::Mul, _, _))),
            other => panic!("{other:?}"),
        },
        other => panic!("{other:?}"),
    }
}

#[test]
fn alteryx_single_equals_compares_and_double_ampersand_is_and() {
    assert!(matches!(alteryx("[a] = 1"), Kind::Bin(Op::Eq, _, _)));
    assert!(matches!(alteryx("[a] == 1"), Kind::Bin(Op::Eq, _, _)));
    assert!(matches!(alteryx("[a] != 1"), Kind::Bin(Op::Ne, _, _)));
    assert!(matches!(alteryx("[a] <> 1"), Kind::Bin(Op::Ne, _, _)));
    assert!(matches!(alteryx("[a] && [b]"), Kind::Bin(Op::And, _, _)));
    assert!(matches!(alteryx("[a] || [b]"), Kind::Bin(Op::Or, _, _)));
    assert!(matches!(
        alteryx("[a] and [b] or [c]"),
        Kind::Bin(Op::Or, _, _)
    ));
}

#[test]
fn alteryx_if_block_with_elseif_and_else() {
    match alteryx("IF [a] > 1 THEN 'x' ELSEIF [a] > 0 THEN 'y' ELSE 'z' ENDIF") {
        Kind::If(branches, other) => {
            assert_eq!(branches.len(), 2);
            assert!(other.is_some());
        }
        other => panic!("{other:?}"),
    }
    match alteryx("if [a] then 1 endif") {
        Kind::If(branches, other) => {
            assert_eq!(branches.len(), 1);
            assert!(other.is_none());
        }
        other => panic!("{other:?}"),
    }
}

#[test]
fn alteryx_functions_in_and_not() {
    assert_eq!(alteryx("Null()"), Kind::Call("Null".into(), vec![]));
    assert!(
        matches!(alteryx("IIF([a], 1, 2)"), Kind::Call(name, args) if name == "IIF" && args.len() == 3)
    );
    assert!(matches!(alteryx("[a] IN (1, 2, 3)"), Kind::In(_, items, false) if items.len() == 3));
    assert!(matches!(alteryx("NOT [a]"), Kind::Not(_)));
    assert!(matches!(alteryx("!([a])"), Kind::Not(_)));
    assert!(matches!(alteryx("-[a]"), Kind::Neg(_)));
    assert!(matches!(alteryx("true"), Kind::Bool(true)));
}

#[test]
fn alteryx_comments_are_skipped() {
    assert_eq!(alteryx("[a] // the field\n"), Kind::Field("a".into()));
    assert_eq!(alteryx("/* x */ [a]"), Kind::Field("a".into()));
}

#[test]
fn alteryx_bare_words_are_errors() {
    assert!(parse("amount + 1", Lang::Alteryx).is_err());
    assert!(parse("[a] +", Lang::Alteryx).is_err());
    assert!(parse("(1", Lang::Alteryx).is_err());
    assert!(parse("", Lang::Alteryx).is_err());
}

#[test]
fn informatica_ports_strings_and_concatenation() {
    assert_eq!(informatica("ORDER_ID"), Kind::Field("ORDER_ID".into()));
    assert_eq!(informatica("'it''s'"), Kind::Str("it's".into()));
    assert!(matches!(
        informatica("A || ' ' || B"),
        Kind::Bin(Op::Concat, _, _)
    ));
    assert!(matches!(informatica("A ^= B"), Kind::Bin(Op::Ne, _, _)));
    assert!(matches!(informatica("A != B"), Kind::Bin(Op::Ne, _, _)));
    assert!(matches!(
        informatica("A = B AND C > 1"),
        Kind::Bin(Op::And, _, _)
    ));
}

#[test]
fn informatica_calls_parameters_and_lookups() {
    assert!(matches!(informatica("IIF(ISNULL(A), 0, A)"), Kind::Call(name, _) if name == "IIF"));
    assert_eq!(
        informatica("$$LOAD_DATE"),
        Kind::Param("$$LOAD_DATE".into())
    );
    match informatica(":LKP.lkp_customer(CUST_ID)") {
        Kind::Lookup(name, args) => {
            assert_eq!(name, "lkp_customer");
            assert_eq!(args.len(), 1);
        }
        other => panic!("{other:?}"),
    }
    assert_eq!(informatica("NULL"), Kind::Null);
    assert_eq!(informatica("SYSDATE"), Kind::Field("SYSDATE".into()));
}

#[test]
fn informatica_comments_are_skipped() {
    assert_eq!(informatica("A -- why\n"), Kind::Field("A".into()));
    assert_eq!(informatica("A // why"), Kind::Field("A".into()));
}

#[test]
fn nesting_beyond_the_limit_is_refused_not_recursed_into() {
    let deep = format!("{}1{}", "(".repeat(100_000), ")".repeat(100_000));
    assert!(parse(&deep, Lang::Alteryx).is_err());
    let calls = format!("{}1{}", "f(".repeat(5_000), ")".repeat(5_000));
    assert!(parse(&calls, Lang::Informatica).is_err());
    let chain = (0..5_000).map(|_| "[a]").collect::<Vec<_>>().join(" - ");
    assert!(parse(&chain, Lang::Alteryx).is_err());
    let fine = (0..50).map(|_| "[a]").collect::<Vec<_>>().join(" + ");
    assert!(parse(&fine, Lang::Alteryx).is_ok());
    const { assert!(MAX_DEPTH >= 50) };
}

#[test]
fn identifiers_are_quoted_only_where_needed() {
    let q = sql::Quote::Double;
    assert_eq!(sql::ident("order_id", q), "order_id");
    assert_eq!(sql::ident("Order Id", q), "\"Order Id\"");
    assert_eq!(sql::ident("date", q), "\"date\"");
    assert_eq!(sql::ident("a\"b", q), "\"a\"\"b\"");
    assert_eq!(sql::ident("Order Id", sql::Quote::Backtick), "`Order Id`");
    assert_eq!(sql::string("it's"), "'it''s'");
}

#[test]
fn tables_are_written_in_the_dialects_quoting() {
    let q = sql::Quote::Double;
    assert_eq!(sql::table_name("[dbo].[orders]", q).unwrap(), "dbo.orders");
    assert_eq!(
        sql::table_name("\"Sales\".\"Order Lines\"", q).unwrap(),
        "Sales.\"Order Lines\""
    );
    assert_eq!(sql::table_name("db.s.t", q).unwrap(), "db.s.t");
    assert!(sql::table_name("select 1", q).is_none());
    assert!(sql::table_name("t; drop table x", q).is_none());
    assert!(sql::table_name("", q).is_none());
}

#[test]
fn queries_are_told_from_tables() {
    assert!(sql::is_query("  SELECT a FROM t"));
    assert!(sql::is_query("with x as (select 1) select * from x"));
    assert!(!sql::is_query("selected_rows"));
    assert!(!sql::is_query("dbo.orders"));
    assert_eq!(sql::single_query("select 1;").unwrap(), "select 1");
    assert!(sql::single_query("select 1; select 2").is_none());
    assert_eq!(
        sql::single_query("select ';' as s").unwrap(),
        "select ';' as s"
    );
}

#[test]
fn a_connection_names_its_dialect_and_nothing_else() {
    assert_eq!(
        sql::dialect_of("odbc:DRIVER={SQL Server};SERVER=x"),
        Some("tsql")
    );
    assert_eq!(sql::dialect_of("aka:Snowflake Prod"), None);
    assert_eq!(sql::dialect_of("odbc:DSN=warehouse"), None);
}

#[test]
fn a_file_is_a_relation_named_as_konstruct_names_files() {
    assert_eq!(
        sql::file_relation("CSV", "C:\\Data\\In.csv", sql::Quote::Double),
        "\"file\".\"csv\".\"c:/data/in%2ecsv\""
    );
}

#[test]
fn words_that_end_a_statement_early_are_quoted_as_names() {
    for word in ["qualify", "fetch", "QUALIFY", "top", "lateral"] {
        assert_eq!(sql::ident(word, sql::Quote::Double), format!("\"{word}\""));
    }
    assert_eq!(sql::ident("amount", sql::Quote::Double), "amount");
}
