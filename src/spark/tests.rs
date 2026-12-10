use super::*;

fn sqls(job: &Job) -> Vec<String> {
    job.statements.iter().map(|s| s.sql.clone()).collect()
}

fn py(text: &str) -> Job {
    read("job.py", text)
}

#[test]
fn a_table_read_and_written_is_one_statement() {
    let job = py("df = spark.read.table('raw.orders')\ndf.write.saveAsTable('mart.copy')\n");
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE mart.copy AS SELECT * FROM raw.orders"]
    );
    assert_eq!(job.statements[0].line, 2);
    assert!(job.problems.is_empty(), "{:?}", job.problems);
}

#[test]
fn a_select_is_a_subquery_over_its_source() {
    let job = py("import pyspark.sql.functions as F\n\
         spark.table('raw.orders').select('id', F.col('amount').alias('total')).write.saveAsTable('m.t')\n");
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE m.t AS SELECT id, amount AS total FROM raw.orders"]
    );
}

#[test]
fn filters_columns_and_aggregates_compose() {
    let job = py("from pyspark.sql import functions as F\n\
         o = spark.table('raw.orders')\n\
         d = (o.filter(F.col('status') == 'done')\n\
              .withColumn('net', F.col('amount') * 0.9)\n\
              .groupBy('day')\n\
              .agg(F.sum('net').alias('revenue'), F.countDistinct('id').alias('n')))\n\
         d.write.mode('append').saveAsTable('mart.daily')\n");
    let sql = &sqls(&job)[0];
    assert!(sql.starts_with("INSERT INTO mart.daily SELECT day, sum(net) AS revenue, COUNT(DISTINCT id) AS n FROM (SELECT * EXCEPT (net), (amount * 0.9) AS net FROM raw.orders WHERE ((status = 'done'))) AS _t GROUP BY day"), "{sql}");
}

#[test]
fn joins_keep_the_sides_names() {
    let job = py("a = spark.table('raw.a')\nb = spark.table('raw.b')\n\
         j = a.join(b, a['id'] == b['a_id'], 'left').select(a['x'], b['y'])\n\
         j.write.saveAsTable('m.j')\n");
    let sql = &sqls(&job)[0];
    assert!(sql.contains("SELECT a.x, b.y FROM (SELECT * FROM raw.a) AS a LEFT JOIN (SELECT * FROM raw.b) AS b ON (a.id = b.a_id)"), "{sql}");
}

#[test]
fn windows_cases_and_casts() {
    let job = py(
        "import pyspark.sql.functions as F\nfrom pyspark.sql import Window\n\
         w = Window.partitionBy('c').orderBy(F.col('d').desc())\n\
         spark.table('raw.o').withColumn('r', F.row_number().over(w))\
         .withColumn('k', F.when(F.col('a') > 1, 'x').otherwise('y'))\
         .withColumn('z', F.col('a').cast('int')).write.saveAsTable('m.t')\n",
    );
    let sql = &sqls(&job)[0];
    assert!(
        sql.contains("row_number() OVER (PARTITION BY c ORDER BY d DESC) AS r"),
        "{sql}"
    );
    assert!(
        sql.contains("CASE WHEN (a > 1) THEN 'x' ELSE 'y' END AS k"),
        "{sql}"
    );
    assert!(sql.contains("CAST(a AS int) AS z"), "{sql}");
}

#[test]
fn user_functions_are_followed_and_loops_unrolled() {
    let job = py("def clean(df):\n    return df.select('id')\n\
         for t in ['a', 'b']:\n    clean(spark.table('raw.' + t)).write.saveAsTable('m.' + t)\n");
    assert_eq!(
        sqls(&job),
        vec![
            "CREATE TABLE m.a AS SELECT id FROM raw.a",
            "CREATE TABLE m.b AS SELECT id FROM raw.b",
        ]
    );
}

#[test]
fn what_cannot_be_followed_is_reported() {
    let job = py(
        "spark.table(name).write.saveAsTable('m.t')\nspark.table('a.b').write.saveAsTable(other)\n",
    );
    assert!(job.statements.is_empty());
    assert_eq!(job.problems.len(), 2, "{:?}", job.problems);
}

#[test]
fn udfs_are_opaque_but_keep_their_arguments() {
    let job = py(
        "import pyspark.sql.functions as F\n@F.udf('string')\ndef f(x):\n    return x\n\
         spark.table('r.t').withColumn('y', f(F.col('x'))).write.saveAsTable('m.t')\n",
    );
    assert!(sqls(&job)[0].contains("f(x) AS y"), "{:?}", sqls(&job));
    assert!(job.problems.iter().any(|p| p.contains("UDF")));
}

#[test]
fn delta_live_tables_in_python() {
    let job = py("import dlt\nfrom pyspark.sql.functions import col\n\
         @dlt.table(name='clean')\n@dlt.expect_or_drop('valid', 'id IS NOT NULL')\n\
         def clean_orders():\n    return dlt.read('raw_orders').select(col('id'))\n\
         @dlt.view\ndef v():\n    return spark.read.table('LIVE.clean')\n");
    assert_eq!(
        sqls(&job),
        vec![
            "CREATE TABLE clean AS SELECT id FROM raw_orders",
            "CREATE OR REPLACE VIEW v AS SELECT * FROM clean",
        ]
    );
    assert_eq!(job.expectations[0].action, "drop");
    assert_eq!(job.expectations[0].target, "clean");
}

#[test]
fn databricks_notebooks_in_python_sql_and_json() {
    let notebook = "# Databricks notebook source\ndf = spark.table('raw.a')\n\
         # COMMAND ----------\n# MAGIC %sql\n# MAGIC create table m.s as select id from raw.a;\n\
         # COMMAND ----------\ndf.write.saveAsTable('m.p')\n";
    let job = py(notebook);
    assert_eq!(
        sqls(&job),
        vec![
            "create table m.s as select id from raw.a",
            "CREATE TABLE m.p AS SELECT * FROM raw.a"
        ]
    );
    let ipynb = r#"{"cells":[{"cell_type":"code","source":["df = spark.table('raw.a')\n","df.write.saveAsTable('m.p')"]},
        {"cell_type":"code","source":"%sql\ninsert into m.q select id from raw.a"},
        {"cell_type":"markdown","source":"spark.table('x')"}]}"#;
    let job = read("n.ipynb", ipynb);
    assert_eq!(job.statements.len(), 2, "{:?}", job);
}

