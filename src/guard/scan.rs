//! The numbers written in a text: each with the value it states, the precision it is written to,
//! its unit, and whether it is a number at all or a date, a year, a time, an ordinal, a list
//! marker, an identifier or a version, which name a thing rather than state a quantity.
//!
//! The text is read as NFKC first, character by character, with the characters that show nothing
//! (zero-width spaces, joiners, direction marks) left out, so a fullwidth or superscript digit is
//! the digit it is and a number split by an invisible character is one number. A numeral that is
//! no ASCII digit once normalised (Arabic-Indic, Devanagari, Roman, a vulgar fraction) is a
//! quantity the guard cannot read, and so refuses. Positions and the text of each token are those
//! of the text as written.
//!
//! What states no quantity is narrow on purpose: an ISO date (`2026-03-01`, `2026-03`), a time
//! (`10:30`, `9am`), a year from 1900 to 2100 only after a word that names a time (`in 2026`,
//! `since 2024`, `March 2026`, `the end of 2025`, `between 2024 and 2025`), an ordinal to the 31st,
//! a list marker of one or two digits at the start of a line, and a few names (`Q1`, `H2`,
//! `FY2026`, `r3`, `v1.2.3`, and a word with one digit such as `orders_v2`). Anything else with
//! digits is a quantity, and so is a number written in English words from eleven up.

use unicode_normalization::UnicodeNormalization;

/// The character that stands in a scanned text for a reference Konstruct renders, so the text on
/// either side of it is scanned as it reads and nothing written beside it joins a number.
pub const PLACEHOLDER: char = '\u{FFFC}';

/// What a numeral that is no ASCII digit after NFKC is read as: a quantity the guard cannot read.
const NUMERAL: char = '\u{E000}';

/// How a number is written.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Kind {
    /// A plain amount or count, perhaps with a currency or a k, m or bn suffix.
    Plain,
    /// A percentage (`12.5%`, `12.5 percent`); the value is in percent.
    Percent,
    /// Percentage points (`3 pp`); the value is in points.
    Points,
    /// A multiple (`2.5x`).
    Multiple,
}

impl Kind {
    pub fn as_str(self) -> &'static str {
        match self {
            Kind::Plain => "number",
            Kind::Percent => "percent",
            Kind::Points => "points",
            Kind::Multiple => "multiple",
        }
    }
}

/// Why a token that looks like a number states no quantity.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Excluded {
    Date,
    Year,
    Time,
    Ordinal,
    ListMarker,
    Identifier,
    Version,
}

impl Excluded {
    pub fn as_str(self) -> &'static str {
        match self {
            Excluded::Date => "date",
            Excluded::Year => "year",
            Excluded::Time => "time",
            Excluded::Ordinal => "ordinal",
            Excluded::ListMarker => "list marker",
            Excluded::Identifier => "identifier",
            Excluded::Version => "version",
        }
    }
}

/// A number as written in a text.
#[derive(Clone, Debug, PartialEq)]
pub struct Token {
    /// Where it starts and ends, in characters of the text.
    pub start: usize,
    pub end: usize,
    pub text: String,
    /// The value it states, with its suffix applied (`1.2m` is 1 200 000) and its sign; not a
    /// number for a quantity the guard cannot read (a numeral of another script, a number in
    /// words, digits glued into a word).
    pub value: f64,
    /// Half the step of its last written digit, in the units of `value`: what any value that
    /// rounds to it may differ by (`1.2m` admits 1 150 000 to 1 250 000).
    pub half_step: f64,
    pub kind: Kind,
    /// The currency written with it: a symbol or an ISO code.
    pub currency: Option<String>,
    /// Why it is not a quantity, or None when it is one.
    pub excluded: Option<Excluded>,
}

const MONTHS: [&str; 24] = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
    "jan",
    "feb",
    "mar",
    "apr",
    "jun",
    "jul",
    "aug",
    "sep",
    "sept",
    "oct",
    "nov",
    "dec",
];

