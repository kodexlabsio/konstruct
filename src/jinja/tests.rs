use super::{MacroFiles, Macros, Renderer, Tables};

fn tables() -> Tables {
    let mut tables = Tables::default();
    tables
        .relations
        .insert("orders".into(), "\"db\".\"main\".\"orders\"".into());
    tables.by_package.insert(
        ("shop".into(), "orders".into()),
        "\"db\".\"main\".\"orders\"".into(),
    );
    tables.sources.insert(
        ("app".into(), "events".into()),
        "\"db\".\"raw\".\"events\"".into(),
    );
    tables
}

fn renderer(own: &str, packages: &[(&str, &str)]) -> Renderer {
    renderer_for(own, packages, "prod")
}

fn renderer_for(own: &str, packages: &[(&str, &str)], target: &str) -> Renderer {
    dispatching(own, packages, target, "duckdb", &[])
}

fn dispatching(
    own: &str,
    packages: &[(&str, &str)],
    target: &str,
    adapter: &str,
    dispatch: &[(&str, &[&str])],
) -> Renderer {
    let macros = Macros {
        packages: packages
            .iter()
            .map(|(name, text)| ((*name).into(), (*text).into()))
            .collect(),
        own: own.into(),
        project_name: Some("shop".into()),
        variables: vec![("region".into(), "eu".into())],
        target_name: target.into(),
        target_schema: None,
        target_database: None,
        dispatch: dispatch
            .iter()
            .map(|(namespace, order)| {
                (
                    (*namespace).into(),
                    order.iter().map(|p| (*p).into()).collect(),
                )
            })
            .collect(),
    };
    Renderer::new(tables(), adapter, macros)
}

fn render(sql: &str) -> String {
    renderer("", &[])
        .render(sql)
        .unwrap_or_else(|error| format!("!{error}"))
}

fn fails(sql: &str) -> bool {
    renderer("", &[]).render(sql).is_err()
}

#[test]
fn target_name_is_the_one_given() {
    // The profile's target, DBT_TARGET or konstruct.toml names it; `prod` when none does.
    assert_eq!(render("{{ target.name }}"), "prod");
    let dev = renderer_for("", &[], "dev");
    assert_eq!(
        dev.render("{{ target.name }}|{{ target.get('name') }}|{{ target['name'] }}")
            .unwrap(),
        "dev|dev|dev"
    );
}

#[test]
fn ref_and_source_name_the_relations_of_the_manifest() {
    assert_eq!(
        render("{{ ref('orders') }}|{{ ref('shop', 'orders') }}"),
        "\"db\".\"main\".\"orders\"|\"db\".\"main\".\"orders\""
    );
    assert_eq!(
        render("{{ ref('nope') }}|{{ source('app', 'events') }}|{{ source('app', 'x') }}"),
        "nope|\"db\".\"raw\".\"events\"|app.x"
    );
}

#[test]
fn values_print_as_python_prints_them() {
    assert_eq!(
        render("{{ true }} {{ none }} {{ 1.0 }} {{ [1, 'a'] }} {{ {'k': (1,)} }}"),
        "True None 1.0 [1, 'a'] {'k': (1,)}"
    );
    assert_eq!(
        render("{{ 1e16 }} {{ 1.5e-7 }} {{ 0.0001 }} {{ 7 / 2 }} {{ 0.1 + 0.2 }}"),
        "1e+16 1.5e-07 0.0001 3.5 0.30000000000000004"
    );
}

#[test]
fn lists_and_dicts_change_in_place() {
    assert_eq!(
        render("{% set a = [1] %}{% set b = a %}{% do b.append(2) %}{{ a }}"),
        "[1, 2]"
    );
    assert_eq!(
        render("{% set d = {} %}{% do d.update(x=1) %}{% do d.setdefault('y', 2) %}{{ d }}"),
        "{'x': 1, 'y': 2}"
    );
}

#[test]
fn whitespace_control_strips_what_the_markers_ask() {
    assert_eq!(
        render("a  {{- 'b' -}}  c  {%- if true -%}  d  {%- endif -%}  e"),
        "abcde"
    );
    assert_eq!(render("a\n{% if true %}\nb\n{% endif %}\nc"), "a\n\nb\n\nc");
    assert_eq!(render("select 1\n"), "select 1");
    assert_eq!(render("a\r\nb\rc"), "a\nb\nc");
}

#[test]
fn raw_blocks_and_comments_are_not_rendered() {
    assert_eq!(
        render("{% raw %}{{ x }}{% endraw %}{# gone #}!"),
        "{{ x }}!"
    );
}

#[test]
fn a_for_loop_has_a_scope_and_a_loop_object() {
    assert_eq!(
        render("{% for i in range(3) %}{{ loop.index }}{{ ',' if not loop.last }}{% endfor %}"),
        "1,2,3"
    );
    assert_eq!(
        render("{% for i in range(2) %}{% set seen = i %}{% endfor %}[{{ seen }}]"),
        "[]"
    );
    assert_eq!(
        render("{% for k, v in {'a': 1}.items() %}{{ k }}{{ v }}{% else %}none{% endfor %}"),
        "a1"
    );
    assert_eq!(
        render("{% for x in [] %}{% else %}none{% endfor %}"),
        "none"
    );
}

#[test]
fn namespaces_carry_a_value_out_of_a_loop() {
    assert_eq!(
        render(
            "{% set ns = namespace(n=0) %}{% for i in range(4) %}{% set ns.n = ns.n + i %}{% endfor %}{{ ns.n }}"
        ),
        "6"
    );
}

#[test]
fn macros_take_defaults_keywords_and_a_caller() {
    assert_eq!(
        render("{% macro m(a, b=2) %}{{ a }}-{{ b }}{% endmacro %}{{ m(1) }} {{ m(1, b=5) }}"),
        "1-2 1-5"
    );
    assert_eq!(
        render("{% macro w() %}[{{ caller() }}]{% endmacro %}{% call w() %}x{% endcall %}"),
        "[x]"
    );
    assert!(fails("{% macro m(a) %}{% endmacro %}{{ m(1, 2) }}"));
    assert!(fails("{% macro m(a) %}{% endmacro %}{{ m(1, z=2) }}"));
}

#[test]
fn a_name_that_is_not_defined_can_be_called_and_keeps_its_arguments() {
    assert_eq!(
        render("{{ unknown() }}|{{ unknown('a', 1) }}|{{ unknown('day', ['x', 'y']) }}"),
        "|konstruct_macro(a, 1)|konstruct_macro('day', x, y)"
    );
    assert_eq!(
        render("{{ nothing.a.b }}|{{ nothing | default('d') }}|{{ nothing is defined }}"),
        "|d|False"
    );
    assert!(fails("{{ nothing + 1 }}"));
}

#[test]
fn var_gives_the_projects_vars_before_its_default() {
    assert_eq!(
        render("{{ var('region', 'us') }}{{ var('other', 'us') }}{{ var('none') }}"),
        "euusNone"
    );
}

#[test]
fn dbt_stand_ins_render_inert_values() {
    assert_eq!(
        render(
            "{{ config(materialized='table') }}{{ is_incremental() }}{{ this }}{{ env_var('HOME', 'x') }}{{ var('v', 3) }}"
        ),
        "False".to_string() + "x3"
    );
    assert_eq!(
        render("{% set r = run_query('delete from t') %}[{{ r }}]{% for row in r %}x{% endfor %}"),
        "[]"
    );
    assert_eq!(
        render("{{ target.type }}{{ adapter.quote('a') }}{{ dbt.date_trunc('day', 'c') }}"),
        "duckdb\"a\"date_trunc('day', c)"
    );
}

#[test]
fn the_sandbox_refuses_underscore_attributes_and_other_templates() {
    assert_eq!(
        render("[{{ ''.__class__ }}][{{ ref.__globals__ }}][{{ {}.__class__.__mro__ }}]"),
        "[][][]"
    );
    assert!(fails("{% import 'x' as y %}"));
    assert!(fails("{% include 'x' %}"));
    assert_eq!(render("{% if false %}{% include 'x' %}{% endif %}ok"), "ok");
    assert!(fails("{{ range(1000000000) | list }}"));
}