#[test]
fn pipeline_sql_files() {
    let job = read(
        "p.sql",
        "CREATE OR REFRESH STREAMING TABLE s AS SELECT id FROM STREAM(LIVE.raw);\n",
    );
    assert_eq!(sqls(&job), vec!["CREATE TABLE s AS SELECT id FROM raw"]);
    assert!(looks_like(
        "p.sql",
        "create or refresh materialized view m as select 1"
    ));
    assert!(!looks_like("p.sql", "select 1"));
    // A materialized view in a warehouse is not a pipeline's.
    assert!(!looks_like(
        "p.sql",
        "create materialized view m as select 1"
    ));
}

#[test]
fn files_that_are_not_python_are_reported() {
    let job = py("def broken(:\n");
    assert_eq!(job.problems.len(), 1);
    assert!(job.problems[0].starts_with("job.py:1: not valid Python: "));
}

#[test]
fn writeto_and_insertinto_and_paths() {
    let job = py("df = spark.read.format('delta').load('/mnt/raw/orders')\n\
         df.writeTo('m.a').createOrReplace()\n\
         df.write.insertInto('m.b', overwrite=True)\n\
         df.write.format('delta').save('/mnt/out')\n");
    assert_eq!(
        sqls(&job),
        vec![
            "CREATE TABLE m.a AS SELECT * FROM `/mnt/raw/orders`",
            "INSERT OVERWRITE TABLE m.b SELECT * FROM `/mnt/raw/orders`",
            "CREATE TABLE `/mnt/out` AS SELECT * FROM `/mnt/raw/orders`",
        ]
    );
}

/// Whatever text a file holds, reading it gives problems and never a panic.
#[test]
fn hostile_text_never_panics() {
    let pieces = [
        "CREATE",
        "OR",
        "REFRESH",
        "STREAMING",
        "TABLE",
        "AS",
        "SELECT",
        "STREAM",
        "(",
        ")",
        "'",
        "\"",
        "`",
        ";",
        "--",
        "/*",
        "*/",
        "\\",
        "é",
        "日本",
        "LIVE.",
        "x",
        " ",
        "\n",
        "APPLY",
        "CHANGES",
        "INTO",
        "FROM",
        "CONSTRAINT",
        "EXPECT",
        "ON",
        "VIOLATION",
        "df",
        ".",
        "spark",
        "write",
        "saveAsTable",
        "select",
        "join",
        "=",
        "[",
        "]",
        "{",
        "}",
        "lambda",
        "def f():",
        "return",
        "@dlt.table",
        "import dlt",
        "# MAGIC %sql",
        "-- MAGIC %python",
        "%sql",
    ];
    let mut state = 0x2545_F491_4F6C_DD1Du64;
    let mut next = move || {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        state
    };
    for round in 0..3000 {
        let length = 1 + usize::try_from(next() % 40).unwrap_or(1);
        let text: String = (0..length)
            .map(|_| pieces[usize::try_from(next() % pieces.len() as u64).unwrap_or(0)])
            .collect::<Vec<_>>()
            .join(if round % 2 == 0 { " " } else { "" });
        let _ = read("a.sql", &text);
        let _ = read("a.py", &text);
        let _ = read("a.ipynb", &text);
        let _ = read("a.py", &format!("# Databricks notebook source\n{text}"));
        let _ = read("a.sql", &format!("-- Databricks notebook source\n{text}"));
    }
}

#[test]
fn a_name_bound_differently_in_two_branches_is_not_followed() {
    let job = py("a = spark.table('raw.a')\nb = spark.table('raw.b')\n\
         if mode == 'x':\n    df = a.select('id')\nelse:\n    df = b.select('id')\n\
         df.write.saveAsTable('mart.branch')\n");
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
    assert!(!job.problems.is_empty());
}

#[test]
fn a_name_bound_the_same_in_every_branch_is_followed() {
    let job = py("if mode == 'x':\n    t = 'raw.a'\nelse:\n    t = 'raw.a'\n\
         spark.table(t).write.saveAsTable('mart.same')\n");
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE mart.same AS SELECT * FROM raw.a"]
    );
}