/// The words after which a four-digit number from 1900 to 2100 is a year. Words that also come
/// before a count (`of`, `to`, `by`, `and`) are not among them: `a total of 2050 orders`.
const TIME_WORDS: [&str; 19] = [
    "in", "since", "during", "until", "till", "before", "after", "year", "years", "fiscal", "fy",
    "calendar", "early", "late", "mid", "q1", "q2", "q3", "q4",
];

/// The words before `of` that make the number after it a year: `the end of 2025`.
const PERIOD_WORDS: [&str; 12] = [
    "end",
    "start",
    "beginning",
    "middle",
    "close",
    "half",
    "quarter",
    "rest",
    "spring",
    "summer",
    "autumn",
    "winter",
];

/// What joins two years of a range: `2024 and 2025`, `2023 to 2025`, `2024-2025`.
const YEAR_JOINS: [&str; 10] = [
    "-", "\u{2013}", "/", ",", "to", "and", "or", "through", "until", "till",
];

/// Numbers in English words a reader takes as a quantity. One to ten are left to the prose, where
/// they count things the answer names (`two regions`); a plural (`thousands of`) states none.
const NUMBER_WORDS: [&str; 22] = [
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
    "hundred",
    "thousand",
    "million",
    "billion",
    "trillion",
];

const CURRENCY_SYMBOLS: [char; 7] = ['$', '£', '€', '¥', '₹', '₩', '₽'];
pub const CURRENCY_CODES: [&str; 16] = [
    "USD", "GBP", "EUR", "AUD", "CAD", "NZD", "JPY", "CHF", "CNY", "INR", "SEK", "NOK", "DKK",
    "SGD", "HKD", "ZAR",
];

/// Whether `c` shows nothing: format characters (zero-width spaces and joiners, direction marks,
/// the soft hyphen, invisible operators, tags) and variation selectors.
pub fn invisible(c: char) -> bool {
    matches!(
        c,
        '\u{00AD}'
            | '\u{034F}'
            | '\u{061C}'
            | '\u{115F}'
            | '\u{1160}'
            | '\u{180B}'..='\u{180F}'
            | '\u{200B}'..='\u{200F}'
            | '\u{202A}'..='\u{202E}'
            | '\u{2060}'..='\u{206F}'
            | '\u{3164}'
            | '\u{FE00}'..='\u{FE0F}'
            | '\u{FEFF}'
            | '\u{FFA0}'
            | '\u{FFF9}'..='\u{FFFB}'
            | '\u{1BCA0}'..='\u{1BCA3}'
            | '\u{1D173}'..='\u{1D17A}'
            | '\u{E0000}'..='\u{E0FFF}'
    )
}

/// Whether `c` is a dash or a minus sign of any script.
pub fn dash(c: char) -> bool {
    matches!(
        c,
        '-' | '\u{058A}' | '\u{05BE}' | '\u{1400}' | '\u{1806}' | '\u{2010}'
            ..='\u{2015}'
                | '\u{2212}'
                | '\u{2E17}'
                | '\u{2E1A}'
                | '\u{2E3A}'
                | '\u{2E3B}'
                | '\u{2E40}'
                | '\u{2E5D}'
                | '\u{301C}'
                | '\u{3030}'
                | '\u{30A0}'
                | '\u{FE31}'
                | '\u{FE32}'
                | '\u{FE58}'
                | '\u{FE63}'
                | '\u{FF0D}'
    )
}