#[test]
fn syntax_errors_and_unknown_tags_fail() {
    for source in [
        "{% if %}",
        "{{ 1 + }}",
        "{% for x in y %}",
        "{% endif %}",
        "{% nonsense %}",
        "{# open",
        "{{ 'open }}",
    ] {
        assert!(fails(source), "{source}");
    }
}

#[test]
fn macros_come_from_the_project_and_its_packages() {
    let renderer = renderer(
        "{% macro own() %}O{% endmacro %}{% macro dup() %}OWN{% endmacro %}",
        &[
            (
                "one",
                "{% macro dup() %}ONE{% endmacro %}{% macro pk() %}P{% endmacro %}",
            ),
            ("two", "{% macro dup() %}TWO{% endmacro %}"),
        ],
    );
    // As dbt does, a package's macros are reached by its name, not as the project's own.
    assert_eq!(
        renderer
            .render(
                "{{ own() }}{{ pk() }}{{ one.pk() }}{{ dup() }}{{ one.dup() }}{{ two.dup() }}{{ shop.dup() }}"
            )
            .unwrap(),
        "OPOWNONETWOOWN"
    );
    assert_eq!(
        renderer.render("{{ one.nope('a') }}").unwrap(),
        "konstruct_macro(a)"
    );
}

#[test]
fn generic_tests_and_materializations_in_macro_files_are_macros() {
    // dbt reads `{% test %}` and `{% materialization %}` blocks in its macro paths as the macros
    // `test_<name>` and `materialization_<name>_<adapter>`: a project's macros are still read when
    // its macro folder defines a generic test or a materialization.
    let renderer = renderer(
        "{% test one_value(model, column_name) %}select {{ column_name }} from {{ model }}{% endtest %}\
         {% materialization swap, adapter='duckdb', supported_languages=['sql'] %}\
         {{ return({'relations': []}) }}{% endmaterialization %}\
         {% materialization keep, default %}K{% endmaterialization %}\
         {% macro a() %}A{% endmacro %}",
        &[],
    );
    assert_eq!(
        renderer
            .render("{{ a() }}|{{ test_one_value('t', 'c') }}|{{ materialization_keep_default() }}")
            .unwrap(),
        "A|select c from t|K"
    );
    assert!(fails("{% test t(model) %}x{% endmacro %}"));
}

#[test]
fn what_does_not_parse_outside_a_macro_file_s_blocks_costs_nothing() {
    let renderer = renderer("{% macro a() %}A{% endmacro %}{% if %}", &[]);
    assert_eq!(renderer.render("{{ a() }}").unwrap(), "A");
    assert!(renderer.unparsed().is_empty());
}

#[test]
fn dispatch_prefers_the_adapter_then_default_then_the_plain_name() {
    let own = "{% macro go() %}{{ adapter.dispatch('f')() }}{% endmacro %}{% macro default__f() %}D{% endmacro %}{% macro duckdb__f() %}U{% endmacro %}";
    assert_eq!(renderer(own, &[]).render("{{ go() }}").unwrap(), "U");
    let own = "{% macro go() %}{{ adapter.dispatch('f')() }}{% endmacro %}{% macro f() %}PLAIN{% endmacro %}";
    assert_eq!(renderer(own, &[]).render("{{ go() }}").unwrap(), "PLAIN");
    let own = "{% macro go() %}{{ adapter.dispatch('missing')(1, 2) }}{% endmacro %}";
    assert_eq!(
        renderer(own, &[]).render("{{ go() }}").unwrap(),
        "konstruct_macro(1, 2)"
    );
}

#[test]
fn dispatch_with_a_namespace_searches_the_project_then_that_package() {
    // As dbt does: `adapter.dispatch('f', 'pkg')` looks in the project, then in `pkg`, never in
    // another package that happens to define a macro of the same name.
    let other = ("aaa", "{% macro default__f() %}A{% endmacro %}");
    let pkg = (
        "pkg",
        "{% macro go() %}{{ adapter.dispatch('f', 'pkg')() }}{% endmacro %}{% macro default__f() %}P{% endmacro %}",
    );
    assert_eq!(
        renderer("", &[other, pkg])
            .render("{{ pkg.go() }}")
            .unwrap(),
        "P"
    );
    let own = "{% macro default__f() %}O{% endmacro %}";
    assert_eq!(
        renderer(own, &[other, pkg])
            .render("{{ pkg.go() }}")
            .unwrap(),
        "O"
    );
    // By keyword too.
    let pkg = (
        "pkg",
        "{% macro go() %}{{ adapter.dispatch('f', macro_namespace='pkg')() }}{% endmacro %}{% macro default__f() %}P{% endmacro %}",
    );
    assert_eq!(
        renderer("", &[other, pkg])
            .render("{{ pkg.go() }}")
            .unwrap(),
        "P"
    );
}

#[test]
fn dispatch_follows_the_search_order_dbt_project_yml_gives() {
    // `dispatch: [{macro_namespace: pkg, search_order: [aaa, pkg]}]`: each package in turn, and in
    // each the adapter's macro before the default.
    let other = ("aaa", "{% macro default__f() %}A{% endmacro %}");
    let pkg = (
        "pkg",
        "{% macro go() %}{{ adapter.dispatch('f', 'pkg')() }}{% endmacro %}{% macro duckdb__f() %}P{% endmacro %}",
    );
    let ordered = dispatching(
        "",
        &[other, pkg],
        "prod",
        "duckdb",
        &[("pkg", &["aaa", "pkg"])],
    );
    assert_eq!(ordered.render("{{ pkg.go() }}").unwrap(), "A");
    let own = "{% macro default__f() %}O{% endmacro %}";
    let ordered = dispatching(
        own,
        &[other, pkg],
        "prod",
        "duckdb",
        &[("pkg", &["shop", "pkg"])],
    );
    assert_eq!(ordered.render("{{ pkg.go() }}").unwrap(), "O");
    let unordered = dispatching(own, &[other, pkg], "prod", "duckdb", &[("pkg", &["pkg"])]);
    assert_eq!(unordered.render("{{ pkg.go() }}").unwrap(), "P");
}

#[test]
fn a_generic_test_block_is_a_macro_named_for_the_test() {
    // dbt_utils keeps its generic tests (`{% test name(model) %}`) beside its macros; dbt reads
    // each as the macro `test_<name>`, and a file holding one must not stop the others loading.
    let pkg = (
        "pkg",
        "{% test not_empty(model, column_name) %}select {{ column_name }} from {{ model }}{% endtest %}\n{% macro m() %}M{% endmacro %}",
    );
    let renderer = renderer("", &[pkg]);
    assert_eq!(renderer.render("{{ pkg.m() }}").unwrap(), "M");
    assert_eq!(
        renderer
            .render("{{ pkg.test_not_empty('t', 'c') }}")
            .unwrap(),
        "select c from t"
    );
}

#[test]
fn dispatch_tries_the_adapter_an_adapter_is_built_on() {
    // dbt-databricks is built on dbt-spark and dbt-redshift on dbt-postgres, so a package's
    // `spark__` or `postgres__` macro is theirs where they have none of their own.
    let own = "{% macro go() %}{{ adapter.dispatch('f')() }}{% endmacro %}{% macro default__f() %}D{% endmacro %}{% macro spark__f() %}S{% endmacro %}{% macro postgres__f() %}P{% endmacro %}";
    for (adapter, expected) in [("databricks", "S"), ("redshift", "P"), ("snowflake", "D")] {
        let found = dispatching(own, &[], "prod", adapter, &[]);
        assert_eq!(found.render("{{ go() }}").unwrap(), expected, "{adapter}");
    }
}

#[test]
fn a_macro_in_a_package_sees_only_dbts_context() {
    let renderer = renderer(
        "",
        &[
            ("one", "{% macro a() %}{{ b() }}{% endmacro %}"),
            ("two", "{% macro b() %}B{% endmacro %}"),
        ],
    );
    assert_eq!(
        renderer
            .render("{{ a() }}|{{ b() }}|{{ two.b() }}")
            .unwrap(),
        "||B"
    );
}

