use serde_json::json;

use super::{Origin, Purpose, origin, refusal, yaml_refusal};

#[test]
fn a_query_loads_only_data_files_inside_the_project() {
    for path in [
        ".env",
        "profiles.yml",
        "service_account.json",
        "credentials.csv",
        "data/.hidden.csv",
        "../outside.csv",
        "/etc/passwd",
        "C:/data/x.csv",
        "data/../../x.csv",
        "konstruct-out/graph.json",
        "target/run_results.json",
        "data/notes.txt",
        "models/orders.sql",
        "keys/client.pem",
        "data/api_tokens.csv",
        "prod.env",
    ] {
        assert!(refusal(path, Purpose::Data).is_some(), "{path}");
    }
    for path in [
        "data/orders.csv",
        "data/*.csv",
        "seeds/raw_customers.csv",
        "data/sales/2026.parquet",
        "data/events.jsonl",
        "data/orders.csv.gz",
        "data/authors.csv",
    ] {
        assert_eq!(refusal(path, Purpose::Data), None, "{path}");
    }
}

#[test]
fn read_file_reads_the_project_s_text_and_no_code_or_credential() {
    for path in [
        "service_account.json",
        "conftest.py",
        "main.tf",
        "infra/vars.hcl",
        "secrets.yml",
        "credentials.yml",
        "token.txt",
        "auth.yml",
        "konstruct.toml",
    ] {
        assert!(refusal(path, Purpose::Source).is_some(), "{path}");
    }
    for path in [
        "models/orders.sql",
        "definitions.yml",
        "README.md",
        "views/orders.lkml",
    ] {
        assert_eq!(refusal(path, Purpose::Source), None, "{path}");
    }
}

#[test]
fn an_edit_writes_only_files_a_check_covers() {
    for path in [
        "dbt_project.yml",
        "packages.yml",
        "conftest.py",
        "azure-pipelines.yml",
        ".github/workflows/ci.yml",
        "ci/deploy.yml",
        "data/extra.txt",
        "README.md",
        "data/orders.csv",
        "profiles.yml",
    ] {
        assert!(refusal(path, Purpose::Edit).is_some(), "{path}");
    }
    for path in [
        "models/orders.sql",
        "models/schema.yml",
        "views/orders.lkml",
        "definitions.yml",
    ] {
        assert_eq!(refusal(path, Purpose::Edit), None, "{path}");
    }
    let keys = |k: &[&str]| k.iter().map(|s| (*s).to_string()).collect::<Vec<_>>();
    assert_eq!(
        yaml_refusal("models/schema.yml", &keys(&["version", "models"])),
        None
    );
    assert_eq!(
        yaml_refusal("definitions.yml", &keys(&["version", "terms"])),
        None
    );
    let refused = yaml_refusal("models/ci.yml", &keys(&["trigger", "steps"])).unwrap();
    assert!(refused.contains("trigger, steps"), "{refused}");
    assert!(yaml_refusal("models/empty.yml", &[]).is_some());
}

fn of(tree: serde_json::Value) -> Origin {
    origin(&tree).unwrap()
}

#[test]
fn a_column_no_value_of_the_data_reaches_is_a_constant() {
    let col = json!(["col"]);
    let sum = json!(["agg", "sum", [col]]);
    // select 99999.99; max(5); sum(x) * 0 + 12345; abs(12345).
    assert_eq!(of(json!(["lit", 99999.99])), Origin::Constant);
    assert_eq!(of(json!(["agg", "max", [["lit", 5]]])), Origin::Constant);
    assert_eq!(
        of(json!([
            "op",
            "+",
            ["op", "*", sum, ["lit", 0]],
            ["lit", 12345]
        ])),
        Origin::Constant
    );
    assert_eq!(of(json!(["fn", "abs", [["lit", 12345]]])), Origin::Constant);
    assert_eq!(of(json!(["fn", "random", []])), Origin::Constant);
    // A union with a row the query states.
    assert_eq!(of(json!(["union", [sum, ["lit", 1]]])), Origin::Constant);
    // A CASE whose every branch is one literal, whatever its conditions read.
    assert_eq!(
        of(json!([
            "case",
            [["fn", "gt", [col, ["lit", 0]]]],
            [["lit", 12345], ["lit", 12345]]
        ])),
        Origin::Constant
    );
}

#[test]
fn a_literal_that_moves_a_value_of_the_data_chooses_it() {
    let col = json!(["col"]);
    let sum = json!(["agg", "sum", [col]]);
    for tree in [
        json!(["op", "+", sum, ["lit", 1000]]),
        json!(["op", "*", sum, ["lit", 1.2]]),
        json!(["fn", "greatest", [sum, ["lit", 99999]]]),
        json!(["agg", "sum", [["lit", 12345]]]),
        json!([
            "case",
            [["fn", "eq", [col, ["lit", null]]]],
            [sum, ["lit", 12345]]
        ]),
        json!(["case", [["lit", true]], [["lit", 12345], sum]]),
    ] {
        assert_eq!(of(tree.clone()), Origin::Chosen, "{tree}");
    }
}

#[test]
fn a_value_read_from_the_data_is_data_through_a_change_of_unit() {
    let col = json!(["col"]);
    let sum = json!(["agg", "sum", [col]]);
    for tree in [
        json!(["agg", "count", [["rows"]]]),
        json!(["agg", "count", [["lit", 1]]]),
        json!(["agg", "sum", [["lit", 1]]]),
        json!(["op", "/", sum, ["lit", 100]]),
        json!([
            "op",
            "*",
            ["lit", 100.0],
            ["op", "/", sum, ["agg", "count", [["rows"]]]]
        ]),
        json!(["op", "/", ["agg", "sum", [col]], ["lit", 86400]]),
        json!(["fn", "round", [sum, ["lit", 2]]]),
        json!(["fn", "coalesce", [sum, ["lit", 0]]]),
        json!(["fn", "date_trunc", [["lit", null], col]]),
        json!([
            "case",
            [["fn", "eq", [col, ["lit", null]]]],
            [["lit", 1], ["lit", 0]]
        ]),
        json!(["case", [["fn", "gt", [col, ["lit", 0]]]], [col, ["lit", 0]]]),
        json!(["neg", sum]),
    ] {
        assert_eq!(of(tree.clone()), Origin::Data, "{tree}");
    }
}

#[test]
fn a_tree_that_is_not_one_is_refused() {
    assert!(origin(&json!({"col": 1})).is_err());
    assert!(origin(&json!(["what"])).is_err());
    let mut deep = json!(["col"]);
    for _ in 0..300 {
        deep = json!(["neg", deep]);
    }
    assert!(origin(&deep).is_err());
}