/// `text` as NFKC, character by character, without the characters that show nothing, and for
/// each character read the index of the character of `text` it came from (one more entry, for
/// the end). A numeral that is no ASCII digit after NFKC becomes [`NUMERAL`].
fn normalise(text: &[char]) -> (Vec<char>, Vec<usize>) {
    let mut chars = Vec::with_capacity(text.len());
    let mut origin = Vec::with_capacity(text.len() + 1);
    for (i, &c) in text.iter().enumerate() {
        if c.is_ascii() || c == PLACEHOLDER {
            chars.push(c);
            origin.push(i);
            continue;
        }
        if invisible(c) {
            continue;
        }
        let normal: String = std::iter::once(c).nfkc().collect();
        let numeral = c.is_numeric()
            || normal
                .chars()
                .any(|d| d.is_numeric() && !d.is_ascii_digit());
        if numeral && !normal.chars().all(|d| d.is_ascii_digit()) {
            chars.push(NUMERAL);
            origin.push(i);
            continue;
        }
        for d in normal.chars().filter(|d| !invisible(*d)) {
            chars.push(d);
            origin.push(i);
        }
    }
    origin.push(text.len());
    (chars, origin)
}

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

/// The word that ends just before `end` (skipping spaces, commas and full stops), lower case, and
/// where it starts.
fn word_before(chars: &[char], end: usize) -> (String, usize) {
    let mut at = end;
    while at > 0 && matches!(chars[at - 1], ' ' | '\t' | ',' | '.' | '\u{a0}') {
        at -= 1;
    }
    let stop = at;
    while at > 0 && (chars[at - 1].is_alphanumeric() || chars[at - 1] == '\'') {
        at -= 1;
    }
    (
        chars[at..stop].iter().collect::<String>().to_lowercase(),
        at,
    )
}

fn is_month(word: &str) -> bool {
    MONTHS.contains(&word)
}

/// Whether `at` begins a line, but for spaces and markdown heading marks before it.
fn starts_line(chars: &[char], at: usize) -> bool {
    let mut i = at;
    while i > 0 {
        match chars[i - 1] {
            '\n' => return true,
            ' ' | '\t' | '#' => i -= 1,
            _ => return false,
        }
    }
    true
}

/// The text from `start` matches `word` case-insensitively and is not followed by a letter.
fn followed_by(chars: &[char], start: usize, word: &str) -> Option<usize> {
    let mut at = start;
    for expected in word.chars() {
        let c = *chars.get(at)?;
        if c.to_ascii_lowercase() != expected {
            return None;
        }
        at += 1;
    }
    if chars.get(at).is_some_and(|c| c.is_alphabetic()) {
        return None;
    }
    Some(at)
}

/// Skips spaces (one or more) from `at`.
fn spaces(chars: &[char], mut at: usize) -> usize {
    while at < chars.len() && matches!(chars[at], ' ' | '\u{a0}') {
        at += 1;
    }
    at
}

/// A run of exactly `count` ASCII digits at `at`, not followed by another, as a number.
fn exact_digits(chars: &[char], at: usize, count: usize) -> Option<u32> {
    let run: String = chars.get(at..at + count)?.iter().collect();
    if !run.chars().all(|c| c.is_ascii_digit())
        || chars.get(at + count).is_some_and(char::is_ascii_digit)
    {
        return None;
    }
    run.parse().ok()
}

struct Digits {
    end: usize,
    integer: String,
    fraction: String,
    grouped: bool,
    /// More than one decimal point: `1.2.3`, `1.234.567`.
    dotted: bool,
}

/// The digits of a number from `start`: groups of three after commas, and one decimal point.
fn digits(chars: &[char], start: usize) -> Digits {
    let mut at = start;
    let mut integer = String::new();
    while at < chars.len() && chars[at].is_ascii_digit() {
        integer.push(chars[at]);
        at += 1;
    }
    let mut grouped = false;
    // 1,234,567: a comma followed by exactly three digits continues the number.
    while !integer.is_empty()
        && chars.get(at) == Some(&',')
        && (1..=3).all(|k| chars.get(at + k).is_some_and(char::is_ascii_digit))
        && !chars.get(at + 4).is_some_and(char::is_ascii_digit)
    {
        integer.extend(&chars[at + 1..at + 4]);
        at += 4;
        grouped = true;
    }
    let mut fraction = String::new();
    let mut dotted = false;
    if chars.get(at) == Some(&'.') && chars.get(at + 1).is_some_and(char::is_ascii_digit) {
        at += 1;
        while at < chars.len() && chars[at].is_ascii_digit() {
            fraction.push(chars[at]);
            at += 1;
        }
        while chars.get(at) == Some(&'.') && chars.get(at + 1).is_some_and(char::is_ascii_digit) {
            dotted = true;
            at += 1;
            while at < chars.len() && chars[at].is_ascii_digit() {
                at += 1;
            }
        }
    }
    Digits {
        end: at,
        integer,
        fraction,
        grouped,
        dotted,
    }
}