#[test]
fn a_rebinding_in_a_branch_makes_the_name_unknown_after_it() {
    let job = py(
        "Q = 'insert into a.t select 1 as x'\nif prod:\n    Q = 'insert into p.t select id as x from raw.p'\n\
         spark.sql(Q)\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
}

#[test]
fn a_target_set_in_a_try_is_not_the_default() {
    let job = py(
        "T = 'dev.t'\ntry:\n    T = load()\nexcept Exception:\n    pass\n\
         spark.table('raw.o').write.saveAsTable(T)\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
}

#[test]
fn an_early_return_ends_the_function_and_branch_returns_that_differ_are_unknown() {
    let job = py(
        "def f(df, flag):\n    if flag:\n        return df.select('a')\n    return df.select('b')\n\
         f(spark.table('raw.o'), os.environ.get('F')).write.saveAsTable('mart.early')\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
    // A test the file settles picks its arm.
    let job = py(
        "def f(df, flag):\n    if flag:\n        return df.select('a')\n    return df.select('b')\n\
         f(spark.table('raw.o'), False).write.saveAsTable('mart.early')\n",
    );
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE mart.early AS SELECT b FROM raw.o"]
    );
    let job = py(
        "def g(df):\n    return df.select('a')\n    return df.select('b')\n\
         g(spark.table('raw.o')).write.saveAsTable('mart.first')\n",
    );
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE mart.first AS SELECT a FROM raw.o"]
    );
}

#[test]
fn a_function_sees_the_scope_it_was_defined_in_not_its_callers() {
    let job = py(
        "df = spark.table('raw.a')\ndef helper():\n    return df.select('x')\n\
         def main():\n    df = spark.table('raw.b')\n    helper().write.saveAsTable('mart.scope')\n\
         main()\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
}

#[test]
fn replacing_a_column_keeps_the_rest_of_the_table() {
    let job = py("import pyspark.sql.functions as F\n\
         spark.table('raw.orders').withColumn('amount', F.col('price') * F.col('qty'))\
         .write.saveAsTable('mart.wc')\n");
    assert_eq!(
        sqls(&job),
        vec![
            "CREATE TABLE mart.wc AS SELECT * EXCEPT (amount), (price * qty) AS amount FROM raw.orders"
        ]
    );
}

#[test]
fn a_positional_union_over_columns_that_moved_is_not_read() {
    let job = py("import pyspark.sql.functions as F\n\
         a = spark.table('raw.o').withColumnRenamed('id', 'order_id')\n\
         a.union(spark.table('raw.o')).write.saveAsTable('mart.renu')\n");
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
    assert!(
        job.problems.iter().any(|p| p.contains("by position")),
        "{:?}",
        job.problems
    );
}

#[test]
fn union_by_name_follows_the_names_not_the_positions() {
    let job = py(
        "a = spark.table('raw.a').select('x', 'y')\nb = spark.table('raw.b').select('y', 'x')\n\
         a.unionByName(b).write.saveAsTable('mart.u')\n",
    );
    assert_eq!(
        sqls(&job),
        vec![
            "CREATE TABLE mart.u AS SELECT x, y FROM raw.a UNION ALL SELECT x, y FROM (SELECT y, x FROM raw.b) AS _t"
        ]
    );
    let job =
        py("spark.table('raw.a').unionByName(spark.table('raw.b')).write.saveAsTable('mart.u')\n");
    assert!(sqls(&job).is_empty());
    assert!(!job.problems.is_empty());
}

#[test]
fn a_column_of_a_join_side_survives_only_where_the_sides_are_known() {
    let job = py(
        "import pyspark.sql.functions as F\na = spark.table('raw.a')\nb = spark.table('raw.b')\n\
         j = a.join(b, a['id'] == b['id'])\nk = j.withColumn('z', F.lit(1))\n\
         k.select(b['x'].alias('bx')).write.saveAsTable('mart.jx')\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
    let job = py("a = spark.table('raw.a')\nb = spark.table('raw.b')\n\
         a.join(b, a.id == b.id).select(a.id, b.x).write.saveAsTable('mart.jsel')\n");
    assert!(
        sqls(&job)[0].contains("SELECT a.id, b.x FROM"),
        "{:?}",
        sqls(&job)
    );
}

#[test]
fn drop_takes_a_column_of_the_frame_and_reports_anything_else() {
    let job = py(
        "import pyspark.sql.functions as F\ndf = spark.table('raw.o')\n\
         df.drop(F.col('secret')).write.saveAsTable('m.a')\ndf.drop(df.secret).write.saveAsTable('m.b')\n",
    );
    assert_eq!(sqls(&job).len(), 2);
    assert!(
        sqls(&job).iter().all(|s| s.contains("EXCEPT (secret)")),
        "{:?}",
        sqls(&job)
    );
    let job = py(
        "import pyspark.sql.functions as F\nspark.table('raw.o').drop(F.upper('x')).write.saveAsTable('m.c')\n",
    );
    assert!(sqls(&job).is_empty());
}

#[test]
fn group_keys_keep_their_alias_and_aggregates_their_text_as_name() {
    let job = py("import pyspark.sql.functions as F\n\
         spark.table('raw.o').groupBy(F.col('d').alias('day')).agg(F.sum('amt')).write.saveAsTable('m.g')\n");
    let sql = &sqls(&job)[0];
    assert!(sql.contains("d AS day"), "{sql}");
    assert!(sql.contains("AS `sum(amt)`"), "{sql}");
    assert!(sql.contains("GROUP BY d"), "{sql}");
}

#[test]
fn text_that_doubles_is_refused_at_a_bound() {
    let mut doubling = String::from("s = 'select 1'\n");
    for _ in 0..32 {
        doubling.push_str("s = s + s\n");
    }
    doubling.push_str("spark.sql(s)\n");
    let job = py(&doubling);
    assert!(job.statements.is_empty());
    assert!(
        job.problems.iter().any(|p| p.contains("too large")),
        "{:?}",
        job.problems
    );

    let mut frames = String::from("df = spark.table('raw.o')\n");
    for _ in 0..28 {
        frames.push_str("df = df.union(df)\n");
    }
    frames.push_str("df.write.saveAsTable('mart.dbl')\n");
    let job = py(&frames);
    assert!(job.statements.is_empty());
    assert!(
        job.problems.iter().any(|p| p.contains("too large")),
        "{:?}",
        job.problems
    );

    let mut strings = String::from("s = 'x'\n");
    for _ in 0..40 {
        strings.push_str("s = f'{s}{s}'\n");
    }
    strings.push_str("spark.sql(s)\n");
    assert!(py(&strings).statements.is_empty());

    let mut lists = String::from("L = [1, 2, 3]\n");
    for _ in 0..40 {
        lists.push_str("L = [*L, *L]\n");
    }
    assert!(py(&lists).statements.is_empty());
}

#[test]
fn a_chain_of_with_columns_is_cut_before_the_analysis_would_recurse_over_it() {
    let mut text = String::from("import pyspark.sql.functions as F\ndf = spark.table('raw.o')\n");
    // Each reads the column the one before made, so none can share a select.
    text.push_str("df = df.withColumn('c0', F.lit(0))\n");
    for i in 1..400 {
        text.push_str(&format!(
            "df = df.withColumn('c{i}', F.col('c{p}') + 1)\n",
            p = i - 1
        ));
    }
    text.push_str("df.write.saveAsTable('mart.wide')\n");
    let job = py(&text);
    assert!(job.statements.is_empty());
    assert!(
        job.problems.iter().any(|p| p.contains("too deeply nested")),
        "{:?}",
        job.problems
    );
}

#[test]
fn methods_and_comprehensions_are_read() {
    let job = py(
        "class Job:\n    def __init__(self):\n        self.spark = make()\n\
         \x20   def run(self):\n        self.spark.sql(\"create table mart.cls as select id from raw.a\")\n\
         [spark.sql(q) for q in [\"create table mart.comp as select id from raw.a\"]]\n\
         ok = (x := spark.sql(\"create table mart.walrus as select id from raw.a\"))\n",
    );
    let all = sqls(&job).join("\n");
    for table in ["mart.cls", "mart.comp", "mart.walrus"] {
        assert!(all.contains(table), "{table} missing in {all}");
    }
}

#[test]
fn a_temporary_view_is_read_where_it_is_used_and_is_no_relation() {
    let job = py(
        "spark.table('raw.secret').select('id', 'v').createOrReplaceTempView('staging')\n\
         spark.sql('create table mart.one as select id, v from staging')\n\
         spark.table('staging').write.saveAsTable('mart.two')\n",
    );
    let all = sqls(&job);
    assert_eq!(all.len(), 2, "{all:?}");
    assert!(
        all[0]
            .starts_with("create table mart.one as WITH staging AS (SELECT id, v FROM raw.secret"),
        "{}",
        all[0]
    );
    assert!(all[1].contains("raw.secret"), "{}", all[1]);
    assert!(all.iter().all(|s| !s.contains("TEMPORARY VIEW")));
    // A name another file made is not this file's.
    let other = py("spark.sql('create table mart.three as select id from staging')\n");
    assert_eq!(
        sqls(&other),
        vec!["create table mart.three as select id from staging"]
    );
    let invalid = py("spark.table('raw.a').createOrReplaceTempView('a b')\n");
    assert!(!invalid.problems.is_empty());
}

#[test]
fn live_is_a_pipeline_prefix_only_in_a_pipeline() {
    let plain = py("spark.table('live.events').write.saveAsTable('m.t')\n");
    assert_eq!(
        sqls(&plain),
        vec!["CREATE TABLE m.t AS SELECT * FROM live.events"]
    );
    let pipeline = py("import dlt\n@dlt.table\ndef t():\n    return spark.table('LIVE.events')\n");
    assert_eq!(
        sqls(&pipeline),
        vec!["CREATE TABLE t AS SELECT * FROM events"]
    );
    let sql =
        py("import dlt\n@dlt.table\ndef t():\n    return spark.sql('select a from LIVE.events')\n");
    assert!(
        sqls(&sql).contains(&"CREATE TABLE t AS select a from events\n".to_owned()),
        "{:?}",
        sqls(&sql)
    );
}

#[test]
fn a_dataset_whose_name_is_built_at_run_time_is_reported_and_skipped() {
    let job = py(
        "import dlt\nname = make()\n@dlt.table(name=name)\ndef t():\n    return spark.table('raw.a')\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
    assert!(!job.problems.is_empty());
}

#[test]
fn only_pipeline_syntax_at_the_start_of_a_statement_makes_a_pipeline() {
    use super::sql::is_pipeline;
    assert!(is_pipeline(
        "CREATE OR REFRESH STREAMING TABLE t AS SELECT 1"
    ));
    assert!(is_pipeline("-- c\nCREATE LIVE TABLE t AS SELECT 1;"));
    assert!(is_pipeline(
        "APPLY CHANGES INTO LIVE.t FROM STREAM(s) KEYS (id) SEQUENCE BY ts"
    ));
    assert!(!is_pipeline(
        "-- a streaming table, create or refresh\nSELECT 1"
    ));
    assert!(!is_pipeline("SELECT 'live table' AS note FROM t"));
    assert!(!is_pipeline("CREATE TABLE streaming_tables AS SELECT 1"));
    assert!(!is_pipeline("/* CREATE OR REFRESH */ SELECT 1"));
}

#[test]
fn a_column_named_stream_survives_a_pipeline_query() {
    let job = read(
        "p.sql",
        "CREATE OR REFRESH STREAMING TABLE t AS SELECT stream, id FROM STREAM(LIVE.s);\n",
    );
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE t AS SELECT stream, id FROM s"]
    );
}

#[test]
fn change_feeds_keep_their_columns_and_history_and_record_their_keys() {
    let job = read(
        "p.sql",
        "CREATE OR REFRESH STREAMING TABLE scd2;\n\
         APPLY CHANGES INTO LIVE.scd2 FROM STREAM(LIVE.src) KEYS (id) SEQUENCE BY ts COLUMNS * EXCEPT (op) STORED AS SCD TYPE 2;\n\
         CREATE OR REFRESH STREAMING TABLE picked;\n\
         APPLY CHANGES INTO LIVE.picked FROM STREAM(LIVE.src) KEYS (id) SEQUENCE BY ts COLUMNS id, v;\n",
    );
    assert_eq!(
        sqls(&job),
        vec![
            "CREATE TABLE scd2 AS SELECT * EXCEPT (op), ts AS __START_AT, ts AS __END_AT FROM src",
            "CREATE TABLE picked AS SELECT id, v FROM src",
        ]
    );
    assert_eq!(job.feeds.len(), 2);
    assert_eq!(job.feeds[0].keys, vec!["id"]);
    assert_eq!(job.feeds[0].sequence.as_deref(), Some("ts"));
    assert_eq!(job.feeds[0].scd_type, 2);
    let python = py("import dlt\nfrom pyspark.sql.functions import col\n\
         dlt.create_streaming_table('scd')\n\
         dlt.apply_changes(target='scd', source='src', keys=['id'], sequence_by=col('ts'), except_column_list=['op'], stored_as_scd_type=2)\n");
    assert_eq!(
        sqls(&python),
        vec!["CREATE TABLE scd AS SELECT * EXCEPT (op), ts AS __START_AT, ts AS __END_AT FROM src"]
    );
    assert_eq!(python.feeds[0].keys, vec!["id"]);
    let unsure = py(
        "import dlt\ndlt.apply_changes(target='t', source='s', keys=['id'], sequence_by=None, stored_as_scd_type=2)\n",
    );
    assert!(sqls(&unsure).is_empty());
    assert!(!unsure.problems.is_empty());
}

#[test]
fn a_shell_line_does_not_make_a_notebook_unreadable() {
    let notebook = r#"{"cells":[
        {"cell_type":"code","source":["!pip install x\n","%pip install y\n","df = spark.table('raw.a')\n"]},
        {"cell_type":"code","source":["%%sql\n","create table m.s as select id from raw.a"]},
        {"cell_type":"code","source":["df.write.saveAsTable('m.t')"]}]}"#;
    let job = read("n.ipynb", notebook);
    let all = sqls(&job);
    assert!(
        all.iter().any(|s| s.starts_with("CREATE TABLE m.t")),
        "{all:?} {:?}",
        job.problems
    );
    assert!(all.iter().any(|s| s.contains("m.s")), "{all:?}");
    assert!(job.problems.is_empty(), "{:?}", job.problems);
}

#[test]
fn a_sql_notebook_with_a_python_cell_is_looked_for() {
    let text = "-- Databricks notebook source\nselect 1;\n-- COMMAND ----------\n-- MAGIC %python\n-- MAGIC spark.table('raw.a').write.saveAsTable('m.t')\n";
    assert!(looks_like("nb.sql", text));
    assert!(!looks_like("plain.sql", "select 1 from t"));
}

#[test]
fn a_write_to_an_unknown_place_is_reported() {
    let job = py("df = spark.table('raw.o')\ndf.write.format('delta').mode('overwrite').save()\n");
    assert!(sqls(&job).is_empty());
    assert!(!job.problems.is_empty(), "{:?}", job.problems);
    let job = py("from mylib import load\nload(spark, 'raw.o').write.saveAsTable('mart.silent')\n");
    assert!(sqls(&job).is_empty());
    assert!(!job.problems.is_empty());
}

#[test]
fn insert_into_warns_that_it_matches_by_position() {
    let job = py("spark.table('raw.o').select('b', 'a').write.insertInto('mart.ii')\n");
    assert_eq!(sqls(&job).len(), 1);
    assert!(
        job.problems.iter().any(|p| p.contains("by position")),
        "{:?}",
        job.problems
    );
}

#[test]
fn a_dataframe_named_like_a_sql_keyword_is_a_valid_qualifier() {
    let job = py(
        "left = spark.table('raw.a')\nright = spark.table('raw.b')\n\
         left.join(right, left['id'] == right['id']).select(left['x'], right['y']).write.saveAsTable('m.t')\n",
    );
    let sql = &sqls(&job)[0];
    assert!(
        sql.contains("AS `right`") && sql.contains("`right`.y") && sql.contains("`left`.x"),
        "{sql}"
    );
}

#[test]
fn a_pipeline_file_that_only_applies_changes_is_looked_for() {
    let text = "import dlt\ndlt.create_streaming_table('scd')\ndlt.apply_changes(target='scd', source='s', keys=['id'], sequence_by='ts')\n";
    assert!(looks_like("cdc.py", text));
}

#[test]
fn an_aggregate_given_as_text_keeps_the_alias_it_has() {
    let job = py("import pyspark.sql.functions as F\n\
         spark.table('raw.o').groupBy('id').agg(F.expr('sum(amount) as total')).write.saveAsTable('m.g')\n");
    let sql = &sqls(&job)[0];
    assert!(
        sql.contains("sum(amount) as total FROM") && !sql.contains("AS `"),
        "{sql}"
    );
}

// Round two: scope, branches, views.

fn problems_of(job: &Job) -> String {
    job.problems.join("\n")
}

#[test]
fn views_that_read_views_are_emitted_once_each() {
    // Each view reads the one before it twice: inlined, the text doubles with every view.
    let build = |n: usize| {
        let mut text = String::from("CREATE TEMPORARY VIEW v0 AS SELECT id FROM raw.t;\n");
        for i in 1..n {
            text.push_str(&format!(
                "CREATE TEMPORARY VIEW v{i} AS SELECT a.id FROM v{p} a JOIN v{p} b ON a.id = b.id;\n",
                p = i - 1
            ));
        }
        text.push_str(&format!("CREATE TABLE out AS SELECT id FROM v{};\n", n - 1));
        read("n.sql", &text)
    };
    let small = build(10);
    let large = build(20);
    assert_eq!(small.statements.len(), 1, "{}", problems_of(&small));
    assert_eq!(large.statements.len(), 1, "{}", problems_of(&large));
    let (a, b) = (small.statements[0].sql.len(), large.statements[0].sql.len());
    assert!(b < a * 3, "{a} then {b} bytes: the views are inlined");
    // A chain far too long for a statement is reported, not built.
    let huge = build(4000);
    assert!(
        huge.statements
            .iter()
            .all(|s| s.sql.len() < (1 << 20) + 4096)
    );
}

#[test]
fn many_views_are_read_in_linear_time() {
    let build = |n: usize| {
        let mut text = String::new();
        for i in 0..n {
            text.push_str(&format!(
                "CREATE TEMPORARY VIEW w{i} AS SELECT id FROM raw.t{i};\n"
            ));
        }
        text.push_str("CREATE TABLE out AS SELECT id FROM w0;\n");
        text
    };
    let (small, large) = (build(500), build(4000));
    let (a, b) = (read("n.sql", &small).steps, read("n.sql", &large).steps);
    assert!(a > 0 && b < a * 12, "{a} steps for 500 views, {b} for 4000");
}

#[test]
fn views_made_in_python_stay_bounded() {
    let build = |n: usize| {
        let mut text = String::from("df = spark.table('raw.t')\n");
        for i in 0..n {
            text.push_str(&format!(
                "df = df.union(df)\ndf.createOrReplaceTempView('v{i}')\n"
            ));
        }
        text.push_str("spark.table('v0').write.saveAsTable('mart.out')\n");
        text
    };
    let job = py(&build(64));
    assert!(
        job.statements
            .iter()
            .all(|s| s.sql.len() < (1 << 20) + 4096),
        "a statement is unbounded"
    );
}

#[test]
fn many_elif_arms_and_ifs_are_read_in_linear_time() {
    let elif = |n: usize| {
        let mut text = String::from("df = spark.table('raw.t')\nx = 0\n");
        for i in 0..n {
            let word = if i == 0 { "if" } else { "elif" };
            text.push_str(&format!("{word} cond{i}:\n    df = df.select('c{i}')\n"));
        }
        text.push_str("df.write.saveAsTable('mart.out')\n");
        text
    };
    let (small, large) = (elif(250), elif(1000));
    let (a, b) = (py(&small).steps, py(&large).steps);
    assert!(b < a * 6, "{a} steps for 250 arms, {b} for 1000");
    let ifs = |n: usize| {
        let mut text = String::from("df = spark.table('raw.t')\n");
        for i in 0..n {
            text.push_str(&format!("if cond{i}:\n    y{i} = 1\n"));
        }
        text.push_str("df.write.saveAsTable('mart.out')\n");
        text
    };
    let (small, large) = (ifs(500), ifs(2000));
    let (a, b) = (py(&small).steps, py(&large).steps);
    assert!(b < a * 6, "{a} steps for 500 ifs, {b} for 2000");
}

#[test]
fn a_closure_sees_the_name_as_it_is_when_it_runs() {
    let job = py(
        "def job():\n    src = 'raw.a'\n    def load():\n        return spark.table(src).select('x')\n\
                  \x20   src = 'raw.b'\n    load().write.saveAsTable('mart.closure')\njob()\n",
    );
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE mart.closure AS SELECT x FROM raw.b"],
        "{}",
        problems_of(&job)
    );
}

