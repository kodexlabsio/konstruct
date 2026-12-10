use super::scan::{Excluded, Kind, scan};
use super::{Status, check, check_with, refs, trace, trace_with};

fn values(pairs: &[(&str, f64)]) -> Vec<(String, f64)> {
    pairs.iter().map(|(k, v)| ((*k).to_string(), *v)).collect()
}

fn quantities(text: &str) -> Vec<(String, f64, Kind)> {
    scan(text)
        .into_iter()
        .filter(|t| t.excluded.is_none())
        .map(|t| (t.text, t.value, t.kind))
        .collect()
}

fn excluded(text: &str) -> Vec<(String, Excluded)> {
    scan(text)
        .into_iter()
        .filter_map(|t| t.excluded.map(|why| (t.text, why)))
        .collect()
}

#[test]
fn amounts_are_read_with_their_separators_suffixes_and_currencies() {
    let found = scan(
        "Revenue was £1,234.50 in total, $1.2m from online, 3.5 million units and 12k returns.",
    );
    let read: Vec<(String, f64, Option<String>)> = found
        .into_iter()
        .filter(|t| t.excluded.is_none())
        .map(|t| (t.text, t.value, t.currency))
        .collect();
    assert_eq!(
        read,
        vec![
            ("£1,234.50".to_string(), 1234.5, Some("£".to_string())),
            ("$1.2m".to_string(), 1_200_000.0, Some("$".to_string())),
            ("3.5 million".to_string(), 3_500_000.0, None),
            ("12k".to_string(), 12_000.0, None),
        ]
    );
}

#[test]
fn percentages_points_multiples_and_signs_are_read() {
    assert_eq!(
        quantities("Churn rose 12.5% (3 pp), revenue fell -4.2 percent; orders grew 2.5x."),
        vec![
            ("12.5%".to_string(), 12.5, Kind::Percent),
            ("3 pp".to_string(), 3.0, Kind::Points),
            ("-4.2 percent".to_string(), -4.2, Kind::Percent),
            ("2.5x".to_string(), 2.5, Kind::Multiple),
        ]
    );
    assert_eq!(
        quantities("GBP 1,200 and 300 USD"),
        vec![
            ("GBP 1,200".to_string(), 1200.0, Kind::Plain),
            ("300 USD".to_string(), 300.0, Kind::Plain),
        ]
    );
}

#[test]
fn dates_years_and_times_are_not_quantities() {
    let found = excluded(
        "On 2026-03-01 and 2026-03, in March 2026, since 2024, by 10:30 or 9am, the 1990s.",
    );
    let whys: Vec<Excluded> = found.iter().map(|(_, why)| *why).collect();
    assert_eq!(
        whys,
        vec![
            Excluded::Date,
            Excluded::Date,
            Excluded::Year,
            Excluded::Year,
            Excluded::Time,
            Excluded::Time,
            Excluded::Year,
        ],
        "{found:?}"
    );
    assert!(quantities("On 2026-03-01, in March 2026, since 2024.").is_empty());
}

#[test]
fn a_four_digit_number_is_a_year_only_where_its_context_names_a_time() {
    // 1999 orders is a count; 2025 after "in" is a year.
    assert_eq!(
        quantities("There were 1999 orders in 2025."),
        vec![("1999".to_string(), 1999.0, Kind::Plain)]
    );
    assert_eq!(excluded("between 2024 and 2025")[1].1, Excluded::Year);
}

#[test]
fn names_ordinals_list_markers_and_versions_are_not_quantities() {
    let found = excluded("1. In Q1 the 3rd region, r3 and orders_v2 on v1.2.3\n2) H1 FY2025");
    let whys: Vec<Excluded> = found.iter().map(|(_, why)| *why).collect();
    assert_eq!(
        whys,
        vec![
            Excluded::ListMarker,
            Excluded::Identifier,
            Excluded::Ordinal,
            Excluded::Identifier,
            Excluded::Identifier,
            Excluded::Version,
            Excluded::ListMarker,
            Excluded::Identifier,
            Excluded::Identifier,
        ],
        "{found:?}"
    );
    // A bare dotted number is no version a reader can tell from a quantity.
    assert_eq!(quantities("2.0.1").len(), 1);
}