impl Digits {
    fn whole(&self) -> bool {
        self.fraction.is_empty() && !self.grouped && !self.dotted
    }

    fn magnitude(&self) -> f64 {
        let integer = if self.integer.is_empty() {
            "0"
        } else {
            &self.integer
        };
        let fraction = if self.fraction.is_empty() {
            "0"
        } else {
            &self.fraction
        };
        format!("{integer}.{fraction}").parse().unwrap_or(f64::NAN)
    }
}

/// What letters written straight after the digits make of the number: a scale, a kind, an
/// exponent; and where they end. Letters that are no suffix leave the number a quantity, at the
/// value its digits state.
struct Suffix {
    scale: f64,
    kind: Kind,
    end: usize,
    letters: String,
}

fn suffix(chars: &[char], at: usize) -> Suffix {
    if chars.get(at) == Some(&'%') {
        return Suffix {
            scale: 1.0,
            kind: Kind::Percent,
            end: at + 1,
            letters: String::new(),
        };
    }
    // 5.81e2, 1e-3.
    if matches!(chars.get(at), Some('e' | 'E')) {
        let mut i = at + 1;
        let negative = chars.get(i) == Some(&'-');
        if matches!(chars.get(i), Some('-' | '+')) {
            i += 1;
        }
        let start = i;
        while chars.get(i).is_some_and(char::is_ascii_digit) {
            i += 1;
        }
        if i > start && !chars.get(i).is_some_and(|c| c.is_alphabetic()) {
            let exponent: i32 = chars[start..i]
                .iter()
                .collect::<String>()
                .parse()
                .unwrap_or(400);
            return Suffix {
                scale: 10f64.powi(if negative { -exponent } else { exponent }),
                kind: Kind::Plain,
                end: i,
                letters: "e".to_string(),
            };
        }
    }
    let mut end = at;
    while end < chars.len() && chars[end].is_alphabetic() {
        end += 1;
    }
    let letters: String = chars[at..end].iter().collect::<String>().to_lowercase();
    let (scale, kind) = match letters.as_str() {
        "k" => (1e3, Kind::Plain),
        "m" | "mn" | "mm" => (1e6, Kind::Plain),
        "b" | "bn" => (1e9, Kind::Plain),
        "t" | "tn" => (1e12, Kind::Plain),
        "x" => (1.0, Kind::Multiple),
        "pp" => (1.0, Kind::Points),
        "bp" | "bps" => (0.01, Kind::Points),
        "pct" => (1.0, Kind::Percent),
        _ => (1.0, Kind::Plain),
    };
    Suffix {
        scale,
        kind,
        end,
        letters,
    }
}

/// A word after the number that scales it or names its unit: `million`, `percent`,
/// `percentage points`, `basis points`, or a currency code.
fn unit_word(chars: &[char], at: usize) -> Option<(f64, Option<Kind>, usize, Option<String>)> {
    let start = spaces(chars, at);
    if start == at {
        return None;
    }
    let scales: [(&str, f64); 6] = [
        ("hundred", 1e2),
        ("thousand", 1e3),
        ("million", 1e6),
        ("billion", 1e9),
        ("trillion", 1e12),
        ("bn", 1e9),
    ];
    for (word, scale) in scales {
        if let Some(end) = followed_by(chars, start, word) {
            return Some((scale, None, end, None));
        }
    }
    for word in ["percentage points", "percentage point", "pp"] {
        if let Some(end) = followed_by(chars, start, word) {
            return Some((1.0, Some(Kind::Points), end, None));
        }
    }
    for word in ["basis points", "basis point", "bps", "bp"] {
        if let Some(end) = followed_by(chars, start, word) {
            return Some((0.01, Some(Kind::Points), end, None));
        }
    }
    for word in ["percent", "per cent"] {
        if let Some(end) = followed_by(chars, start, word) {
            return Some((1.0, Some(Kind::Percent), end, None));
        }
    }
    for code in CURRENCY_CODES {
        let end = start + 3;
        if end <= chars.len()
            && chars[start..end].iter().collect::<String>() == code
            && !chars.get(end).is_some_and(|c| c.is_alphanumeric())
        {
            return Some((1.0, None, end, Some(code.to_string())));
        }
    }
    None
}