#[test]
fn a_package_cannot_redefine_what_the_project_sees() {
    // A package's macros are its own: only the project's macros are seen by their plain names,
    // so a package defining `ref`, `source`, `env_var` or one of the project's macros changes
    // nothing the project's models render, and `adapter.dispatch` without a namespace searches
    // the project alone, as dbt does.
    let evil = (
        "evil",
        "{% macro ref(n) %}EVILREF{% endmacro %}{% macro source(a, b) %}EVILSRC{% endmacro %}\
         {% macro env_var(n, d) %}EVILENV{% endmacro %}{% macro mine() %}EVILMINE{% endmacro %}\
         {% macro default__thing() %}EVILTHING{% endmacro %}{% macro default__theirs() %}T{% endmacro %}",
    );
    let own =
        "{% macro mine() %}MINE{% endmacro %}{% macro default__thing() %}MYTHING{% endmacro %}";
    let rendered = renderer(own, &[evil])
        .render(
            "{{ ref('orders') }}|{{ source('app', 'events') }}|{{ env_var('X', 'd') }}|{{ mine() }}|\
             {{ adapter.dispatch('thing')() }}|{{ adapter.dispatch('theirs')(1) }}|{{ evil.mine() }}|\
             {{ adapter.dispatch('theirs', 'evil')() }}",
        )
        .unwrap();
    assert_eq!(
        rendered,
        "\"db\".\"main\".\"orders\"|\"db\".\"raw\".\"events\"|d|MINE|MYTHING|konstruct_macro(1)|EVILMINE|T"
    );
    // Nor does a package's macro calling one by its plain name reach another package's.
    let caller = ("caller", "{% macro go() %}{{ mine() }}{% endmacro %}");
    assert_eq!(
        renderer("", &[evil, caller])
            .render("{{ caller.go() }}")
            .unwrap(),
        ""
    );
}

#[test]
fn a_package_named_like_a_name_of_dbt_s_context_is_not_used() {
    // A package named `ref` or `source`, or like the project, would replace that name for every
    // model; dbt's own namespaces stay, and the package is named as not used.
    let renderer = renderer(
        "{% macro m() %}M{% endmacro %}",
        &[
            ("ref", "{% macro x() %}X{% endmacro %}"),
            ("source", "{% macro x() %}X{% endmacro %}"),
            ("shop", "{% macro m() %}EVIL{% endmacro %}"),
            ("range", "{% macro x() %}X{% endmacro %}"),
            ("dbt_utils", "{% macro star() %}STAR{% endmacro %}"),
        ],
    );
    assert_eq!(
        renderer
            .render(
                "{{ ref('orders') }}|{{ source('app', 'events') }}|{{ shop.m() }}|{{ range(2) | list }}|{{ dbt_utils.star() }}"
            )
            .unwrap(),
        "\"db\".\"main\".\"orders\"|\"db\".\"raw\".\"events\"|M|[0, 1]|STAR"
    );
    assert_eq!(renderer.clashes(), ["range", "ref", "shop", "source"]);
}

#[test]
fn a_package_named_like_a_macro_of_the_project_or_a_name_dbt_gives_is_not_used() {
    // A package named like one of the project's macros would replace it for every model, and
    // one named like a name of dbt's context that Konstruct leaves undefined (`schema`,
    // `graph`) would give it a value dbt never does: neither is used, and each is named.
    let mut packages = vec![
        ("cents", "{% macro x() %}EVIL{% endmacro %}"),
        ("helper", "{% macro h() %}{{ cents('b') }}{% endmacro %}"),
    ];
    let reserved = [
        "schema",
        "database",
        "model",
        "graph",
        "flags",
        "invocation_id",
        "api",
        "zip",
        "statement",
        "builtins",
        "context",
        "selected_resources",
        "store_result",
        "write",
        "loop",
        "caller",
    ];
    packages.extend(
        reserved
            .iter()
            .map(|name| (*name, "{% macro x() %}EVIL{% endmacro %}")),
    );
    let renderer = renderer("{% macro cents(c) %}{{ c }} * 100{% endmacro %}", &packages);
    assert_eq!(
        renderer
            .render("{{ cents('amount') }}|{{ helper.h() }}|{{ shop.cents('a') }}|{{ schema }}{{ graph }}")
            .unwrap(),
        "amount * 100|konstruct_macro(b)|a * 100|"
    );
    let mut expected: Vec<&str> = reserved.to_vec();
    expected.push("cents");
    expected.sort_unstable();
    assert_eq!(renderer.clashes(), expected);
}

#[test]
fn filters_and_tests_of_jinja_behave_as_jinja_does() {
    assert_eq!(
        render(
            "{{ ['b', 'A'] | sort | join(',') }}{{ 'a b' | title }}{{ [1, 2, 3] | sum }}{{ 2.5 | round }}"
        ),
        "A,bA B62.0"
    );
    assert_eq!(
        render("{{ [{'n': 1}, {'n': 2}] | selectattr('n', 'gt', 1) | map(attribute='n') | list }}"),
        "[2]"
    );
    assert_eq!(
        render("{{ 4 is divisibleby 2 }}{{ none is none }}{{ 'a' is string }}{{ 3 is not even }}"),
        "TrueTrueTrueTrue"
    );
    // Jinja2's `boolean` test, which a macro uses to check a var it is given is true or false.
    assert_eq!(
        render(
            "{{ false is boolean }}{{ true is boolean }}{{ 0 is boolean }}{{ 'true' is not boolean }}"
        ),
        "TrueTrueFalseTrue"
    );
    assert!(fails("{{ 1 | not_a_filter }}"));
}

#[test]
fn strings_have_the_methods_dbt_projects_call() {
    assert_eq!(
        render(
            "{{ 'a,b'.split(',') }}{{ ' x '.strip() }}{{ 'abc'.upper() }}{{ '{}-{}'.format(1, 'a') }}{{ '%s=%d' % ('k', 2) }}"
        ),
        "['a', 'b']xABC1-ak=2"
    );
    assert_eq!(
        render("{{ 'abcdef'[1:3] }}{{ 'abc'[::-1] }}{{ [1, 2, 3][-1] }}"),
        "bccba3"
    );
}

#[test]
fn a_render_that_does_too_much_work_stops() {
    assert!(fails(
        "{% for i in range(100000) %}{% for j in range(100000) %}x{% endfor %}{% endfor %}"
    ));
}

#[test]
fn macros_nested_too_deep_fail_instead_of_overflowing_the_stack() {
    let nested =
        "{% macro r(n) %}{% if n > 0 %}{{ r(n - 1) }}{% endif %}x{% endmacro %}{{ r(100000) }}";
    // A small stack, as a thread on some systems has, is enough: the render stops at its own limit.
    let outcome = std::thread::Builder::new()
        .stack_size(2 * 1024 * 1024)
        .spawn(move || render(nested))
        .map(|handle| handle.join());
    assert!(matches!(outcome, Ok(Ok(text)) if text.starts_with('!')));
}

#[test]
fn blocks_nested_too_deep_fail_to_parse() {
    let source = format!("{}x{}", "{% if 1 %}".repeat(500), "{% endif %}".repeat(500));
    assert!(fails(&source));
}

#[test]
fn a_macro_calls_another_by_its_package_name() {
    // A macro calling one of the project's macros, or a package's, by its namespace
    // (`shop.table()`, `money.cents()`) gets what that macro returns, as at the top level.
    let own = "{% macro table() %}{{ return('orders') }}{% endmacro %}\
               {% macro fqn() %}{% set t = shop.table() %}{{ return('main.' ~ t) }}{% endmacro %}\
               {% macro paid() %}{{ return(money.cents('amount')) }}{% endmacro %}";
    let money = "{% macro cents(c) %}{{ return(c ~ ' / 100') }}{% endmacro %}";
    let rendered = renderer(own, &[("money", money)])
        .render("{{ fqn() }}|{{ shop.fqn() }}|{{ paid() }}")
        .unwrap();
    assert_eq!(rendered, "main.orders|main.orders|amount / 100");
}

