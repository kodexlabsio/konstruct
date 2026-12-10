use super::expr::{Cx, translate};
use crate::flowsql::sql::Quote;

fn sql(text: &str) -> String {
    let field = |n: &str| (n.starts_with("IN_")).then(|| format!("src.{n}"));
    let lookup = |name: &str, args: &[String]| {
        (name == "lkp_rate").then(|| {
            format!(
                "(SELECT lk.RATE FROM rates AS lk WHERE lk.CCY = {})",
                args[0]
            )
        })
    };
    let cx = Cx {
        quote: Quote::Double,
        field: &field,
        lookup: &lookup,
    };
    translate(text, &cx).unwrap_or_else(|e| format!("!{e}"))
}

#[test]
fn iif_and_decode() {
    assert_eq!(
        sql("IIF(A > 1, 'x', 'y')"),
        "CASE WHEN (A > 1) THEN 'x' ELSE 'y' END"
    );
    assert_eq!(sql("IIF(A > 1, 'x')"), "CASE WHEN (A > 1) THEN 'x' END");
    assert_eq!(
        sql("DECODE(S, 'a', 1, 'b', 2, 0)"),
        "CASE S WHEN 'a' THEN 1 WHEN 'b' THEN 2 ELSE 0 END"
    );
    assert_eq!(
        sql("DECODE(TRUE, A < 1, 'lo', A < 9, 'mid', 'hi')"),
        "CASE WHEN (A < 1) THEN 'lo' WHEN (A < 9) THEN 'mid' ELSE 'hi' END"
    );
    assert_eq!(sql("DECODE(S, 'a', 1)"), "CASE S WHEN 'a' THEN 1 END");
}

#[test]
fn nulls_and_concatenation() {
    assert_eq!(sql("ISNULL(IN_A)"), "(src.IN_A IS NULL)");
    assert_eq!(
        sql("IN_A || ' ' || B"),
        "((COALESCE(src.IN_A, '') || ' ') || COALESCE(B, ''))"
    );
    assert_eq!(sql("CONCAT(A, B)"), "(COALESCE(A, '') || COALESCE(B, ''))");
    assert_eq!(
        sql("A || B + 1"),
        "(COALESCE(A, '') || COALESCE((B + 1), ''))"
    );
    assert_eq!(
        sql("(A || B) + 1"),
        "((COALESCE(A, '') || COALESCE(B, '')) + 1)"
    );
    assert_eq!(sql("SUBSTR(A, 0, 3)"), "SUBSTRING(A, 1, 3)");
}

#[test]
fn conversions() {
    assert_eq!(sql("TO_CHAR(A)"), "CAST(A AS VARCHAR)");
    assert_eq!(sql("TO_CHAR(D, 'YYYY-MM-DD')"), "TO_CHAR(D, 'YYYY-MM-DD')");
    assert_eq!(sql("TO_DATE(S, 'YYYYMMDD')"), "TO_DATE(S, 'YYYYMMDD')");
    assert_eq!(sql("TO_INTEGER(S)"), "CAST(S AS BIGINT)");
    assert_eq!(sql("TO_DECIMAL(S, 2)"), "CAST(S AS DECIMAL(38, 2))");
}

#[test]
fn strings_and_numbers() {
    assert_eq!(sql("LTRIM(RTRIM(S))"), "LTRIM(RTRIM(S))");
    assert_eq!(sql("SUBSTR(S, 1, 3)"), "SUBSTRING(S, 1, 3)");
    assert_eq!(sql("UPPER(S)"), "UPPER(S)");
    assert_eq!(sql("REPLACESTR(1, S, 'a', 'b')"), "REPLACE(S, 'a', 'b')");
    assert_eq!(sql("ROUND(A, 2) * 100 / B"), "((ROUND(A, 2) * 100) / B)");
    assert_eq!(sql("ABS(A)"), "ABS(A)");
}

#[test]
fn dates() {
    assert_eq!(sql("SYSDATE"), "CURRENT_TIMESTAMP");
    assert_eq!(sql("ADD_TO_DATE(D, 'DD', 7)"), "DATEADD('day', 7, D)");
    assert_eq!(sql("DATE_DIFF(A, B, 'MM')"), "DATEDIFF('month', B, A)");
}

#[test]
fn aggregates_with_a_filter_condition() {
    assert_eq!(sql("SUM(AMOUNT)"), "SUM(AMOUNT)");
    assert_eq!(
        sql("SUM(AMOUNT, STATUS = 'paid')"),
        "SUM(CASE WHEN (STATUS = 'paid') THEN AMOUNT END)"
    );
    assert_eq!(sql("COUNT(*)"), "COUNT(*)");
    assert_eq!(
        sql("COUNT(ID, ID > 5)"),
        "COUNT(CASE WHEN (ID > 5) THEN ID END)"
    );
    assert_eq!(sql("FIRST(A)"), "INFA_FIRST(A)");
}

#[test]
fn parameters_and_lookups() {
    assert_eq!(sql("$$LOAD_DATE"), "INFA_PARAMETER('$$LOAD_DATE')");
    assert_eq!(
        sql(":LKP.lkp_rate(CCY)"),
        "(SELECT lk.RATE FROM rates AS lk WHERE lk.CCY = CCY)"
    );
    assert_eq!(sql(":LKP.lkp_other(CCY, X)"), "INFA_LKP_LKP_OTHER(CCY, X)");
}

#[test]
fn unknown_functions_keep_their_arguments() {
    assert_eq!(sql("MD5(A, B + 1)"), "INFA_MD5(A, (B + 1))");
}

#[test]
fn errors_are_reported() {
    assert!(sql("IIF(A").starts_with('!'));
    assert!(sql("").starts_with('!'));
}

#[test]
fn concatenation_ranks_below_addition_and_above_comparison() {
    assert_eq!(
        sql("IN_A + 1 || IN_B - 2"),
        "(COALESCE((src.IN_A + 1), '') || COALESCE((src.IN_B - 2), ''))"
    );
    assert_eq!(
        sql("IN_A || IN_B = 'xy'"),
        "((COALESCE(src.IN_A, '') || COALESCE(src.IN_B, '')) = 'xy')"
    );
    assert_eq!(
        sql("NOT IN_A || 'x' = 'y'"),
        "(NOT ((COALESCE(src.IN_A, '') || 'x') = 'y'))"
    );
}