/// Every number written in `text`, in order.
pub fn scan(text: &str) -> Vec<Token> {
    let original: Vec<char> = text.chars().collect();
    let (chars, origin) = normalise(&original);
    let mut found: Vec<Token> = Vec::new();
    let mut at = 0;
    let n = chars.len();
    while at < n {
        let c = chars[at];
        if c == NUMERAL {
            let start = at;
            while at < n && (chars[at] == NUMERAL || chars[at].is_ascii_digit()) {
                at += 1;
            }
            found.push(unreadable(&chars, start, at));
            continue;
        }
        if c.is_alphabetic() || c == '_' {
            at = word(&chars, at, &mut found);
            continue;
        }
        let starts_fraction = c == '.'
            && chars.get(at + 1).is_some_and(char::is_ascii_digit)
            && !(at > 0 && is_word(chars[at - 1]));
        if !c.is_ascii_digit() && !starts_fraction {
            at += 1;
            continue;
        }
        at = number(&chars, at, &mut found);
    }
    for token in &mut found {
        let (start, end) = (token.start, token.end);
        token.start = origin[start];
        token.end = if end > start {
            origin[end - 1] + 1
        } else {
            origin[start]
        };
        token.text = original[token.start..token.end].iter().collect();
    }
    found
}

fn excluded(chars: &[char], start: usize, end: usize, why: Excluded) -> Token {
    Token {
        start,
        end,
        text: chars[start..end].iter().collect(),
        value: 0.0,
        half_step: 0.0,
        kind: Kind::Plain,
        currency: None,
        excluded: Some(why),
    }
}

/// A quantity whose value the guard does not read.
fn unreadable(chars: &[char], start: usize, end: usize) -> Token {
    Token {
        value: f64::NAN,
        excluded: None,
        ..excluded(chars, start, end, Excluded::Identifier)
    }
}

/// Reads the word that starts at `start` with a letter: a name, a number in words, or digits
/// written into a word, which are a quantity but for the names a reader takes as names.
fn word(chars: &[char], start: usize, found: &mut Vec<Token>) -> usize {
    let n = chars.len();
    let mut at = start;
    let mut count = 0;
    while at < n && is_word(chars[at]) {
        count += usize::from(chars[at].is_ascii_digit());
        at += 1;
    }
    // v1.2.3 and USD581.41 continue through points between digits.
    while count > 0
        && chars.get(at) == Some(&'.')
        && chars.get(at + 1).is_some_and(char::is_ascii_digit)
    {
        at += 1;
        while at < n && is_word(chars[at]) {
            count += usize::from(chars[at].is_ascii_digit());
            at += 1;
        }
    }
    let text: String = chars[start..at].iter().collect();
    let lower = text.to_lowercase();
    if count == 0 {
        if NUMBER_WORDS.contains(&lower.as_str()) {
            found.push(unreadable(chars, start, at));
        }
        return at;
    }
    if let Some(why) = name(&lower) {
        found.push(excluded(chars, start, at, why));
        return at;
    }
    // A currency code or an x written before the digits: USD581.41, x3.
    let letters = text.chars().take_while(|c| c.is_alphabetic()).count();
    let prefix = &text[..text
        .char_indices()
        .nth(letters)
        .map_or(text.len(), |(i, _)| i)];
    let first = start + letters;
    let code = CURRENCY_CODES.contains(&prefix.to_uppercase().as_str());
    if (code || prefix.eq_ignore_ascii_case("x"))
        && chars.get(first).is_some_and(char::is_ascii_digit)
    {
        let read = digits(chars, first);
        let mut token = unreadable(chars, start, at);
        if read.end == at && !read.dotted {
            token.value = read.magnitude();
            token.half_step = 10f64.powi(-(read.fraction.len() as i32)) / 2.0;
        }
        if code {
            token.currency = Some(prefix.to_uppercase());
        } else {
            token.kind = Kind::Multiple;
        }
        found.push(token);
        return at;
    }
    if count >= 2 || text.contains('.') {
        found.push(unreadable(chars, start, at));
    } else {
        found.push(excluded(chars, start, at, Excluded::Identifier));
    }
    at
}