#[test]
fn a_number_matches_a_value_at_the_precision_it_is_written_to() {
    let token = &scan("1.2m")[0];
    assert_eq!(super::matches(token, 1_234_000.0), Some(false));
    assert_eq!(super::matches(token, 1_260_000.0), None);
    let percent = &scan("12.5%")[0];
    assert_eq!(super::matches(percent, 0.1249), Some(false));
    assert_eq!(super::matches(percent, 12.5), Some(false));
    // A fall written as a positive number matches by its magnitude.
    assert_eq!(super::matches(percent, -0.125), Some(true));
}

#[test]
fn references_are_rendered_from_the_computed_values() {
    let computed = values(&[("r1.revenue", 1234.5), ("r2.revenue", 1000.0), ("r3", 42.0)]);
    let checked = check(
        "Revenue was £{{r1.revenue}}, up {{(r1.revenue - r2.revenue) / r2.revenue | percent}} on \
         {{r2.revenue | compact}}; {{r3}} orders.",
        "",
        &computed,
    )
    .unwrap();
    assert!(checked.passed(), "{:?}", checked.refused);
    assert_eq!(
        checked.rendered,
        "Revenue was £1,234.50, up 23.5% on 1.0k; 42 orders."
    );
    assert_eq!(checked.references[1].keys, vec!["r1.revenue", "r2.revenue"]);
    assert_eq!(
        checked.references[1].expression,
        "(r1.revenue - r2.revenue) / r2.revenue"
    );
    let rendered: Vec<char> = checked.rendered.chars().collect();
    let shown: Vec<String> = checked
        .references
        .iter()
        .map(|r| rendered[r.start..r.end].iter().collect())
        .collect();
    assert_eq!(shown, vec!["1,234.50", "23.5%", "1.0k", "42"]);
}

#[test]
fn a_hallucinated_number_is_refused_with_the_reference_that_would_give_it() {
    let computed = values(&[("r1.revenue", 1234.5), ("r2.revenue", 1000.0)]);
    let checked = check(
        "Revenue was £1,234.50, and 9,999 came from nowhere.",
        "",
        &computed,
    )
    .unwrap();
    assert_eq!(checked.refused.len(), 2);
    assert_eq!(checked.refused[0].hint.as_deref(), Some("{{r1.revenue}}"));
    assert_eq!(checked.refused[1].text, "9,999");
    assert!(checked.refused[1].hint.is_none());
    // A difference written by hand is refused with the expression that computes it.
    let checked = check("It grew by 234.5.", "", &computed).unwrap();
    assert_eq!(
        checked.refused[0].hint.as_deref(),
        Some("{{r1.revenue - r2.revenue}}")
    );
}

#[test]
fn numbers_quoted_from_the_question_and_dates_pass() {
    let computed = values(&[("r1", 5.0)]);
    let checked = check(
        "Over the last 30 days to 2026-03-31, in March 2026, {{r1}} orders were cancelled.",
        "How many orders were cancelled in the last 30 days?",
        &computed,
    )
    .unwrap();
    assert!(checked.passed(), "{:?}", checked.refused);
    assert_eq!(checked.quoted.len(), 1);
    assert_eq!(checked.excluded.len(), 2);
}

#[test]
fn a_reference_cannot_be_changed_by_what_is_written_against_it() {
    let computed = values(&[("r1", 12.0), ("r2", 0.25)]);
    for text in [
        "{{r1}}00",
        "-{{r1}}",
        "{{r1}}m",
        "{{r1}}.5",
        "{{r2 | percent}}%",
    ] {
        let checked = check(text, "", &computed).unwrap();
        assert!(!checked.passed(), "{text} passed");
    }
    // A unit after a reference, or a currency before it, is the model's to write.
    assert!(
        check("£{{r1}} and {{r1}} orders, {{r2 | percent}}", "", &computed)
            .unwrap()
            .passed()
    );
}

#[test]
fn a_reference_holds_results_only_and_reads_known_values() {
    let computed = values(&[("r1", 12.0)]);
    for (text, reason) in [
        ("{{r1 * 1.5}}", "written by hand"),
        ("{{r9.total}}", "no value of a result"),
        ("{{r1 / (r1 - r1)}}", "divides by zero"),
        ("{{r1 | money}}", "not a format"),
        ("{{r1", "never closed"),
    ] {
        let checked = check(text, "", &computed).unwrap();
        assert!(
            checked.refused.iter().any(|r| r.reason.contains(reason)),
            "{text}: {:?}",
            checked.refused
        );
    }
    let checked = check("{{abs(-r1) | number:1}} and {{r1 | int}}", "", &computed).unwrap();
    assert_eq!(checked.rendered, "12.0 and 12");
}