#[test]
fn a_default_is_what_it_was_where_the_function_was_defined() {
    let job = py(
        "src = 'raw.a'\ndef load(t=src):\n    return spark.table(t).select('x')\n\
                  src = 'raw.b'\nload().write.saveAsTable('mart.default')\n",
    );
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE mart.default AS SELECT x FROM raw.a"],
        "{}",
        problems_of(&job)
    );
}

#[test]
fn global_and_nonlocal_names_are_not_followed() {
    let job = py(
        "src = 'raw.a'\ndef flip():\n    global src\n    src = 'raw.b'\nflip()\n\
                  spark.table(src).select('x').write.saveAsTable('mart.g')\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
    let job = py(
        "def job():\n    src = 'raw.a'\n    def flip():\n        nonlocal src\n        src = 'raw.b'\n\
                  \x20   flip()\n    spark.table(src).select('x').write.saveAsTable('mart.n')\njob()\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
}

#[test]
fn a_class_body_does_not_bind_its_methods_in_the_scope_around_it() {
    let job = py(
        "def load():\n    return spark.table('raw.right').select('x')\n\
                  class K:\n    def load(self):\n        return spark.table('raw.wrong').select('x')\n\
                  load().write.saveAsTable('mart.shadow')\n",
    );
    let all = sqls(&job).join("\n");
    assert!(
        all.contains("mart.shadow AS SELECT x FROM raw.right"),
        "{all}"
    );
}

#[test]
fn a_dict_or_list_changed_in_place_is_not_followed() {
    for text in [
        "cfg = {'src': 'raw.a'}\ncfg['src'] = 'raw.b'\nspark.table(cfg['src']).select('x').write.saveAsTable('mart.dm')\n",
        "cfg = {'src': 'raw.a'}\ncfg.update({'src': 'raw.b'})\nspark.table(cfg['src']).select('x').write.saveAsTable('mart.dm')\n",
        "lst = ['raw.a']\nlst[0] = 'raw.c'\nspark.table(lst[0]).select('x').write.saveAsTable('mart.dm')\n",
        "lst = ['raw.a']\nlst.append('raw.b')\nspark.table(lst[0]).select('x').write.saveAsTable('mart.dm')\n",
        "def add(c):\n    c['src'] = 'raw.b'\ncfg = {'src': 'raw.a'}\nadd(cfg)\nspark.table(cfg['src']).select('x').write.saveAsTable('mart.dm')\n",
    ] {
        let job = py(text);
        assert!(sqls(&job).is_empty(), "{text}: {:?}", sqls(&job));
    }
}

#[test]
fn match_cases_are_alternatives() {
    let job = py(
        "df = spark.table('raw.a').select('x')\nmatch mode:\n    case 'full':\n        df = spark.table('raw.b')\n\
                  \x20   case _:\n        pass\ndf.write.saveAsTable('mart.m')\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
    let job = py(
        "match mode:\n    case 'full':\n        spark.table('raw.a').write.saveAsTable('mart.full')\n\
                  \x20   case _:\n        spark.table('raw.b').write.saveAsTable('mart.inc')\n",
    );
    assert_eq!(sqls(&job).len(), 2, "{}", problems_of(&job));
}

#[test]
fn continue_and_break_end_the_turn() {
    let job = py("for t in ['a', 'b']:\n    if t == 'a':\n        continue\n\
                  \x20   spark.table('raw.' + t).write.saveAsTable('mart.fb_' + t)\n");
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE mart.fb_b AS SELECT * FROM raw.b"],
        "{}",
        problems_of(&job)
    );
    let job = py("for t in ['a', 'b']:\n    if t == 'a':\n        break\n\
                  \x20   spark.table('raw.' + t).write.saveAsTable('mart.fb_' + t)\n");
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
}

#[test]
fn a_walrus_in_a_comprehension_binds_in_the_scope_around_it() {
    let job = py(
        "df = spark.table('raw.a')\n[(df := spark.table('raw.b')) for _ in [1]]\n\
                  df.select('x').write.saveAsTable('mart.walrus')\n",
    );
    assert_eq!(
        sqls(&job),
        vec!["CREATE TABLE mart.walrus AS SELECT x FROM raw.b"],
        "{}",
        problems_of(&job)
    );
}

#[test]
fn temp_views_are_shared_by_python_and_sql_cells_and_scoped_to_the_file() {
    // A Python view is read by a later SQL cell of the notebook.
    let job = read(
        "nb.py",
        "# Databricks notebook source\nspark.table('raw.one').createOrReplaceTempView('staged')\n\
         # COMMAND ----------\n# MAGIC %sql\n# MAGIC CREATE TABLE mart.s AS SELECT id FROM staged\n",
    );
    let all = sqls(&job).join("\n");
    assert!(
        all.contains("raw.one") && all.contains("mart.s"),
        "{all} {}",
        problems_of(&job)
    );
    // A SQL cell's view is read by the next.
    let job = read(
        "nb.sql",
        "-- Databricks notebook source\nCREATE TEMPORARY VIEW stage AS SELECT id FROM raw.one;\n\
         -- COMMAND ----------\nCREATE TABLE mart.s AS SELECT id FROM stage;\n",
    );
    let all = sqls(&job).join("\n");
    assert!(all.contains("raw.one"), "{all} {}", problems_of(&job));
    // `spark.sql` can make a view too, and it is no global relation.
    let job = py(
        "spark.sql('CREATE OR REPLACE TEMP VIEW v AS SELECT secret FROM raw.one')\n\
                  spark.sql('CREATE TABLE mart.sv AS SELECT secret FROM v')\n",
    );
    let all = sqls(&job).join("\n");
    assert!(
        all.contains("WITH v AS") && !all.contains("CREATE OR REPLACE"),
        "{all}"
    );
}

#[test]
fn a_view_made_differently_in_two_arms_is_reported_when_read() {
    let job = py(
        "if cond:\n    spark.table('raw.a').createOrReplaceTempView('v')\nelse:\n    spark.table('raw.b').createOrReplaceTempView('v')\n\
                  spark.table('v').write.saveAsTable('mart.bv')\n",
    );
    assert!(sqls(&job).is_empty(), "{:?}", sqls(&job));
    assert!(
        problems_of(&job).contains("not known"),
        "{}",
        problems_of(&job)
    );
}

#[test]
fn a_view_with_columns_names_them() {
    let job = read(
        "v.sql",
        "CREATE TEMPORARY VIEW renamed (order_id, total) AS SELECT id, amount FROM raw.o;\n\
         CREATE TABLE out AS SELECT order_id, total FROM renamed;\n",
    );
    let all = sqls(&job).join("\n");
    assert!(all.contains("`order_id`, `total`) AS ("), "{all}");
}

#[test]
fn a_statements_own_cte_wins_over_a_view() {
    let job = read(
        "v.sql",
        "CREATE TEMPORARY VIEW v AS SELECT 1 AS a FROM raw.view_side;\n\
         CREATE TABLE out AS WITH v AS (SELECT 2 AS a FROM raw.cte_side) SELECT a FROM v;\n",
    );
    let all = sqls(&job).join("\n");
    assert!(!all.contains("view_side"), "{all}");
}

#[test]
fn aggregates_are_named_as_spark_names_them() {
    let job = py("df = spark.table('raw.o')\n\
                  df.groupBy('k').agg(F.count('*')).withColumnRenamed('count(1)', 'n').write.saveAsTable('mart.cnt')\n\
                  df.groupBy('k').agg(F.sum('v')).withColumnRenamed('sum(v)', 'total').write.saveAsTable('mart.sumr')\n\
                  df.groupBy('k').agg(F.mean('v')).withColumnRenamed('avg(v)', 'm').write.saveAsTable('mart.meanr')\n");
    let all = sqls(&job).join("\n");
    assert!(all.contains("COUNT(*) AS `count(1)`"), "{all}");
    assert!(all.contains("sum(v) AS `sum(v)`"), "{all}");
    assert!(all.contains("AVG(v) AS `avg(v)`"), "{all}");
    assert!(all.contains("EXCEPT (`sum(v)`)"), "{all}");
    assert!(all.contains("EXCEPT (`avg(v)`)"), "{all}");
}

#[test]
fn unaliased_select_items_are_named_as_spark_names_them() {
    let job = py(
        "df = spark.table('raw.o')\ndf.select(F.sum('v')).write.saveAsTable('mart.a')\n\
                  df.select(F.upper('name')).write.saveAsTable('mart.b')\n\
                  df.select(F.col('a') + 1).write.saveAsTable('mart.c')\n\
                  df.select(F.col('a').cast('int')).write.saveAsTable('mart.d')\n",
    );
    let all = sqls(&job).join("\n");
    assert!(all.contains("SELECT sum(v) AS `sum(v)` FROM"), "{all}");
    assert!(all.contains("AS `upper(name)`"), "{all}");
    assert!(all.contains("AS `(a + 1)`"), "{all}");
    assert!(all.contains("CAST(a AS int) AS a"), "{all}");
}

#[test]
fn column_names_are_matched_without_regard_to_case() {
    let job = read(
        "t.py",
        "df = spark.sql('SELECT id, secret FROM raw.t')\n\
         df.drop('SECRET').write.saveAsTable('mart.d')\n",
    );
    // The columns of a `spark.sql` frame are not known here, so it is a star exception; the
    // analysis matches names without regard to case.
    assert!(
        sqls(&job).iter().any(|s| s.contains("EXCEPT (SECRET)")),
        "{:?}",
        sqls(&job)
    );
    let job = py("df = spark.table('raw.t').select('id', 'secret')\n\
                  df.drop('SECRET').write.saveAsTable('mart.d')\n\
                  df.withColumn('SECRET', F.lit(1)).write.saveAsTable('mart.w')\n\
                  df.withColumnRenamed('SECRET', 'x').write.saveAsTable('mart.r')\n");
    let all = sqls(&job).join("\n");
    assert!(
        all.contains("mart.d AS SELECT id FROM (SELECT id, secret FROM raw.t)"),
        "{all}"
    );
    assert!(all.contains("1 AS SECRET"), "{all}");
    assert!(all.contains("secret AS x"), "{all}");
}

#[test]
fn a_join_of_frames_with_unknown_order_has_an_unknown_order() {
    let job = py("w = spark.table('raw.u1').withColumn('x', F.lit(1))\n\
                  j = w.join(spark.table('raw.k'), 'id')\n\
                  j.union(spark.table('raw.other')).write.saveAsTable('mart.ju')\n\
                  w.createOrReplaceTempView('wv')\n\
                  spark.table('wv').union(spark.table('raw.u1')).write.saveAsTable('mart.vu')\n\
                  w.write.saveAsTable('mart.w')\n");
    let all = sqls(&job).join("\n");
    assert!(
        !all.contains("mart.ju") && !all.contains("mart.vu"),
        "{all}"
    );
    assert!(
        problems_of(&job).contains("by position"),
        "{}",
        problems_of(&job)
    );
    assert!(
        problems_of(&job).contains("column order of mart.w"),
        "{}",
        problems_of(&job)
    );
}

#[test]
fn insert_into_is_recorded_as_tables_only() {
    let job = py("spark.table('raw.o').select('b').write.insertInto('mart.ii')\n");
    assert_eq!(job.statements.len(), 1);
    assert!(job.statements[0].table_only);
    assert!(
        problems_of(&job).contains("insertInto"),
        "{}",
        problems_of(&job)
    );
}

#[test]
fn the_mode_given_to_a_write_is_the_mode() {
    let job = py(
        "spark.table('raw.o').write.saveAsTable('mart.k', mode='append')\n\
                  spark.table('raw.o').write.saveAsTable('mart.p', None, 'overwrite')\n",
    );
    let all = sqls(&job);
    assert!(
        all.iter().any(|s| s.starts_with("INSERT INTO mart.k ")),
        "{all:?}"
    );
    assert!(
        all.iter().any(|s| s.starts_with("CREATE TABLE mart.p AS")),
        "{all:?}"
    );
}

#[test]
fn a_change_feed_reads_a_column_list_and_a_query_source() {
    let job = read(
        "p.sql",
        "CREATE OR REFRESH STREAMING TABLE src AS SELECT id, ts, a, b FROM STREAM(raw.cdc);\n\
         CREATE OR REFRESH STREAMING TABLE t1;\n\
         APPLY CHANGES INTO LIVE.t1 FROM STREAM(LIVE.src) KEYS (id) SEQUENCE BY ts COLUMNS (id, a);\n\
         CREATE OR REFRESH STREAMING TABLE t4;\n\
         APPLY CHANGES INTO LIVE.t4 FROM (SELECT id, ts, a FROM STREAM(LIVE.src)) KEYS (id) SEQUENCE BY ts;\n",
    );
    let all = sqls(&job);
    assert!(
        all.contains(&"CREATE TABLE t1 AS SELECT id, a FROM src".to_owned()),
        "{all:?} {:?}",
        job.problems
    );
    assert!(
        all.iter()
            .any(|s| s.starts_with("CREATE TABLE t4 AS SELECT * FROM (SELECT id, ts, a FROM src")),
        "{all:?} {:?}",
        job.problems
    );
}

#[test]
fn a_pipeline_view_with_columns_names_them() {
    let job = read(
        "p.sql",
        "CREATE OR REFRESH STREAMING TABLE base AS SELECT id, amount FROM STREAM(raw.orders);\n\
         CREATE OR REFRESH LIVE VIEW lv (oid, amt) AS SELECT id, amount FROM LIVE.base;\n",
    );
    let all = sqls(&job).join("\n");
    assert!(
        all.contains(
            "CREATE OR REPLACE VIEW lv AS WITH _view (`oid`, `amt`) AS (SELECT id, amount FROM base"
        ),
        "{all}"
    );
}

#[test]
fn a_delta_merge_is_recorded_as_tables_only() {
    let job = py("from delta.tables import DeltaTable\n\
                  updates = spark.table('raw.updates').select('id', 'v')\n\
                  target = DeltaTable.forName(spark, 'mart.dim')\n\
                  target.alias('t').merge(updates.alias('s'), 't.id = s.id').whenMatchedUpdateAll().whenNotMatchedInsertAll().execute()\n");
    assert_eq!(job.statements.len(), 1, "{}", problems_of(&job));
    assert!(job.statements[0].table_only);
    assert!(
        job.statements[0].sql.starts_with("INSERT INTO mart.dim "),
        "{}",
        job.statements[0].sql
    );
    assert!(
        problems_of(&job).contains("merge into mart.dim"),
        "{}",
        problems_of(&job)
    );
    assert!(looks_like(
        "j.py",
        "from pyspark.sql import SparkSession\nfrom delta.tables import DeltaTable\nDeltaTable.forName(spark, 'x').merge(a, 'c').execute()\n"
    ));
}

#[test]
fn discovery_tells_databricks_pipelines_and_notebooks_from_other_files() {
    // An output that is base64 text holds any word.
    let pandas = r#"{"cells":[{"cell_type":"code","source":["import pandas as pd\n","df = pd.read_csv('a.csv')"],"outputs":[{"data":{"image/png":"iVBORw0KGgodltYWdlIHNwYXJrLnNxbA=="}}]}]}"#;
    assert!(!looks_like("n.ipynb", pandas));
    let spark = r#"{"cells":[{"cell_type":"code","source":["spark.table('raw.a').write.saveAsTable('m.a')"],"outputs":[]}]}"#;
    assert!(looks_like("n.ipynb", spark));
    let sql = r#"{"cells":[{"cell_type":"code","source":["%sql\n","CREATE TABLE m.a AS SELECT 1"],"outputs":[]}]}"#;
    assert!(looks_like("n.ipynb", sql));
    // dltHub is not Databricks' pipelines.
    let hub = "import dlt\n\n@dlt.resource\ndef rows():\n    yield 1\n\npipeline = dlt.pipeline(pipeline_name='p')\npipeline.run(rows())\n";
    assert!(!looks_like("hub.py", hub));
    let pipeline = "import dlt\n\n@dlt.table\ndef t():\n    return spark.table('raw.a')\n";
    assert!(looks_like("p.py", pipeline));
    // A notebook that only has SQL cells.
    let notebook = "# Databricks notebook source\n# MAGIC %sql\n# MAGIC CREATE TABLE m.a AS SELECT id FROM raw.a\n";
    assert!(looks_like("nb.py", notebook));
    let job = read("nb.py", notebook);
    assert_eq!(job.statements.len(), 1, "{}", problems_of(&job));
}

#[test]
fn a_long_chain_of_with_column_is_one_select() {
    let build = |n: usize, dependent: bool| {
        let mut text = String::from("df = spark.table('raw.o')\n");
        for i in 0..n {
            if dependent && i > 0 {
                text.push_str(&format!(
                    "df = df.withColumn('c{i}', F.col('c{p}') + 1)\n",
                    p = i - 1
                ));
            } else {
                text.push_str(&format!("df = df.withColumn('c{i}', F.col('a') + {i})\n"));
            }
        }
        text.push_str("df.write.saveAsTable('mart.wide')\n");
        text
    };
    let job = py(&build(1000, false));
    assert_eq!(job.statements.len(), 1, "{}", problems_of(&job));
    let sql = &job.statements[0].sql;
    assert!(
        sql.matches("SELECT").count() <= 2,
        "nested: {}",
        &sql[..200.min(sql.len())]
    );
    assert!(
        sql.contains("1 AS") || sql.contains("(a + 999) AS c999"),
        "{}",
        &sql[sql.len().saturating_sub(200)..]
    );
    // A column that reads one made before it needs the select that made it.
    let job = py(
        "df = spark.table('raw.o').withColumn('b', F.col('a') + 1).withColumn('c', F.col('b') * 2)\n\
                  df.write.saveAsTable('mart.dep')\n",
    );
    assert_eq!(
        sqls(&job),
        vec![
            "CREATE TABLE mart.dep AS SELECT * EXCEPT (c), (b * 2) AS c FROM (SELECT * EXCEPT (b), (a + 1) AS b FROM raw.o) AS _t"
        ],
        "{}",
        problems_of(&job)
    );
    // Deeply dependent chains are bounded as before.
    let job = py(&build(300, true));
    assert!(sqls(&job).is_empty());
    assert!(
        problems_of(&job).contains("nested"),
        "{}",
        problems_of(&job)
    );
}