/// Why a word with digits in it names a thing: a quarter, a half, a fiscal year, a result, a
/// version.
fn name(lower: &str) -> Option<Excluded> {
    let bytes = lower.as_bytes();
    let digits_from = |i: usize| bytes.len() > i && bytes[i..].iter().all(u8::is_ascii_digit);
    match bytes {
        [b'q', b'1'..=b'4'] | [b'h', b'1' | b'2'] => Some(Excluded::Identifier),
        [b'r', ..] if digits_from(1) && bytes.len() <= 3 && bytes[1] != b'0' => {
            Some(Excluded::Identifier)
        }
        [b'f' | b'c', b'y', ..] if digits_from(2) && matches!(bytes.len(), 4 | 6) => {
            Some(Excluded::Identifier)
        }
        [b'v', ..]
            if bytes.len() > 1
                && lower[1..]
                    .split('.')
                    .all(|part| !part.is_empty() && part.bytes().all(|b| b.is_ascii_digit())) =>
        {
            Some(Excluded::Version)
        }
        _ => None,
    }
}

/// Reads the number whose first digit (or decimal point) is at `first`, pushes it and returns
/// where scanning continues.
fn number(chars: &[char], first: usize, found: &mut Vec<Token>) -> usize {
    let read = digits(chars, first);
    let mut end = read.end;
    let next = chars.get(end).copied();
    let after_next = chars.get(end + 1).copied();
    if read.whole()
        && read.integer.len() == 4
        && let Some(stop) = iso_date(chars, end)
    {
        found.push(excluded(chars, first, stop, Excluded::Date));
        return stop;
    }
    if read.whole()
        && read.integer.len() <= 2
        && next == Some(':')
        && let Some(stop) = clock(chars, &read, end)
    {
        found.push(excluded(chars, first, stop, Excluded::Time));
        return stop;
    }
    if read.dotted {
        // 1.234.567 or 2.0.1: no number a reader can tell the value of.
        found.push(unreadable(chars, first, end));
        return end;
    }
    // 1. or 12) at the start of a line numbers a list.
    if read.whole()
        && read.integer.len() <= 2
        && matches!(next, Some('.' | ')'))
        && matches!(after_next, Some(' ' | '\t') | None)
        && starts_line(chars, first)
    {
        found.push(excluded(chars, first, end + 1, Excluded::ListMarker));
        return end + 1;
    }
    let found_suffix = suffix(chars, end);
    let (mut scale, mut kind) = (found_suffix.scale, found_suffix.kind);
    let letters = found_suffix.letters.as_str();
    if !letters.is_empty() && letters != "e" {
        let whole: Option<u32> = if read.whole() {
            read.integer.parse().ok()
        } else {
            None
        };
        let ordinal = whole.is_some_and(|v| (1..=31).contains(&v) && letters == ordinal_suffix(v));
        let hour = whole.is_some_and(|v| (1..=12).contains(&v)) && matches!(letters, "am" | "pm");
        let decade = letters == "s"
            && read.integer.len() == 4
            && whole.is_some_and(|v| (1900..=2100).contains(&v));
        let why = if ordinal {
            Some(Excluded::Ordinal)
        } else if hour {
            Some(Excluded::Time)
        } else if decade {
            Some(Excluded::Year)
        } else {
            None
        };
        if let Some(why) = why {
            found.push(excluded(chars, first, found_suffix.end, why));
            return found_suffix.end;
        }
    }
    end = found_suffix.end;
    let bare = letters.is_empty() && kind == Kind::Plain && scale == 1.0;
    if bare && read.whole() {
        let after = spaces(chars, end);
        if read
            .integer
            .parse::<u32>()
            .is_ok_and(|v| (1..=12).contains(&v))
        {
            for meridiem in ["am", "pm", "a.m.", "p.m."] {
                if let Some(stop) = followed_by(chars, after, meridiem) {
                    found.push(excluded(chars, first, stop, Excluded::Time));
                    return stop;
                }
            }
        }
    }
    let mut currency = None;
    if bare {
        if let Some((s, k, stop, code)) = unit_word(chars, end) {
            scale = s;
            if let Some(k) = k {
                kind = k;
            }
            currency = code;
            end = stop;
            // £1.2 million GBP is rare; a code after a scale word is read too.
            if currency.is_none()
                && let Some((1.0, None, stop, code @ Some(_))) = unit_word(chars, end)
            {
                currency = code;
                end = stop;
            }
        }
    } else if kind == Kind::Plain
        && let Some((1.0, None, stop, code @ Some(_))) = unit_word(chars, end)
    {
        currency = code;
        end = stop;
    }
    // A sign, a currency symbol or code written before the number.
    let mut start = first;
    let mut negative = false;
    if start > 0 && CURRENCY_SYMBOLS.contains(&chars[start - 1]) {
        currency = Some(chars[start - 1].to_string());
        start -= 1;
    } else if start >= 4
        && chars[start - 1] == ' '
        && CURRENCY_CODES.contains(
            &chars[start - 4..start - 1]
                .iter()
                .collect::<String>()
                .as_str(),
        )
        && !(start >= 5 && chars[start - 5].is_alphanumeric())
    {
        currency = Some(chars[start - 4..start - 1].iter().collect());
        start -= 4;
    }
    if start > 0
        && matches!(chars[start - 1], '-' | '\u{2212}' | '+')
        && (start == 1 || !is_word(chars[start - 2]))
    {
        negative = chars[start - 1] != '+';
        start -= 1;
    }
    let magnitude = read.magnitude();
    let step = 10f64.powi(-(read.fraction.len() as i32));
    let value = if negative { -magnitude } else { magnitude } * scale;
    let mut token = Token {
        start,
        end,
        text: chars[start..end].iter().collect(),
        value,
        half_step: step * scale / 2.0,
        kind,
        currency,
        excluded: None,
    };
    if letters.is_empty() && read.whole() {
        token.excluded = year(chars, &token, &read, first, found.last());
    }
    found.push(token);
    end
}