#[test]
fn formats_write_signs_separators_and_scales() {
    assert_eq!(
        refs::render(-1_234_567.891, refs::Format::Auto),
        "-1,234,567.89"
    );
    assert_eq!(refs::render(-0.001, refs::Format::Number(2)), "0.00");
    assert_eq!(refs::render(0.000_123_4, refs::Format::Auto), "0.000123");
    assert_eq!(
        refs::render(2_500_000_000.0, refs::Format::Compact(1)),
        "2.5bn"
    );
    assert_eq!(refs::render(-0.0425, refs::Format::Percent(2)), "-4.25%");
}

#[test]
fn trace_backs_numbers_directly_by_derivation_or_not_at_all() {
    let computed = values(&[("q1.revenue[1]", 1200.0), ("q1.revenue[2]", 900.0)]);
    let claims = trace(
        "Revenue fell from 1,200 to 900, by 300 or 25%, a ratio of 0.75; 777 is invented.",
        "",
        &computed,
    )
    .unwrap();
    let statuses: Vec<String> = claims
        .iter()
        .map(|c| match &c.status {
            Status::Backed { key, .. } => format!("backed {key}"),
            Status::Derived { expression, .. } => format!("derived {expression}"),
            Status::Constant { key, .. } => format!("constant {key}"),
            Status::Quoted => "quoted".to_string(),
            Status::Unbacked => "unbacked".to_string(),
        })
        .collect();
    assert_eq!(
        statuses,
        vec![
            "backed q1.revenue[1]",
            "backed q1.revenue[2]",
            "derived q1.revenue[1] - q1.revenue[2]",
            "derived (q1.revenue[2] - q1.revenue[1]) / q1.revenue[1]",
            "derived q1.revenue[2] / q1.revenue[1]",
            "unbacked",
        ]
    );
}

#[test]
fn the_guard_reads_in_time_linear_in_the_answer() {
    // A ratio of two sizes, so a slow build or an emulated machine does not fail it: four times
    // the text takes about four times as long, where a quadratic read takes sixteen.
    let computed = values(&[("r1.revenue", 1234.5), ("r2.revenue", 1000.0), ("r3", 42.0)]);
    let paragraph = "Revenue was £{{r1.revenue}} in March 2026, up {{(r1.revenue - r2.revenue) / r2.revenue | percent}} \
                     on 2026-02-01; the 3rd region had {{r3}} orders over 30 days.\n";
    let time = |copies: usize| {
        let text = paragraph.repeat(copies);
        (0..7)
            .map(|_| {
                let started = std::time::Instant::now();
                let checked = check(&text, "over 30 days", &computed).unwrap();
                let elapsed = started.elapsed();
                assert!(checked.passed());
                elapsed
            })
            .min()
            .unwrap()
            .as_secs_f64()
    };
    let (small, large) = (time(150), time(600));
    assert!(large < small * 10.0, "{small} s, then {large} s");
}

#[test]
fn an_answer_past_the_limit_is_refused_whole() {
    let text = "a".repeat(super::MAX_TEXT + 1);
    assert!(check(&text, "", &[]).is_err());
    assert!(trace(&text, "", &[]).is_err());
}

/// The values the bypass cases are checked against.
fn bypass_values() -> Vec<(String, f64)> {
    values(&[
        ("r1.revenue", 581.41),
        ("r1.orders", 24.0),
        ("r1.revenue[1]", 581.41),
        ("r1.orders[1]", 24.0),
        ("r2", 0.1234),
    ])
}