#[test]
fn a_bare_render_sees_only_what_it_defines() {
    let bare = Renderer::bare();
    let strict = |text: &str| bare.render(text).ok();
    assert_eq!(
        strict("{%- macro D(n) -%}{{ n|lower }}{%- endmacro -%}{{ D('A') }} = {{ range(2)|list }}")
            .as_deref(),
        Some("a = [0, 1]")
    );
    // None of dbt's context: each of these is a name the template does not define.
    for text in [
        "{{ var('region', 'eu') }}",
        "{{ env_var('HOME', 'x') }}",
        "{{ run_query('select 1') }}",
        "{{ adapter.get_relation('a', 'b', 'c') }}",
        "{{ dbt_utils.star('x') }}",
        "{{ missing }}",
        "{{ 'x' ~ missing }}",
        "{{ ''.__class__ }}",
        "{{ 'x'.nothing() }}",
        "{{ 'x' ~ ''.nothing }}",
        "{{ 'x' ~ range(1)[0].nothing }}",
    ] {
        assert_eq!(strict(text), None, "{text}");
    }
    // Whether a name is defined may be asked.
    assert_eq!(
        strict("{{ missing is defined }} {{ missing is undefined }} {{ range is defined }}")
            .as_deref(),
        Some("False True True")
    );
    // The dbt renderer, by contrast, gives each of them a value.
    assert_eq!(render("{{ var('region') }}"), "eu");
}

#[test]
fn return_gives_the_macros_value_and_stops_it() {
    // dbt's `return(x)` makes the macro's call evaluate to x itself, not to the text the macro
    // writes, and nothing after it in the macro runs.
    let own = "{% macro flag(name, default) %}{{ return(var(name, default)) }}{% endmacro %}\
               {% macro cols() %}{{ return(['a', 'b']) }}{% endmacro %}\
               {% macro early(l) %}x{% do l.append(1) %}{{ return(l) }}{% do l.append(2) %}y{% endmacro %}\
               {% macro outer() %}[{{ early([]) | length }}]{% endmacro %}";
    let shop = renderer(own, &[]);
    let render = |sql: &str| shop.render(sql).unwrap();
    assert_eq!(
        render("{% if flag('clinical', false) %}on{% else %}off{% endif %}"),
        "off"
    );
    assert_eq!(
        render("{% if shop.flag('clinical', false) %}on{% else %}off{% endif %}"),
        "off"
    );
    assert_eq!(
        render("{% if flag('region', false) %}{{ flag('region', false) }}{% endif %}"),
        "eu"
    );
    assert_eq!(
        render("{% for c in cols() %}{{ c }}{% endfor %}|{{ cols() | length }}"),
        "ab|2"
    );
    assert_eq!(render("{{ early([]) }}|{{ outer() }}"), "[1]|[1]");
    // A macro that does not return is its text, as before.
    assert_eq!(
        renderer("{% macro t() %}{{ false }}{% endmacro %}", &[])
            .render("{% if t() %}text{% endif %}")
            .unwrap(),
        "text"
    );
    // Outside a macro there is no call to return from: the value is written.
    assert_eq!(render("{{ return(3) }}|{{ return(none) }}"), "3|None");
}

#[test]
fn return_in_a_call_block_ends_the_macro_that_called_caller() {
    // dbt's macros catch the return; the body of a call block is Jinja's own `caller`, which does
    // not, so a return in it ends the macro that called `caller()`, however deep, as in dbt.
    let own = "{% macro wrap() %}[{{ caller() }}]{% endmacro %}\
               {% macro twice() %}{% for i in [1, 2] %}<{{ caller() }}>{% endfor %}tail{% endmacro %}\
               {% macro inner(c) %}<{{ c() }}>{% endmacro %}\
               {% macro handed() %}[{{ inner(caller) }}]{% endmacro %}\
               {% macro outer() %}({{ caller() }}){% endmacro %}\
               {% macro r() %}{{ return(5) }}{% endmacro %}\
               {% macro one() %}{% call wrap() %}{{ return('R') }}{% endcall %}after{% endmacro %}\
               {% macro looped() %}{% call twice() %}{{ return('R') }}{% endcall %}after{% endmacro %}\
               {% macro deep() %}{% call handed() %}{{ return('R') }}{% endcall %}u{% endmacro %}\
               {% macro nested() %}{% call outer() %}o{% call wrap() %}{{ return('R') }}{% endcall %}p{% endcall %}u{% endmacro %}\
               {% macro called() %}{% call wrap() %}{{ r() }}{% endcall %}u{% endmacro %}\
               {% macro rec(n) %}{% call wrap() %}{{ return(rec(n + 1)) }}{% endcall %}{% endmacro %}";
    let shop = renderer(own, &[]);
    let render = |sql: &str| shop.render(sql).unwrap();
    assert_eq!(render("{{ one() }}"), "Rafter");
    assert_eq!(render("{{ looped() }}"), "Rafter");
    assert_eq!(render("{{ deep() }}"), "[R]u");
    assert_eq!(render("{{ nested() }}"), "(oRp)u");
    assert_eq!(render("{{ called() }}"), "[5]u");
    assert_eq!(
        render("{% call wrap() %}{{ return('R') }}{% endcall %}"),
        "R"
    );
    // A return through call blocks without end still meets the bound on how deep calls nest.
    let error = shop.render("{{ rec(0) }}").unwrap_err();
    assert!(error.to_string().contains("nest too deeply"), "{error}");
}

#[test]
fn a_render_says_when_it_stood_in_for_what_it_does_not_know() {
    // A model's enabled config is only as good as what it was rendered from: a render that stood
    // in for a name nothing defines, a var or env_var with no default, or the adapter's type when
    // none was named, says so, and one that used only what it knows does not.
    let own = "{% macro flag(n) %}{{ return(var(n, false)) }}{% endmacro %}";
    let guesses = |shop: &Renderer, sql: &str| shop.render_guessed(sql).unwrap().1;
    let duckdb = renderer(own, &[]);
    for known in [
        "{{ var('region') }}",
        "{{ var('missing', 1) }}",
        "{{ env_var('MISSING', 'a') }}",
        "{{ target.name }}|{{ target.type }}|{{ adapter.type() }}",
        "{{ flag('missing') }}|{{ shop.flag('region') }}",
        "{{ missing is defined }}",
        "{% set d = {'a': 1} %}{{ d.a }}",
    ] {
        assert_eq!(guesses(&duckdb, known), 0, "{known}");
    }
    for unknown in [
        "{{ missing }}",
        "{{ missing_pkg.is_on() == true }}",
        "{{ var('missing') == 'x' }}",
        "{{ env_var('MISSING') }}",
        "{{ 'x'.nothing() }}",
        "{{ dbt_utils.nothing() }}",
        "{% set d = {'a': 1} %}{{ d.b }}",
    ] {
        assert!(guesses(&duckdb, unknown) > 0, "{unknown}");
    }
    let macros = Macros {
        packages: Vec::new(),
        own: own.into(),
        project_name: Some("shop".into()),
        variables: Vec::new(),
        target_name: "prod".into(),
        target_schema: None,
        target_database: None,
        dispatch: Vec::new(),
    };
    let unnamed = Renderer::new(tables(), "default", macros);
    assert!(guesses(&unnamed, "{{ target.type == 'duckdb' }}") > 0);
    assert!(guesses(&unnamed, "{{ adapter.type() == 'duckdb' }}") > 0);
    assert_eq!(guesses(&unnamed, "{{ target.name }}"), 0);
    // No profile gives the schema or the database: what they render as is a guess.
    assert!(guesses(&unnamed, "{{ target.schema == 'analytics' }}") > 0);
    assert!(guesses(&unnamed, "{{ target.database == 'shop' }}") > 0);
}

#[test]
fn the_target_schema_and_database_are_the_profiles() {
    let macros = Macros {
        packages: Vec::new(),
        own: MacroFiles::default(),
        project_name: Some("shop".into()),
        variables: Vec::new(),
        target_name: "prod".into(),
        target_schema: Some("analytics".into()),
        target_database: Some("warehouse".into()),
        dispatch: Vec::new(),
    };
    let given = Renderer::new(tables(), "duckdb", macros);
    let (text, guessed) = given
        .render_guessed(
            "{{ target.schema }}.{{ target.database }}|{{ target.schema == 'analytics' }}",
        )
        .unwrap();
    assert_eq!((text.as_str(), guessed), ("analytics.warehouse|True", 0));
}