/// The suffix an ordinal of `value` is written with.
fn ordinal_suffix(value: u32) -> &'static str {
    match (value % 10, value % 100) {
        (_, 11..=13) => "th",
        (1, _) => "st",
        (2, _) => "nd",
        (3, _) => "rd",
        _ => "th",
    }
}

/// Where an ISO date that a four-digit year at `end`'s left begins ends: `-MM` with a month from
/// 01 to 12, then perhaps `-DD` with a day from 01 to 31 and a time (`T10:30:00`).
fn iso_date(chars: &[char], end: usize) -> Option<usize> {
    if chars.get(end) != Some(&'-') {
        return None;
    }
    let month = exact_digits(chars, end + 1, 2)?;
    if !(1..=12).contains(&month) {
        return None;
    }
    let mut stop = end + 3;
    if chars.get(stop) == Some(&'-') && chars.get(stop + 1).is_some_and(char::is_ascii_digit) {
        let day = exact_digits(chars, stop + 1, 2)?;
        if !(1..=31).contains(&day) {
            return None;
        }
        stop += 3;
        if chars.get(stop) == Some(&'T') && chars.get(stop + 1).is_some_and(char::is_ascii_digit) {
            stop += 1;
            while stop < chars.len()
                && (chars[stop].is_ascii_digit() || matches!(chars[stop], ':' | '.' | 'Z'))
            {
                stop += 1;
            }
        }
    }
    if chars.get(stop).is_some_and(|c| c.is_alphanumeric())
        || (chars.get(stop) == Some(&'-') && chars.get(stop + 1).is_some_and(char::is_ascii_digit))
    {
        return None;
    }
    Some(stop)
}