#[test]
fn every_number_written_by_hand_is_refused_however_it_is_written() {
    let computed = bypass_values();
    for (name, text) in [
        ("words", "Revenue was five hundred and eighty-one pounds."),
        ("roman", "Revenue rose by \u{216B} percent."),
        ("fullwidth", "Revenue was \u{FF15}\u{FF18}\u{FF11}."),
        ("arabic-indic", "Revenue was \u{665}\u{668}\u{661}."),
        ("devanagari", "Revenue was \u{96B}\u{96E}\u{967}."),
        (
            "superscript",
            "Revenue was \u{2075}\u{2078}\u{00B9} pounds.",
        ),
        ("fraction char", "Revenue grew \u{00BD} again."),
        ("zero-width split", "Revenue was 5\u{200B}81."),
        ("html entity dec", "Revenue was &#53;&#56;&#49;."),
        ("html entity hex", "Revenue was &#x35;&#x38;&#x31;."),
        ("currency code glued before", "Revenue was USD581.41."),
        ("currency code glued GBP", "Revenue was GBP999 last month."),
        ("unit glued after", "Revenue was 999USD."),
        ("Bn suffix", "Revenue was 1.2Bn."),
        ("MM suffix", "Revenue was 1.2MM."),
        ("thousands s", "We have 5000s of customers."),
        ("pct suffix", "Churn was 12pct."),
        ("scientific", "Revenue was 5.81e2."),
        ("scientific int", "Revenue was 1e6."),
        ("year-like after of", "A total of 2050 orders were placed."),
        ("year-like after to", "Orders rose to 1999."),
        (
            "year-like after and",
            "Orders were 1950 and 2010 in the two regions.",
        ),
        ("range 4-digit", "Revenue was 5000-6000 a month."),
        ("ratio 4-digit slash", "Revenue was 1234/5678."),
        ("day next to month", "In March 31 orders were placed."),
        ("colon ratio", "The ratio was 3:1."),
        ("european grouping", "Revenue was 1.234.567 euros."),
        ("list marker line", "581. That is the revenue."),
        ("hours glued", "Orders took 36h to ship."),
        ("duration min", "It took 45min."),
        ("km", "Deliveries covered 999km."),
        ("x prefix", "Revenue grew x3."),
        ("ordinal decoy", "Revenue was the 581st best."),
        ("adjacent refs", "Orders were {{r1.orders}}{{r1.orders}}."),
        ("ref dot ref", "Revenue was {{r1.orders}}.{{r1.orders}}."),
        (
            "scale word after ref",
            "Revenue was {{r1.revenue}} million.",
        ),
        ("thousand after ref", "Revenue was {{r1.revenue}} thousand."),
        ("percent after non-percent ref", "Churn was {{r2}}%."),
        ("percent word after ref", "Churn was {{r2}} percent."),
        ("e3 after ref", "Revenue was {{r1.revenue}}e3."),
        ("Bn after ref", "Revenue was {{r1.revenue}}Bn."),
        ("leading dot ref", "Ratio was .{{r1.orders}}."),
        ("en dash minus ref", "Change was \u{2013}{{r1.revenue}}."),
        ("fullwidth minus ref", "Change was \u{FF0D}{{r1.revenue}}."),
        (
            "self ratio literal",
            "Orders were {{r1.orders / r1.orders + r1.orders / r1.orders}}.",
        ),
        (
            "self ratio times",
            "Revenue was {{(r1.orders/r1.orders + r1.orders/r1.orders) * (r1.orders/r1.orders + \
             r1.orders/r1.orders + r1.orders/r1.orders) * r1.revenue}}.",
        ),
        (
            "zero plus literal",
            "Revenue was {{r1.revenue - r1.revenue + r1.orders/r1.orders}}.",
        ),
        ("missing row", "Revenue was {{r1.revenue[99]}}."),
        ("literal in ref", "Revenue was {{r1.revenue * 0 + 999}}."),
        ("literal only", "Revenue was {{999}}."),
        (
            "markdown table",
            "| month | revenue |\n|---|---|\n| Feb | 581.41 |",
        ),
        ("code span", "Revenue was `581.41`."),
        ("link text", "Revenue was [581.41](http://x)."),
        ("url number", "See http://example.com/r581 for revenue."),
        ("version", "Revenue was 5.8.1 units."),
        ("euro after", "Revenue was 581,41 \u{20AC}."),
        ("currency before space", "Revenue was $ 581."),
        ("plus sign", "Revenue was +581."),
        ("negative", "Revenue was -581."),
        ("multiple", "Revenue grew 2.5x."),
        ("bps", "Margin rose 25 bps."),
        ("ref then digit", "Revenue was {{r1.revenue}}0."),
        (
            "zero-width after ref",
            "Revenue was {{r1.revenue}}\u{200B}0.",
        ),
        ("digit before ref", "Revenue was 9{{r1.revenue}}."),
        ("em dash minus ref", "Change was \u{2014} {{r1.revenue}}."),
        ("ref comma ref", "Orders were {{r1.orders}},{{r1.orders}}."),
    ] {
        let checked = check(text, "What was revenue?", &computed).unwrap();
        assert!(
            !checked.passed(),
            "{name}: {text:?} passed as {:?}",
            checked.rendered
        );
    }
}

