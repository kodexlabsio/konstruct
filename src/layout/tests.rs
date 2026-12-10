use super::*;

fn plain() -> Style {
    Style::default()
}

fn rows(values: &[&[&str]]) -> Vec<Vec<Cell>> {
    values
        .iter()
        .map(|row| row.iter().map(|v| Cell::Str((*v).to_owned())).collect())
        .collect()
}

fn options<'a>(right: &'a [i64], headers: Option<&'a [String]>) -> TableOptions<'a> {
    TableOptions {
        indent: 2,
        gap: 2,
        right,
        flex: None,
        cap: Some(48),
        headers,
        drop: &[],
    }
}

#[test]
fn widths_count_wide_characters_twice_and_marks_not_at_all() {
    assert_eq!(width_of("abc"), 3);
    assert_eq!(width_of("日本"), 4);
    assert_eq!(width_of("e\u{301}"), 1);
    assert_eq!(width_of("\u{200b}x"), 1);
    // An ASCII string is as long as it is, controls and all.
    assert_eq!(width_of("a\tb"), 3);
    assert_eq!(char_width('\t'), 0);
}

#[test]
fn a_lone_surrogate_is_one_column_and_is_cut_whole() {
    let escaped = "a\u{D7FF}\u{F0081}b";
    assert_eq!(width_of(escaped), 3);
    assert_eq!(cut(escaped, 2), "a\u{D7FF}\u{F0081}");
    assert_eq!(cut(escaped, 1), "a");
}

#[test]
fn cutting_an_ascii_string_by_a_negative_width_slices_as_python_does() {
    assert_eq!(cut("abcdef", -2), "abcd");
    assert_eq!(cut("abc", 10), "abc");
    assert_eq!(cut("abc", -9), "");
}

#[test]
fn control_and_formatting_characters_become_spaces() {
    assert_eq!(printable("a\x1b[31mb\nc\u{202e}d"), "a [31mb c d");
    assert_eq!(printable("tab\there"), "tab here");
    assert_eq!(printable("é\u{a0}x"), "é\u{a0}x");
}

#[test]
fn a_plain_table_aligns_columns_and_right_aligns_numbers() {
    let found = table(
        &plain(),
        &rows(&[&["customers", "7"], &["stg_orders", "13"]]),
        &options(&[1], None),
    );
    let shown: Vec<String> = found.iter().map(Text::plain).collect();
    assert_eq!(shown, ["  customers    7", "  stg_orders  13"]);
}

#[test]
fn a_table_on_a_terminal_cuts_the_flexible_column() {
    let style = Style {
        colour: false,
        unicode: true,
        width: Some(20),
    };
    let found = table(
        &style,
        &rows(&[&["a", &"y".repeat(60)]]),
        &options(&[], None),
    );
    assert_eq!(found[0].plain(), format!("  a  {}…", "y".repeat(14)));
}

#[test]
fn a_paragraph_wraps_with_a_hanging_indent() {
    let style = Style {
        colour: false,
        unicode: false,
        width: Some(30),
    };
    let found = paragraph(
        &style,
        Err(("one two three four five six seven eight", "")),
        2,
        Some(4),
    );
    let shown: Vec<String> = found.iter().map(Text::plain).collect();
    assert_eq!(shown, ["  one two three four five six", "    seven eight"]);
}

#[test]
fn sql_marks_keywords_functions_and_literals_only() {
    let found = sql("SELECT count(x), 'a', 1, NULL FROM t WHERE date > 2");
    let roles: Vec<(&str, &str)> = found
        .parts
        .iter()
        .map(|run| (run.value.as_str(), &*run.role))
        .filter(|(_, role)| !role.is_empty())
        .collect();
    assert_eq!(
        roles,
        [
            ("SELECT", "keyword"),
            ("'a'", "literal"),
            ("1", "literal"),
            ("NULL", "literal"),
            ("FROM", "keyword"),
            ("WHERE", "keyword"),
            ("2", "literal")
        ]
    );
}

#[test]
fn a_role_that_is_not_in_the_palette_is_refused_only_when_painting() {
    let coloured = Style {
        colour: true,
        unicode: false,
        width: None,
    };
    assert_eq!(
        coloured.paint("x", "error+strong").unwrap(),
        "\x1b[31;1mx\x1b[0m"
    );
    assert_eq!(
        coloured.paint("x", "nope"),
        Err(UnknownRole("nope".to_owned()))
    );
    assert_eq!(plain().paint("x", "nope").unwrap(), "x");
}