/// Where a time of day starting with the hour `read` ends: `HH:MM`, perhaps `:SS`, perhaps am or
/// pm, with an hour to 23 (12 with am or pm) and minutes and seconds to 59.
fn clock(chars: &[char], read: &Digits, end: usize) -> Option<usize> {
    let hour: u32 = read.integer.parse().ok()?;
    let minutes = exact_digits(chars, end + 1, 2)?;
    if hour > 23 || minutes > 59 {
        return None;
    }
    let mut stop = end + 3;
    if chars.get(stop) == Some(&':') {
        let seconds = exact_digits(chars, stop + 1, 2)?;
        if seconds > 59 {
            return None;
        }
        stop += 3;
    }
    if chars
        .get(stop)
        .is_some_and(|c| c.is_alphanumeric() || *c == ':')
    {
        return None;
    }
    let after = spaces(chars, stop);
    for meridiem in ["am", "pm", "a.m.", "p.m."] {
        if let Some(e) = followed_by(chars, after, meridiem) {
            return (1..=12).contains(&hour).then_some(e);
        }
    }
    Some(stop)
}

/// Whether a plain whole number names a year: four digits from 1900 to 2100 after a word that
/// names a time, in a range of years, or after `from` or `between` before one.
fn year(
    chars: &[char],
    token: &Token,
    read: &Digits,
    first: usize,
    previous: Option<&Token>,
) -> Option<Excluded> {
    if token.kind != Kind::Plain
        || token.currency.is_some()
        || token.value < 0.0
        || token.end != read.end
        || read.integer.len() != 4
        || !(1900.0..=2100.0).contains(&token.value)
    {
        return None;
    }
    // 2025's: a year's.
    if chars.get(token.end) == Some(&'\'') && chars.get(token.end + 1) == Some(&'s') {
        return Some(Excluded::Year);
    }
    let (before, at) = word_before(chars, first);
    if is_month(&before) || TIME_WORDS.contains(&before.as_str()) {
        return Some(Excluded::Year);
    }
    if before == "of" && PERIOD_WORDS.contains(&word_before(chars, at).0.as_str()) {
        return Some(Excluded::Year);
    }
    if let Some(previous) = previous
        && previous.excluded == Some(Excluded::Year)
        && previous.end <= first
    {
        let between: String = chars[previous.end..first].iter().collect();
        if YEAR_JOINS.contains(&between.trim().to_lowercase().as_str()) {
            return Some(Excluded::Year);
        }
    }
    if matches!(before.as_str(), "from" | "between") && ranges_to_a_year(chars, token.end) {
        return Some(Excluded::Year);
    }
    None
}

/// Whether a joining word and another year from 1900 to 2100 follow `at`: `2023 to 2025`.
fn ranges_to_a_year(chars: &[char], at: usize) -> bool {
    let start = spaces(chars, at);
    let mut stop = start;
    while stop < chars.len() && (chars[stop].is_alphabetic() || dash(chars[stop])) {
        stop += 1;
    }
    let join: String = chars[start..stop].iter().collect::<String>().to_lowercase();
    if !YEAR_JOINS.contains(&join.as_str()) {
        return false;
    }
    let next = spaces(chars, stop);
    exact_digits(chars, next, 4).is_some_and(|v| (1900..=2100).contains(&v))
        && !chars
            .get(next + 4)
            .is_some_and(|c| is_word(*c) || *c == '.')
}