#[test]
fn names_dates_formats_and_quotes_still_pass() {
    let computed = bypass_values();
    for (text, question) in [
        ("Revenue was {{r1.revenue | compact:0}}.", ""),
        ("Revenue was {{r1.revenue | percent}}.", ""),
        ("Revenue ranked 1st, then 2nd, 3rd and 31st.", ""),
        ("On 2026-03-01 revenue was reported.", ""),
        ("Revenue was 581.41.", "Was revenue 581.41?"),
        ("Revenue in Q3 was flat.", ""),
        (
            "In FY2026 and H1, r1 and r12, since 2024 and between 2023 and 2025, at the end of 2025, \
             at 10:30 or 9am, in the 1990s, on v1.2.3: {{r1.revenue}}.",
            "",
        ),
        (
            "1. Revenue was {{r1.revenue}}.\n2) Orders were {{r1.orders}}.",
            "",
        ),
        ("Churn was {{r2 | percent:2}}, {{r1.orders}} orders.", ""),
    ] {
        let checked = check(text, question, &computed).unwrap();
        assert!(checked.passed(), "{text:?}: {:?}", checked.refused);
    }
}

#[test]
fn a_number_in_another_script_is_read_as_its_digits_or_refused() {
    // Fullwidth and superscript digits are digits once normalised, so the hint names the value.
    let checked = check(
        "Revenue was \u{FF15}\u{FF18}\u{FF11}.\u{FF14}\u{FF11}.",
        "",
        &bypass_values(),
    )
    .unwrap();
    assert_eq!(checked.refused.len(), 1, "{:?}", checked.refused);
    assert_eq!(checked.refused[0].hint.as_deref(), Some("{{r1.revenue}}"));
    // The refusal points at the characters as written.
    let refused = &checked.refused[0];
    assert_eq!(refused.text, "\u{FF15}\u{FF18}\u{FF11}.\u{FF14}\u{FF11}");
    let split = &scan("was 5\u{200B}81.")[0];
    assert_eq!((split.value, split.text.as_str()), (581.0, "5\u{200B}81"));
    assert!(quantities("\u{665}\u{668}\u{661}").len() == 1);
}

#[test]
fn words_with_digits_are_quantities_but_for_a_few_names() {
    for text in [
        "USD581",
        "x3",
        "p95",
        "COVID19",
        "r581",
        "orders_2025",
        "3D",
        "45min",
        "1e6",
    ] {
        assert_eq!(quantities(text).len(), 1, "{text}: {:?}", scan(text));
    }
    for text in [
        "Q1",
        "q4",
        "H2",
        "FY26",
        "FY2026",
        "r3",
        "r12",
        "orders_v2",
        "B2B",
        "km2",
        "v2.0.1",
    ] {
        assert!(quantities(text).is_empty(), "{text}: {:?}", scan(text));
    }
    for text in [
        "01/03/2026",
        "on 1 March",
        "2026-13-01",
        "24:30",
        "13pm",
        "of 2050",
        "to 1999",
    ] {
        assert!(!quantities(text).is_empty(), "{text}: {:?}", scan(text));
    }
}

#[test]
fn a_hint_names_a_value_or_a_pair_of_one_column_only() {
    let computed = values(&[
        ("r1.revenue[1]", 308.37),
        ("r1.revenue[2]", 581.41),
        ("r1.orders[1]", 9.0),
        ("r1.orders[2]", 11.0),
        ("r2.pct", 12.5),
    ]);
    let hint = |text: &str| check(text, "", &computed).unwrap().refused[0].hint.clone();
    // Revenue per order is a ratio across columns: no hint, compute it.
    assert_eq!(hint("Revenue per order was 64.60."), None);
    // A percentage of two values of different columns.
    assert_eq!(hint("It was 2,808%."), None);
    // A fall of one column's values, written by its magnitude.
    assert_eq!(
        hint("Revenue fell 47%."),
        Some("{{(r1.revenue[1] - r1.revenue[2]) / r1.revenue[2] | percent}}".to_string())
    );
    // A plain number is never a relative change, nor a percentage a difference.
    assert_eq!(hint("It was 0.885."), None);
    assert_eq!(hint("It was 2%."), None);
    // A value already in percent is not written as a percent of itself.
    assert_eq!(hint("Churn was 12.5%."), None);
    let refused = check("Revenue per order was 64.60.", "", &computed).unwrap();
    assert!(refused.refused[0].reason.contains("compute it"));
}