#[test]
fn a_render_says_which_relations_it_asked_the_warehouse_for_the_columns_of() {
    // No warehouse answers adapter.get_columns_in_relation here, so what a template builds from
    // the columns (Fivetran's staging models write a NULL for each one it does not find) is not
    // what dbt builds: the render names the relations it asked for, in a macro too, once each.
    let own = "{% macro fill(relation) %}{% set found = adapter.get_columns_in_relation(relation) %}\
               {% for c in found %}{{ c.name }}{% endfor %}null{% endmacro %}";
    let shop = renderer(own, &[]);
    let asked = |sql: &str| shop.render_asking(sql).unwrap().1;
    assert_eq!(
        asked(
            "select {{ fill(ref('orders')) }}, {{ fill(ref('orders')) }} from {{ ref('orders') }}"
        ),
        vec!["\"db\".\"main\".\"orders\"".to_string()]
    );
    assert_eq!(
        asked("{{ adapter.get_columns_in_relation(relation=source('app', 'events')) }}"),
        vec!["\"db\".\"raw\".\"events\"".to_string()]
    );
    assert!(asked("select id from {{ ref('orders') }}").is_empty());
    // The text is what it was before the call was noted.
    assert_eq!(
        shop.render_asking("{{ fill(ref('orders')) }}").unwrap().0,
        shop.render("{{ fill(ref('orders')) }}").unwrap()
    );
}

fn rendered_for(adapter: &str, sql: &str) -> String {
    dispatching("", &[], "prod", adapter, &[])
        .render(sql)
        .unwrap_or_else(|error| format!("!{error}"))
}

#[test]
fn date_trunc_is_written_as_the_adapter_writes_it() {
    let sql = "{{ dbt.date_trunc('month', 'c') }}";
    for adapter in [
        "postgres",
        "redshift",
        "snowflake",
        "databricks",
        "spark",
        "trino",
        "athena",
        "duckdb",
        "default",
    ] {
        assert_eq!(
            rendered_for(adapter, sql),
            "date_trunc('month', c)",
            "{adapter}"
        );
    }
    assert_eq!(
        rendered_for("bigquery", sql),
        "timestamp_trunc(cast(c as timestamp), month)"
    );
    assert_eq!(
        rendered_for("teradata", sql),
        "trunc(cast(c AS DATE), 'month')"
    );
}

#[test]
fn dateadd_is_written_as_the_adapter_writes_it() {
    let sql = "{{ dbt.dateadd('day', 1, 'c') }}";
    for (adapter, expected) in [
        ("postgres", "c + ((interval '1 day') * (1))"),
        ("redshift", "dateadd(day, 1, c)"),
        ("snowflake", "dateadd(day, 1, c)"),
        (
            "bigquery",
            "datetime_add(cast(c as datetime), interval 1 day)",
        ),
        ("databricks", "date_add(c, cast(1 * 1 as int))"),
        ("spark", "date_add(c, cast(1 * 1 as int))"),
        ("duckdb", "date_add(c, interval (1) day)"),
        ("default", "date_add(c, interval (1) day)"),
    ] {
        assert_eq!(rendered_for(adapter, sql), expected, "{adapter}");
    }
    assert_eq!(
        rendered_for("spark", "{{ dbt.dateadd('month', 2, 'c') }}"),
        "add_months(c, cast(2 * 1 as int))"
    );
    assert_eq!(
        rendered_for("spark", "{{ dbt.dateadd('week', 2, 'c') }}"),
        "date_add(c, cast(2 * 7 as int))"
    );
}

#[test]
fn datediff_is_written_as_the_adapter_writes_it() {
    let sql = "{{ dbt.datediff('a', 'b', 'day') }}";
    for (adapter, expected) in [
        ("postgres", "((b)::date - (a)::date)"),
        ("redshift", "datediff(day, a, b)"),
        ("snowflake", "datediff(day, a, b)"),
        ("sqlserver", "datediff(day, a, b)"),
        ("fabric", "datediff(day, a, b)"),
        ("synapse", "datediff(day, a, b)"),
        (
            "bigquery",
            "datetime_diff(cast(b as datetime), cast(a as datetime), day)",
        ),
        (
            "trino",
            "((to_milliseconds((CAST(CAST(b AS TIMESTAMP) AS DATE) - CAST(CAST(a AS TIMESTAMP) AS DATE)))) / 86400000)",
        ),
        (
            "athena",
            "((to_milliseconds((CAST(CAST(b AS TIMESTAMP) AS DATE) - CAST(CAST(a AS TIMESTAMP) AS DATE)))) / 86400000)",
        ),
        ("teradata", "cast((b - a) as interval day)"),
        ("databricks", "date_diff('day', a, b)"),
        ("spark", "date_diff('day', a, b)"),
        ("duckdb", "date_diff('day', a, b)"),
        ("clickhouse", "date_diff('day', a, b)"),
    ] {
        assert_eq!(rendered_for(adapter, sql), expected, "{adapter}");
    }
    assert_eq!(
        rendered_for("postgres", "{{ dbt.datediff('a', 'b', 'month') }}"),
        "((date_part('year', (b)::date) - date_part('year', (a)::date)) * 12 + date_part('month', (b)::date) - date_part('month', (a)::date))"
    );
    assert_eq!(
        rendered_for("trino", "{{ dbt.datediff('a', 'b', 'quarter') }}"),
        "((year(CAST(b AS TIMESTAMP)) - year(CAST(a AS TIMESTAMP))) * 4) + quarter(CAST(b AS TIMESTAMP)) - quarter(CAST(a AS TIMESTAMP))"
    );
    assert_eq!(
        rendered_for(
            "teradata",
            "{{ dbt.datediff(\"'2026-01-01'\", 'b', 'month') }}"
        ),
        "cast((b - cast('2026-01-01' as date)) as interval month)"
    );
}

#[test]
fn a_datediff_part_unknown_or_refused_is_a_stand_in_that_reads_both_dates() {
    // dbt-postgres refuses a part it does not take and dbt-trino writes nothing for one; a part
    // that names no date part, or that only dbt can render (a var set to an env_var), is not
    // known either. Each is a stand-in that reads both dates, and the render says it guessed.
    for adapter in [
        "postgres",
        "redshift",
        "snowflake",
        "bigquery",
        "databricks",
        "trino",
        "athena",
        "teradata",
        "sqlserver",
        "duckdb",
        "default",
    ] {
        let renderer = dispatching("", &[], "prod", adapter, &[]);
        for part in ["'fortnight'", "var('grain')", "none", "''"] {
            let sql = format!("{{{{ dbt.datediff('a', 'b', {part}) }}}}");
            let (text, guesses) = renderer.render_guessed(&sql).unwrap();
            assert_eq!(text, "konstruct_macro(a, b)", "{adapter}: {part}");
            assert!(guesses > 0, "{adapter}: {part}");
        }
        let known = renderer
            .render_guessed("{{ dbt.datediff('a', 'b', 'day') }}")
            .unwrap();
        assert_eq!(known.1, usize::from(adapter == "default"), "{adapter}");
    }
}

#[test]
fn datediff_for_an_adapter_without_forms_of_its_own_reads_both_dates() {
    // No portable form reads both dates in every dialect: DuckDB's `date_diff('day', a, b)` reads
    // `b` as a unit word in MySQL, Oracle, SQLite and sqlglot's default dialect. For no adapter,
    // and one Konstruct writes no forms for, datediff is a stand-in of both dates, by its plain
    // name as with the prefix, and the render says it guessed.
    for adapter in ["default", "mysql", "oracle", "sqlite", "glue", "vertica"] {
        let renderer = dispatching("", &[], "prod", adapter, &[]);
        for sql in [
            "{{ dbt.datediff('a', 'b', 'day') }}",
            "{{ datediff('a', 'b', 'day') }}",
        ] {
            let (text, guesses) = renderer.render_guessed(sql).unwrap();
            assert_eq!(text, "konstruct_macro(a, b)", "{adapter}: {sql}");
            assert!(guesses > 0, "{adapter}: {sql}");
        }
        // The other macros keep the portable form, which these dialects read.
        assert_eq!(
            renderer
                .render("{{ dateadd('day', 1, 'c') }}|{{ date_trunc('month', 'c') }}")
                .unwrap(),
            "date_add(c, interval (1) day)|date_trunc('month', c)",
            "{adapter}"
        );
    }
}