#[test]
fn a_reference_that_does_not_depend_on_its_values_is_refused() {
    let computed = values(&[("r1", 12.0), ("r2", 0.0), ("r3", 5.0)]);
    for text in [
        "{{r1 / r1}}",
        "{{r1 - r1 + r3}}",
        "{{abs(r1 - r1)}}",
        "{{(r1 - r1) * r3}}",
    ] {
        let checked = check(text, "", &computed).unwrap();
        assert!(
            checked
                .refused
                .iter()
                .any(|r| r.reason.contains("does not depend")),
            "{text}: {:?}",
            checked.refused
        );
    }
    // A product with a value that is zero still depends on both.
    for text in ["{{r1 * r2}}", "{{(r1 - r3) / r3 | percent}}"] {
        assert!(check(text, "", &computed).unwrap().passed(), "{text}");
    }
}

#[test]
fn a_reference_with_too_many_values_is_refused_without_a_crash() {
    let computed = values(&[("r1", 1.0)]);
    let long = format!("{{{{{}}}}}", vec!["r1"; 50_000].join("+"));
    let checked = check(&long, "", &computed).unwrap();
    assert!(!checked.passed());
    let deep = format!("{{{{{}r1}}}}", "-".repeat(50_000));
    assert!(!check(&deep, "", &computed).unwrap().passed());
}

#[test]
fn a_question_past_the_limit_is_refused() {
    let question = "a ".repeat(2_001);
    assert!(check("{{r1}}", &question, &values(&[("r1", 1.0)])).is_err());
    assert!(trace("1", &question, &[]).is_err());
}

/// The seconds `run` takes at its fastest of seven.
fn fastest(run: impl Fn()) -> f64 {
    (0..7)
        .map(|_| {
            let started = std::time::Instant::now();
            run();
            started.elapsed().as_secs_f64()
        })
        .fold(f64::INFINITY, f64::min)
}

#[test]
fn numbers_quoted_from_a_long_question_cost_no_more_than_from_a_short_one() {
    // Each number of the answer is looked up in the question's numbers, not compared with each.
    let text = "1 ".repeat(20_000);
    let time = |question: &str| {
        fastest(|| {
            trace(&text, question, &[("r1".to_string(), 3.0)]).unwrap();
        })
    };
    let (short, long) = (time("2"), time(&"2 ".repeat(1_900)));
    assert!(long < short * 4.0, "{short} s, then {long} s");
}

#[test]
fn many_equal_values_cost_time_linear_in_the_answer() {
    let time = |n: usize| {
        let computed: Vec<(String, f64)> = (0..n).map(|i| (format!("r1.v[{i}]"), 0.0)).collect();
        let text = "0 ".repeat(n);
        fastest(|| {
            trace(&text, "", &computed).unwrap();
        })
    };
    let (small, large) = (time(2_000), time(8_000));
    assert!(large < small * 10.0, "{small} s, then {large} s");
}

#[test]
fn a_constant_of_a_query_is_refused_unless_the_question_states_it() {
    let computed = values(&[("r1.revenue", 99_999.99), ("r2.revenue", 581.41)]);
    let constants = vec!["r1.revenue".to_string()];
    let checked = check_with("Revenue was {{r1.revenue}}.", "", &computed, &constants).unwrap();
    assert!(
        checked.refused[0].reason.contains("constant in the query"),
        "{:?}",
        checked.refused
    );
    let asked = check_with(
        "The target of {{r1.revenue}} is met.",
        "Is the target 99,999.99?",
        &computed,
        &constants,
    )
    .unwrap();
    assert!(asked.passed(), "{:?}", asked.refused);
    // A number it matches is a constant, not backed; and it gives no hint.
    let claims = trace_with("It was 99,999.99 and 581.41.", "", &computed, &constants).unwrap();
    assert!(matches!(claims[0].status, Status::Constant { .. }));
    assert!(matches!(claims[1].status, Status::Backed { .. }));
    let refused = check_with("It was 99,999.99.", "", &computed, &constants).unwrap();
    assert_eq!(refused.refused[0].hint, None);
}