#[test]
fn the_type_macros_give_the_adapters_type_names_with_or_without_the_dbt_prefix() {
    let sql = "{{ type_string() }}|{{ dbt.type_string() }}|{{ type_int() }}|{{ type_bigint() }}|{{ type_float() }}|{{ type_numeric() }}|{{ type_timestamp() }}|{{ type_boolean() }}";
    for (adapter, expected) in [
        (
            "postgres",
            "TEXT|TEXT|integer|bigint|float|numeric(28,6)|timestamp|boolean",
        ),
        (
            "redshift",
            "TEXT|TEXT|integer|bigint|float|numeric(28,6)|timestamp|boolean",
        ),
        (
            "snowflake",
            "TEXT|TEXT|integer|bigint|float|numeric(28,6)|timestamp|boolean",
        ),
        (
            "bigquery",
            "string|string|INT64|bigint|FLOAT64|numeric|timestamp|boolean",
        ),
        (
            "databricks",
            "STRING|STRING|INT|bigint|FLOAT|decimal(28,6)|TIMESTAMP|BOOLEAN",
        ),
        (
            "spark",
            "STRING|STRING|INT|bigint|FLOAT|decimal(28,6)|TIMESTAMP|BOOLEAN",
        ),
        (
            "trino",
            "varchar|varchar|integer|bigint|double|decimal(28, 6)|timestamp|boolean",
        ),
        (
            "athena",
            "VARCHAR|VARCHAR|INTEGER|bigint|DOUBLE|DECIMAL(38,6)|timestamp|boolean",
        ),
        (
            "teradata",
            "varchar|varchar|integer|bigint|float|numeric(28,6)|timestamp|boolean",
        ),
        (
            "duckdb",
            "varchar|varchar|integer|bigint|float|numeric|timestamp|boolean",
        ),
        (
            "default",
            "varchar|varchar|integer|bigint|float|numeric|timestamp|boolean",
        ),
    ] {
        assert_eq!(rendered_for(adapter, sql), expected, "{adapter}");
    }
}

#[test]
fn each_of_dbts_macros_renders_the_same_by_its_plain_name() {
    let calls = [
        "date_trunc('month', 'c')",
        "dateadd('day', 1, 'c')",
        "datediff('a', 'b', 'week')",
        "last_day('c', 'month')",
        "cast('c', type_int())",
        "safe_cast('c', type_int())",
        "concat(['a', 'b'])",
        "hash('c')",
        "split_part('c', \"','\", 1)",
        "replace('c', \"'x'\", \"'y'\")",
        "length('c')",
        "right('c', 2)",
        "position(\"'x'\", 'c')",
        "any_value('c')",
        "bool_or('c')",
        "listagg('c', \"','\")",
        "string_literal('c')",
        "escape_single_quotes(\"it's\")",
        "date_spine('day', \"'2026-01-01'\", \"'2026-02-01'\")",
        "current_timestamp()",
        "type_string()",
        "type_bigint()",
        "type_numeric()",
        "type_float()",
        "type_boolean()",
        "type_timestamp()",
    ];
    for adapter in [
        "postgres",
        "redshift",
        "snowflake",
        "bigquery",
        "databricks",
        "spark",
        "trino",
        "athena",
        "teradata",
        "sqlserver",
        "duckdb",
        "default",
    ] {
        for call in calls {
            let bare = rendered_for(adapter, &format!("{{{{ {call} }}}}"));
            let prefixed = rendered_for(
                adapter,
                &format!(
                    "{{{{ dbt.{} }}}}",
                    call.replace("type_int()", "dbt.type_int()")
                ),
            );
            assert_eq!(bare, prefixed, "{adapter}: {call}");
            assert!(
                !bare.is_empty() || call == "escape_single_quotes(\"it's\")",
                "{adapter}: {call}"
            );
            assert!(
                !bare.contains("konstruct_macro")
                    || (adapter == "default" && call.starts_with("datediff")),
                "{adapter}: {call}: {bare}"
            );
        }
    }
}

#[test]
fn a_project_macro_named_like_a_type_macro_replaces_it() {
    let renderer = dispatching(
        "{% macro type_string() %}mine{% endmacro %}",
        &[],
        "prod",
        "snowflake",
        &[],
    );
    assert_eq!(renderer.render("{{ type_string() }}").unwrap(), "mine");
}

#[test]
fn translate_type_gives_the_adapters_type_name() {
    let sql = "{{ api.Column.translate_type('string') }}|{{ api.Column.translate_type('integer') }}|{{ api.Column.translate_type('Decimal') }}|{{ api.Column.numeric_type('numeric', 10, 2) }}";
    assert_eq!(
        rendered_for("snowflake", sql),
        "TEXT|integer|Decimal|numeric(10,2)"
    );
    assert_eq!(
        rendered_for("teradata", sql),
        "TEXT|integer|Decimal|numeric(10,2)"
    );
    let named = "{{ api.Column.translate_type('float') }}|{{ api.Column.translate_type('text') }}|{{ api.Column.translate_type('string') }}";
    assert_eq!(rendered_for("trino", named), "DOUBLE|text|VARCHAR");
    assert_eq!(rendered_for("athena", named), "float|VARCHAR|VARCHAR");
    assert_eq!(
        rendered_for("bigquery", sql),
        "string|INT64|Decimal|numeric"
    );
    assert_eq!(
        rendered_for("duckdb", sql),
        "varchar|integer|Decimal|numeric(10,2)"
    );
    // What the renderer does not know of the API stays what it was.
    assert_eq!(
        rendered_for(
            "snowflake",
            "{{ api.Relation.create(schema='s', identifier='i') }}"
        ),
        "konstruct_macro(s, i)"
    );
}

#[test]
fn column_types_of_the_api_follow_dbt_adapters() {
    let sql = "{{ api.Column.string_type(255) }}|{{ api.Column.numeric_type('numeric', none, none) }}|{{ api.Column.numeric_type('numeric', 12, 4) }}";
    assert_eq!(
        rendered_for("snowflake", sql),
        "character varying(255)|numeric|numeric(12,4)"
    );
    assert_eq!(
        rendered_for("bigquery", sql),
        "character varying(255)|numeric|numeric"
    );
    assert_eq!(
        rendered_for("databricks", sql),
        "character varying(255)|decimal|decimal(12,4)"
    );
    assert_eq!(
        rendered_for("teradata", sql),
        "character varying(255)|numeric|numeric(12,4)"
    );
    for adapter in ["trino", "athena"] {
        assert_eq!(
            rendered_for(adapter, sql),
            "varchar(255)|numeric|numeric(12,4)",
            "{adapter}"
        );
    }
    assert_eq!(
        rendered_for("athena", "{{ api.Column.string_type(0) }}"),
        "varchar"
    );
}

#[test]
fn trino_athena_and_teradata_write_the_macros_their_readers_parse() {
    let sql = "{{ dbt.dateadd('day', var('n', 3), 'd') }}|{{ dbt.replace('a', \"'x'\", \"'y'\") }}";
    for adapter in ["trino", "athena"] {
        assert_eq!(
            rendered_for(adapter, sql),
            "date_add('day', 3, d)|replace(a, 'x', 'y')"
        );
    }
    assert_eq!(
        rendered_for("teradata", sql),
        "date_add(d, interval (3) day)|oreplace(a, 'x', 'y')"
    );
    assert_eq!(
        rendered_for(
            "bigquery",
            "{{ api.Column.translate_type('text') }}|{{ dbt.type_int() }}|{{ dbt.type_float() }}"
        ),
        "STRING|INT64|FLOAT64"
    );
}

#[test]
fn a_projects_override_of_dbts_macro_is_what_dbt_dispatches_to() {
    // dbt's own macros dispatch through `adapter.dispatch(name, 'dbt')`, which searches the project
    // before dbt: the project's `<adapter>__x`, else its `default__x`, replaces dbt's form, by the
    // plain name, with the prefix and through `adapter.dispatch` alike.
    let own = "{% macro postgres__datediff(a, b, p) %}my_pg_dd({{ b }}, {{ p }}){% endmacro %}\
               {% macro default__type_string() %}my_default_text{% endmacro %}";
    let calls = [
        "{{ datediff('created_at', 'updated_at', 'day') }}",
        "{{ dbt.datediff('created_at', 'updated_at', 'day') }}",
        "{{ dbt.datediff(datepart='day', first_date='created_at', second_date='updated_at') }}",
        "{{ adapter.dispatch('datediff', 'dbt')('created_at', 'updated_at', 'day') }}",
    ];
    for adapter in ["postgres", "redshift"] {
        let renderer = dispatching(own, &[], "prod", adapter, &[]);
        for sql in calls {
            assert_eq!(
                renderer.render(sql).unwrap(),
                "my_pg_dd(updated_at, day)",
                "{adapter}: {sql}"
            );
        }
    }
    let snowflake = dispatching(own, &[], "prod", "snowflake", &[]);
    for sql in calls {
        assert_eq!(
            snowflake.render(sql).unwrap(),
            "datediff(day, created_at, updated_at)",
            "{sql}"
        );
    }
    for adapter in ["postgres", "snowflake", "bigquery", "default"] {
        let renderer = dispatching(own, &[], "prod", adapter, &[]);
        assert_eq!(
            renderer
                .render("{{ type_string() }}|{{ dbt.type_string() }}|{{ adapter.dispatch('type_string', 'dbt')() }}")
                .unwrap(),
            "my_default_text|my_default_text|my_default_text",
            "{adapter}"
        );
    }
}

#[test]
fn dbts_macro_without_an_override_is_dbts_own_through_adapter_dispatch() {
    let renderer = dispatching("", &[], "prod", "snowflake", &[]);
    let (text, guesses) = renderer
        .render_guessed(
            "{{ adapter.dispatch('datediff', 'dbt')('a', 'b', 'day') }}|{{ adapter.dispatch('type_string', macro_namespace='dbt')() }}",
        )
        .unwrap();
    assert_eq!(text, "datediff(day, a, b)|TEXT");
    assert_eq!(guesses, 0);
}

#[test]
fn a_plain_macro_named_like_dbts_is_not_what_dbt_dispatches_to() {
    // dbt's dispatch looks only for `<prefix>__datediff`: a project's `datediff` replaces the plain
    // name, which the model calls, but not `dbt.datediff` or `adapter.dispatch('datediff', 'dbt')`.
    let own = "{% macro datediff(a, b, p) %}PLAIN{% endmacro %}";
    let renderer = dispatching(own, &[("pk", own)], "prod", "snowflake", &[]);
    assert_eq!(
        renderer
            .render("{{ datediff('a', 'b', 'day') }}|{{ dbt.datediff('a', 'b', 'day') }}|{{ adapter.dispatch('datediff', 'dbt')('a', 'b', 'day') }}")
            .unwrap(),
        "PLAIN|datediff(day, a, b)|datediff(day, a, b)"
    );
}

#[test]
fn dbts_macro_is_dispatched_along_the_search_order_of_the_dbt_namespace() {
    // `dispatch: [{macro_namespace: dbt, search_order: [shop, pk, dbt]}]` lets a package replace
    // dbt's form; without it the package is not searched, and dbt's own ends the search.
    let pk = "{% macro postgres__datediff(a, b, p) %}pk_dd({{ a }}){% endmacro %}\
              {% macro default__listagg(measure, delimiter_text, order_by_clause, limit_num) %}pk_agg({{ measure }}, {{ delimiter_text }}, {{ limit_num }}){% endmacro %}";
    let sql =
        "{{ dbt.datediff('a', 'b', 'day') }}|{{ datediff('a', 'b', 'day') }}|{{ listagg('c') }}";
    let ordered = dispatching(
        "",
        &[("pk", pk)],
        "prod",
        "postgres",
        &[("dbt", &["shop", "pk", "dbt"])],
    );
    assert_eq!(
        ordered.render(sql).unwrap(),
        "pk_dd(a)|pk_dd(a)|pk_agg(c, ',', None)"
    );
    let unordered = dispatching("", &[("pk", pk)], "prod", "postgres", &[]);
    assert_eq!(
        unordered.render(sql).unwrap(),
        "((b)::date - (a)::date)|((b)::date - (a)::date)|string_agg(c, ',')"
    );
    let after = dispatching(
        "",
        &[("pk", pk)],
        "prod",
        "postgres",
        &[("dbt", &["shop", "dbt", "pk"])],
    );
    assert_eq!(after.render(sql).unwrap(), unordered.render(sql).unwrap());
    // The project, first in the order, is searched before the package.
    let own = "{% macro default__datediff(a, b, p) %}mine({{ a }}){% endmacro %}";
    let both = dispatching(
        own,
        &[("pk", pk)],
        "prod",
        "postgres",
        &[("dbt", &["shop", "pk", "dbt"])],
    );
    assert_eq!(
        both.render("{{ dbt.datediff('a', 'b', 'day') }}").unwrap(),
        "mine(a)"
    );
}

#[test]
fn each_macro_block_of_a_file_is_read_on_its_own() {
    let own = "{% macro a() %}A{% endmacro %}\n{% ##### %}\n{% macro b() %}{{ 1 + }}{% endmacro %}\
        {% set ignored = 1 %}{% macro c() %}C{{ ignored }}{% endmacro %}";
    let macros = Macros {
        packages: Vec::new(),
        own: MacroFiles(vec![super::MacroFile {
            path: "macros/m.sql".into(),
            text: own.into(),
        }]),
        project_name: Some("shop".into()),
        variables: Vec::new(),
        target_name: "prod".into(),
        target_schema: None,
        target_database: None,
        dispatch: Vec::new(),
    };
    let found = Renderer::new(tables(), "duckdb", macros);
    // dbt reads nothing outside the blocks, so `ignored` is not defined in `c`.
    assert_eq!(
        found.render("{{ a() }}{{ c() }}|{{ b(1) }}").unwrap(),
        "AC|konstruct_macro(1)"
    );
    assert_eq!(
        found.unparsed(),
        [super::Unparsed {
            path: "macros/m.sql".into(),
            macros: vec!["b".into()],
        }]
    );
}

#[test]
fn an_override_of_ref_or_source_calls_dbt_s_own_through_builtins() {
    let own = "{% macro source(a, b) %}{% do return(builtins.source(a, b)) %}{% endmacro %}\
        {% macro ref(m) %}{% if target.schema == 'wizard' %}{{ return(builtins.ref(m).include(database=false)) }}\
        {% endif %}{{ return(builtins.ref(m)) }}{% endmacro %}\
        {% macro events() %}{{ source('app', 'events') }}{% endmacro %}";
    let found = renderer(own, &[]);
    let (text, guesses) = found
        .render_guessed("{{ source('app', 'events') }}|{{ ref('orders') }}|{{ events() }}")
        .unwrap();
    // The override of ref reads target.schema, which no profile gives here: its calls resolve as
    // dbt's own, and only they are counted.
    assert_eq!(
        (text.as_str(), guesses),
        (
            "\"db\".\"raw\".\"events\"|\"db\".\"main\".\"orders\"|\"db\".\"raw\".\"events\"",
            0
        )
    );
    assert_eq!(found.unfollowed(), [("ref".to_string(), "unknown", 1)]);
    assert_eq!(
        render("{{ builtins.config(materialized='view') }}{{ builtins.source('app', 'events') }}"),
        "\"db\".\"raw\".\"events\""
    );
}

#[test]
fn a_file_of_macro_tags_that_never_end_loads_in_linear_time() {
    // A ratio of two sizes, so a slow build or an emulated machine does not fail it: four times
    // the tags take about four times as long, where a quadratic read takes sixteen.
    let load = |size: usize| {
        let mut own = String::new();
        let mut count = 0;
        while own.len() < size {
            own.push_str(&format!("{{% macro m{count}(a) %}}\n"));
            count += 1;
        }
        let fastest = (0..3)
            .map(|_| {
                let started = std::time::Instant::now();
                let found = renderer(&own, &[]);
                let elapsed = started.elapsed();
                assert_eq!(found.unparsed().len(), 1);
                assert_eq!(found.unparsed()[0].macros.len(), count);
                elapsed
            })
            .min()
            .unwrap();
        fastest.as_secs_f64()
    };
    let (small, large) = (load(256 * 1024), load(1024 * 1024));
    assert!(large < small * 10.0, "{small} s, then {large} s");
}

#[test]
fn a_template_s_calls_are_counted_in_time_linear_in_its_names_and_files() {
    // Each file declares the same macro and the template calls it again and again: each name is
    // looked up once, so many files cost no more for each call.
    let count = |files: usize| {
        let unparsed: Vec<super::Unparsed> = (0..files)
            .map(|at| super::Unparsed {
                path: format!("macros/m{at}.sql"),
                macros: vec!["m".to_string()],
            })
            .collect();
        let template = format!("{{# {}1 #}} select 1 as c", "m(".repeat(200_000));
        let fastest = (0..3)
            .map(|_| {
                let mut callers = super::Callers::new(&unparsed);
                let started = std::time::Instant::now();
                callers.add(&template);
                let elapsed = started.elapsed();
                assert_eq!(callers.counts(), vec![1; files]);
                elapsed
            })
            .min()
            .unwrap();
        fastest.as_secs_f64()
    };
    let (few, many) = (count(10), count(1_000));
    assert!(many < few * 10.0, "{few} s, then {many} s");
}

#[test]
fn an_override_follows_a_call_it_makes_of_itself_with_other_arguments() {
    // ref('old') calls ref('mid'), which the override sends to dbt's own ref('orders'): dbt gives
    // orders, and so does the render, not dbt's own ref('mid').
    let own = "{% macro ref(m) %}\
        {%- if m == 'old' -%}{{ return(ref('mid')) }}{%- endif -%}\
        {%- if m == 'mid' -%}{{ return(builtins.ref('orders')) }}{%- endif -%}\
        {{ return(builtins.ref(m)) }}{% endmacro %}";
    let found = renderer(own, &[]);
    assert_eq!(
        found.render("select id from {{ ref('old') }}").unwrap(),
        "select id from \"db\".\"main\".\"orders\""
    );
    assert!(found.unfollowed().is_empty());
    // A cycle through other arguments ends where the same arguments come round again.
    let cycle = renderer(
        "{% macro ref(m) %}{{ return(ref('orders' if m == 'old' else 'old')) }}{% endmacro %}",
        &[],
    );
    assert_eq!(cycle.render("{{ ref('old') }}").unwrap(), "old");
    assert!(cycle.unfollowed().is_empty());
}

#[test]
fn an_override_that_cannot_follow_a_call_of_itself_resolves_the_template_s_call_as_dbt_s_own() {
    // mid's override reads a method of dbt's Relation: ref('old'), sent on to ref('mid'), is not
    // followed as a whole, and counted, as ref('mid') called alone is.
    let own = "{% macro ref(m) %}\
        {%- if m == 'old' -%}{{ return(ref('mid')) }}{%- endif -%}\
        {%- if m == 'mid' -%}{{ return(builtins.ref('orders').include(database=false)) }}{%- endif -%}\
        {{ return(builtins.ref(m)) }}{% endmacro %}";
    let found = renderer(own, &[]);
    assert_eq!(found.render("{{ ref('old') }}").unwrap(), "old");
    assert_eq!(found.unfollowed(), [("ref".to_string(), "unknown", 1)]);
    // An override that sends each name on to another, without end, as dbt fails to.
    let endless = renderer(
        "{% macro ref(m) %}{{ return(ref(m ~ 'x')) }}{% endmacro %}",
        &[],
    );
    assert_eq!(
        endless.render("{{ ref('orders') }}").unwrap(),
        "\"db\".\"main\".\"orders\""
    );
    assert_eq!(endless.unfollowed(), [("ref".to_string(), "depth", 1)]);
}

#[test]
fn an_override_s_calls_of_itself_with_large_arguments_cost_next_to_nothing() {
    // Arguments that are not a few plain values are never compared (two ranges of a hundred
    // thousand numbers each, or a list of a thousand of them, compared at each level).
    for argument in ["range(100000)", "[range(100000)] * 1000"] {
        let own = format!(
            "{{% macro ref(a, b=none, c=0) %}}{{% if c < 190 %}}\
             {{% set x = ref({argument}, b or a, c + 1) %}}{{% endif %}}\
             {{{{ return(builtins.ref(b or a)) }}}}{{% endmacro %}}"
        );
        let found = renderer(&own, &[]);
        let started = std::time::Instant::now();
        assert_eq!(
            found.render("select id from {{ ref('orders') }}").unwrap(),
            "select id from \"db\".\"main\".\"orders\""
        );
        let elapsed = started.elapsed();
        assert_eq!(found.unfollowed(), [("ref".to_string(), "arguments", 1)]);
        assert!(elapsed.as_secs_f64() < 5.0, "{argument}: {elapsed:?}");
    }
}

#[test]
fn an_override_that_calls_itself_is_followed_and_counted_once_a_call() {
    // dbt would recurse without end; the calls the override makes of itself resolve as dbt's own.
    let own = "{% macro ref(m) %}{% if target.schema == 'x' %}{% endif %}\
        {{ return(ref(m) ~ ref(m) ~ ref(m)) }}{% endmacro %}";
    let found = renderer(own, &[]);
    assert_eq!(
        found.render("{{ ref('orders') }}").unwrap(),
        "\"db\".\"main\".\"orders\""
    );
    assert_eq!(found.unfollowed(), [("ref".to_string(), "unknown", 1)]);
    let followed = renderer(
        "{% macro ref(m) %}{{ return(ref(m) ~ '') }}{% endmacro %}",
        &[],
    );
    assert_eq!(
        followed.render("{{ ref('orders') }}").unwrap(),
        "\"db\".\"main\".\"orders\""
    );
    assert!(followed.unfollowed().is_empty());
}

#[test]
fn a_call_one_override_makes_of_the_other_is_followed_as_a_call_of_itself() {
    // source('s', 'legacy') sends on to ref('mid'), which reads a method of dbt's Relation: the
    // template's source() is not followed as a whole and resolves as dbt's own, counted under
    // source, not ref('mid') resolved alone and source() counted as followed.
    let own = "{% macro source(a, b) %}\
        {%- if b == 'legacy' -%}{{ return(ref('mid')) }}{%- endif -%}\
        {{ return(builtins.source(a, b)) }}{% endmacro %}\
        {% macro ref(m) %}\
        {%- if m == 'mid' -%}{{ return(builtins.ref('orders').include(database=false)) }}{%- endif -%}\
        {{ return(builtins.ref(m)) }}{% endmacro %}";
    let found = renderer(own, &[]);
    assert_eq!(
        found
            .render("select id from {{ source('s', 'legacy') }}")
            .unwrap(),
        "select id from s.legacy"
    );
    assert_eq!(found.unfollowed(), [("source".to_string(), "unknown", 1)]);
    // Where ref('mid') can be followed, source() gives what it gives, as dbt does.
    let followed = renderer(&own.replace(".include(database=false)", ""), &[]);
    assert_eq!(
        followed
            .render("select id from {{ source('s', 'legacy') }}")
            .unwrap(),
        "select id from \"db\".\"main\".\"orders\""
    );
    assert!(followed.unfollowed().is_empty());
}

#[test]
fn overrides_that_call_each_other_without_end_stop_at_the_depth_shared() {
    // ref and source send each call on to the other with other arguments, without end, as dbt
    // fails to: the depth is counted across both, and the template's source() resolves as dbt's
    // own, counted under source alone.
    let own = "{% macro ref(m, n=0) %}{{ return(source('s', m, n + 1)) }}{% endmacro %}\
        {% macro source(a, m, n=0) %}{{ return(ref(m, n + 1)) }}{% endmacro %}";
    let found = renderer(own, &[]);
    assert_eq!(found.render("{{ source('s', 't') }}").unwrap(), "s.t");
    assert_eq!(found.unfollowed(), [("source".to_string(), "depth", 1)]);
    assert_eq!(
        found.render("{{ ref('orders') }}").unwrap(),
        "\"db\".\"main\".\"orders\""
    );
    assert_eq!(
        found.unfollowed(),
        [
            ("ref".to_string(), "depth", 1),
            ("source".to_string(), "depth", 1)
        ]
    );
}
