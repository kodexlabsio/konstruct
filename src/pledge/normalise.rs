//! The keys a pledged asset is known by, written the same way whichever lender's system the row
//! came from: a vehicle identification number, an invoice's fingerprint, a manufacturer and serial,
//! or an opaque identifier.
//!
//! Two lenders match only on what they write alike, so each rule is strict and says why it refused
//! a value. A key is a kind and its normalised fields; [`key_text`] joins them with the kind's name
//! so that a VIN never matches an equipment serial that happens to be written the same.

use crate::handshake::normalise::Normaliser;

/// What a key is made of. Each kind has a fixed list of fields, named by [`KeyKind::fields`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum KeyKind {
    /// A vehicle identification number.
    Vin,
    /// An invoice: its debtor, number, amount and issue date together.
    Invoice,
    /// An invoice by its debtor and number alone.
    InvoiceNumber,
    /// An invoice by its debtor, amount and issue date, which still matches an invoice that was
    /// numbered again.
    InvoiceAmount,
    /// A piece of equipment: its manufacturer and serial number.
    Equipment,
    /// An opaque identifier, matched with its case and white space normalised.
    Generic,
}

/// The kinds of asset a schedule holds, which decide the keys a row is read for.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum AssetKind {
    Vehicle,
    Invoice,
    Equipment,
    Other,
}

impl AssetKind {
    pub const ALL: [AssetKind; 4] = [
        AssetKind::Vehicle,
        AssetKind::Invoice,
        AssetKind::Equipment,
        AssetKind::Other,
    ];

    /// The kind a schedule's text names, in any case and with surrounding space.
    pub fn parse(text: &str) -> Option<Self> {
        match text.trim().to_ascii_lowercase().as_str() {
            "vehicle" => Some(AssetKind::Vehicle),
            "invoice" => Some(AssetKind::Invoice),
            "equipment" => Some(AssetKind::Equipment),
            "other" => Some(AssetKind::Other),
            _ => None,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            AssetKind::Vehicle => "vehicle",
            AssetKind::Invoice => "invoice",
            AssetKind::Equipment => "equipment",
            AssetKind::Other => "other",
        }
    }
}

impl KeyKind {
    pub const ALL: [KeyKind; 6] = [
        KeyKind::Vin,
        KeyKind::Invoice,
        KeyKind::InvoiceNumber,
        KeyKind::InvoiceAmount,
        KeyKind::Equipment,
        KeyKind::Generic,
    ];

    /// The kind a name gives: `vin`, `invoice`, `invoice-number`, `invoice-amount`, `equipment`
    /// or `generic`.
    pub fn parse(name: &str) -> Option<Self> {
        KeyKind::ALL.into_iter().find(|k| k.name() == name)
    }

    pub fn name(self) -> &'static str {
        match self {
            KeyKind::Vin => "vin",
            KeyKind::Invoice => "invoice",
            KeyKind::InvoiceNumber => "invoice-number",
            KeyKind::InvoiceAmount => "invoice-amount",
            KeyKind::Equipment => "equipment",
            KeyKind::Generic => "generic",
        }
    }

    /// The fields of the key, in the order they are given.
    pub fn fields(self) -> &'static [&'static str] {
        match self {
            KeyKind::Vin => &["vin"],
            KeyKind::Invoice => &["debtor", "number", "amount", "date"],
            KeyKind::InvoiceNumber => &["debtor", "number"],
            KeyKind::InvoiceAmount => &["debtor", "amount", "date"],
            KeyKind::Equipment => &["manufacturer", "serial"],
            KeyKind::Generic => &["id"],
        }
    }

    /// The kind of asset the key belongs to; a generic key belongs to every kind.
    pub fn asset(self) -> Option<AssetKind> {
        match self {
            KeyKind::Vin => Some(AssetKind::Vehicle),
            KeyKind::Invoice | KeyKind::InvoiceNumber | KeyKind::InvoiceAmount => {
                Some(AssetKind::Invoice)
            }
            KeyKind::Equipment => Some(AssetKind::Equipment),
            KeyKind::Generic => None,
        }
    }
}

/// Why a field could not be made into a key.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Problem {
    /// The field is empty.
    Empty(&'static str),
    /// A VIN that is not 17 characters long.
    Length(usize),
    /// A character that is not a letter or a digit.
    Character(&'static str, char),
    /// I, O or Q, which a VIN never holds.
    Forbidden(char),
    /// A North American VIN whose ninth character is not the check digit of the others.
    CheckDigit { expected: char, found: char },
    /// An amount that is not a decimal number.
    Amount,
    /// A date that is not a calendar date written year first.
    Date,
    /// A value longer than a key may be.
    TooLong(&'static str),
}

impl std::fmt::Display for Problem {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Problem::Empty(field) => write!(f, "the {field} is empty"),
            Problem::Length(n) => write!(f, "a VIN is 17 characters, and this one is {n}"),
            // The character is not shown: the reason can reach an agent or a terminal, and it
            // should not carry what the cell held.
            Problem::Character(field, _) => {
                write!(
                    f,
                    "the {field} holds a character that is not a letter or a digit"
                )
            }
            Problem::Forbidden(c) => write!(f, "a VIN never holds the letter {c}"),
            Problem::CheckDigit { expected, found } => write!(
                f,
                "the check digit is {found}, and the other characters give {expected}"
            ),
            Problem::Amount => f.write_str("the amount is not a decimal number"),
            Problem::Date => {
                f.write_str("the date is not a calendar date written year first (2026-03-31)")
            }
            Problem::TooLong(field) => write!(f, "the {field} is longer than 256 characters"),
        }
    }
}

impl Problem {
    /// A short stable name for the kind of problem, for counting.
    pub fn code(&self) -> &'static str {
        match self {
            Problem::Empty(_) => "empty",
            Problem::Length(_) => "length",
            Problem::Character(..) => "character",
            Problem::Forbidden(_) => "forbidden_letter",
            Problem::CheckDigit { .. } => "check_digit",
            Problem::Amount => "amount",
            Problem::Date => "date",
            Problem::TooLong(_) => "too_long",
        }
    }
}

/// A key made from a row's fields, and what was wrong with it that did not stop it being used.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Normalised {
    /// The fields as they are matched, joined by a NUL.
    pub fields: String,
    /// A VIN whose check digit is wrong: reported, and still matched as written, because the same
    /// mistyped VIN on two lenders' schedules is the same claimed vehicle.
    pub warning: Option<Problem>,
}

const MAX_FIELD: usize = 256;

/// The key `fields` make for `kind`, or why they make none. `fields` holds one value per entry of
/// [`KeyKind::fields`].
///
/// # Errors
///
/// The [`Problem`] of the first field that cannot be read.
pub fn normalise(kind: KeyKind, fields: &[&str]) -> Result<Normalised, Problem> {
    debug_assert_eq!(fields.len(), kind.fields().len());
    let mut warning = None;
    let parts: Vec<String> = match kind {
        KeyKind::Vin => {
            let (vin, check) = vin(fields[0])?;
            warning = check;
            vec![vin]
        }
        KeyKind::Invoice => vec![
            compact(fields[0], "debtor")?,
            invoice_number(fields[1])?,
            amount(fields[2])?,
            date(fields[3])?,
        ],
        KeyKind::InvoiceNumber => vec![compact(fields[0], "debtor")?, invoice_number(fields[1])?],
        KeyKind::InvoiceAmount => vec![
            compact(fields[0], "debtor")?,
            amount(fields[1])?,
            date(fields[2])?,
        ],
        KeyKind::Equipment => vec![
            compact(fields[0], "manufacturer")?,
            compact(fields[1], "serial")?,
        ],
        KeyKind::Generic => {
            if fields[0].len() > MAX_FIELD {
                return Err(Problem::TooLong("identifier"));
            }
            vec![
                Normaliser::Text
                    .apply(fields[0])
                    .ok_or(Problem::Empty("identifier"))?,
            ]
        }
    };
    Ok(Normalised {
        fields: parts.join("\0"),
        warning,
    })
}

/// The text a key is hashed from: the pledge's domain, the kind and the fields.
pub fn key_text(kind: KeyKind, fields: &str) -> String {
    format!("pledge-v1\0{}\0{fields}", kind.name())
}

/// The letters and digits of a field, upper case, with every other character dropped: a debtor's
/// identifier, a manufacturer or a serial number, whose punctuation and spacing differ between
/// systems.
fn compact(raw: &str, field: &'static str) -> Result<String, Problem> {
    if raw.len() > MAX_FIELD {
        return Err(Problem::TooLong(field));
    }
    let out: String = raw
        .chars()
        .filter(|c| c.is_alphanumeric())
        .flat_map(char::to_uppercase)
        .collect();
    if out.is_empty() {
        return Err(Problem::Empty(field));
    }
    Ok(out)
}

/// A VIN: 17 letters and digits, upper case, never I, O or Q. A VIN whose first character is 1
/// to 5 (North America) carries a check digit in its ninth place; a wrong one is returned as a
/// warning beside the VIN.
fn vin(raw: &str) -> Result<(String, Option<Problem>), Problem> {
    if raw.len() > MAX_FIELD {
        return Err(Problem::TooLong("VIN"));
    }
    let mut out = String::with_capacity(17);
    for c in raw.chars() {
        if c.is_whitespace() || c == '-' {
            continue;
        }
        if !c.is_ascii_alphanumeric() {
            return Err(Problem::Character("VIN", c));
        }
        out.push(c.to_ascii_uppercase());
    }
    if out.is_empty() {
        return Err(Problem::Empty("VIN"));
    }
    if let Some(c) = out.chars().find(|c| matches!(c, 'I' | 'O' | 'Q')) {
        return Err(Problem::Forbidden(c));
    }
    if out.len() != 17 {
        return Err(Problem::Length(out.chars().count()));
    }
    let warning = match out.as_bytes()[0] {
        b'1'..=b'5' => {
            let expected = check_digit(out.as_bytes());
            let found = out.as_bytes()[8] as char;
            (expected != found).then_some(Problem::CheckDigit { expected, found })
        }
        _ => None,
    };
    Ok((out, warning))
}

/// The check digit of a 17-character VIN of letters (not I, O or Q) and digits, as 49 CFR 565.15
/// defines it: each character's value times its position's weight, summed, modulo 11, with 10
/// written X.
pub fn check_digit(vin: &[u8]) -> char {
    const WEIGHTS: [u32; 17] = [8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2];
    let value = |c: u8| -> u32 {
        match c {
            b'0'..=b'9' => u32::from(c - b'0'),
            b'A'..=b'H' => u32::from(c - b'A') + 1,
            b'J'..=b'N' => u32::from(c - b'J') + 1,
            b'P' => 7,
            b'R' => 9,
            b'S'..=b'Z' => u32::from(c - b'S') + 2,
            _ => 0,
        }
    };
    let sum: u32 = vin
        .iter()
        .zip(WEIGHTS)
        .map(|(&c, weight)| value(c) * weight)
        .sum();
    match sum % 11 {
        10 => 'X',
        n => char::from(b'0' + n as u8),
    }
}

/// An invoice number as runs of letters and of digits, upper case, joined by `-`, with the leading
/// zeros of each run of digits dropped: `INV-000123`, `inv 123` and `INV/0123` are all `INV-123`.
fn invoice_number(raw: &str) -> Result<String, Problem> {
    if raw.len() > MAX_FIELD {
        return Err(Problem::TooLong("invoice number"));
    }
    let mut runs: Vec<String> = Vec::new();
    let mut current = String::new();
    let mut digits = false;
    let close = |current: &mut String, digits: bool, runs: &mut Vec<String>| {
        if current.is_empty() {
            return;
        }
        if digits {
            let trimmed = current.trim_start_matches('0');
            runs.push(if trimmed.is_empty() { "0" } else { trimmed }.to_owned());
        } else {
            runs.push(std::mem::take(current));
        }
        current.clear();
    };
    for c in raw.chars() {
        let is_digit = c.is_ascii_digit();
        if !c.is_alphanumeric() {
            close(&mut current, digits, &mut runs);
            continue;
        }
        if !current.is_empty() && is_digit != digits {
            close(&mut current, digits, &mut runs);
        }
        digits = is_digit;
        current.extend(c.to_uppercase());
    }
    close(&mut current, digits, &mut runs);
    if runs.is_empty() {
        return Err(Problem::Empty("invoice number"));
    }
    Ok(runs.join("-"))
}

/// An amount in minor units (hundredths), rounded half to even: `1,234.5` is `123450`.
/// Thousands may be separated by commas; a sign may lead.
pub fn amount(raw: &str) -> Result<String, Problem> {
    let text = raw.trim();
    if text.is_empty() {
        return Err(Problem::Empty("amount"));
    }
    if text.len() > 64 {
        return Err(Problem::Amount);
    }
    let (negative, body) = match text.as_bytes()[0] {
        b'-' => (true, &text[1..]),
        b'+' => (false, &text[1..]),
        _ => (false, text),
    };
    let (whole, fraction) = body.split_once('.').unwrap_or((body, ""));
    if whole.is_empty() && fraction.is_empty() {
        return Err(Problem::Amount);
    }
    if !fraction.bytes().all(|b| b.is_ascii_digit()) {
        return Err(Problem::Amount);
    }
    // Commas separate groups of three digits, and nothing else.
    let groups: Vec<&str> = whole.split(',').collect();
    let grouped = groups.len() > 1;
    for (i, group) in groups.iter().enumerate() {
        let fits = if !grouped {
            group.bytes().all(|b| b.is_ascii_digit())
        } else if i == 0 {
            (1..=3).contains(&group.len()) && group.bytes().all(|b| b.is_ascii_digit())
        } else {
            group.len() == 3 && group.bytes().all(|b| b.is_ascii_digit())
        };
        if !fits {
            return Err(Problem::Amount);
        }
    }
    let digits: String = groups.concat();
    let mut cents: u128 = 0;
    for b in digits
        .bytes()
        .chain(fraction.bytes().chain(std::iter::repeat(b'0')).take(2))
    {
        cents = cents
            .checked_mul(10)
            .and_then(|c| c.checked_add(u128::from(b - b'0')))
            .ok_or(Problem::Amount)?;
    }
    let rest = fraction.get(2..).unwrap_or("");
    if let Some(first) = rest.bytes().next() {
        let tail_nonzero = rest.bytes().skip(1).any(|b| b != b'0');
        let up = first > b'5' || (first == b'5' && (tail_nonzero || cents % 2 == 1));
        if up {
            cents += 1;
        }
    }
    Ok(if negative && cents != 0 {
        format!("-{cents}")
    } else {
        cents.to_string()
    })
}

/// A calendar date written year first (`2026-03-31`, `2026/3/31`, `2026.03.31`, `20260331`, or
/// any of them followed by a time), as `2026-03-31`. A date written day or month first is refused, since
/// `03/04/2026` means two different days in two countries.
pub fn date(raw: &str) -> Result<String, Problem> {
    let text = raw.trim();
    if text.is_empty() {
        return Err(Problem::Empty("date"));
    }
    let b = text.as_bytes();
    let number = |s: &[u8]| -> Option<u32> {
        (!s.is_empty() && s.iter().all(u8::is_ascii_digit))
            .then(|| s.iter().fold(0u32, |n, &d| n * 10 + u32::from(d - b'0')))
    };
    // A run of one or two digits at `at`, and where it ends.
    let part = |at: usize| -> (Option<u32>, usize) {
        let end = (at..b.len().min(at + 2))
            .take_while(|&i| b[i].is_ascii_digit())
            .last()
            .map_or(at, |i| i + 1);
        (number(&b[at..end]), end)
    };
    let (year, month, day, rest) = if b.len() >= 8 && matches!(b[4], b'-' | b'/' | b'.') {
        let (month, end) = part(5);
        if end >= b.len() || b[end] != b[4] {
            return Err(Problem::Date);
        }
        let (day, end) = part(end + 1);
        (number(&b[..4]), month, day, &b[end..])
    } else if b.len() >= 8 && b[..8].iter().all(u8::is_ascii_digit) {
        (number(&b[..4]), number(&b[4..6]), number(&b[6..8]), &b[8..])
    } else {
        return Err(Problem::Date);
    };
    if !(rest.is_empty() || rest[0] == b' ' || rest[0] == b'T') {
        return Err(Problem::Date);
    }
    let (Some(year), Some(month), Some(day)) = (year, month, day) else {
        return Err(Problem::Date);
    };
    let leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
    let days = match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if leap => 29,
        2 => 28,
        _ => return Err(Problem::Date),
    };
    if !(1000..=9999).contains(&year) || day == 0 || day > days {
        return Err(Problem::Date);
    }
    Ok(format!("{year:04}-{month:02}-{day:02}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A North American VIN with its check digit put in place, from 16 other characters.
    fn with_check(body: &str) -> String {
        let mut bytes = body.as_bytes().to_vec();
        bytes.insert(8, b'0');
        let digit = check_digit(&bytes);
        bytes[8] = digit as u8;
        String::from_utf8(bytes).unwrap()
    }

    #[test]
    fn the_check_digit_is_computed_as_the_regulation_defines() {
        // Seventeen ones: every value is 1, the weights add to 89, and 89 mod 11 is 1.
        assert_eq!(check_digit(b"11111111111111111"), '1');
        // 1 (weight 8) and A (value 1, weight 7) and Z (value 9, weight 2) give 8 + 7 + 18 = 33,
        // 0 mod 11; a B instead of the A (value 2) gives 40, 7 mod 11.
        assert_eq!(check_digit(b"1A00000000000000Z"), '0');
        assert_eq!(check_digit(b"1B00000000000000Z"), '7');
        // A remainder of 10 is written X: 1 (8) + 5 in the eighth place (50) + Z (18) = 76.
        assert_eq!(check_digit(b"1000000500000000Z"), 'X');
    }

    #[test]
    fn a_vin_is_seventeen_letters_and_digits_in_upper_case() {
        let good = with_check("1ZZAB12C2Z000001");
        let lower = format!(" {} ", good.to_lowercase());
        let found = normalise(KeyKind::Vin, &[&lower]).unwrap();
        assert_eq!(found.fields, good);
        assert_eq!(found.warning, None);
        let spaced = format!("{}-{} {}", &good[..3], &good[3..9], &good[9..]);
        assert_eq!(normalise(KeyKind::Vin, &[&spaced]).unwrap().fields, good);
    }

    #[test]
    fn a_vin_with_i_o_or_q_is_refused() {
        for letter in ['I', 'O', 'Q'] {
            let mut vin = with_check("1ZZAB12C2Z000001").into_bytes();
            vin[3] = letter as u8;
            let text = String::from_utf8(vin).unwrap();
            assert_eq!(
                normalise(KeyKind::Vin, &[&text]),
                Err(Problem::Forbidden(letter))
            );
        }
    }

    #[test]
    fn a_vin_of_another_length_or_character_is_refused() {
        assert_eq!(
            normalise(KeyKind::Vin, &["1ZZAB12C2Z00001"]),
            Err(Problem::Length(15))
        );
        assert_eq!(
            normalise(KeyKind::Vin, &["1ZZAB12C2Z0000012"]).map(|n| n.fields.len()),
            Ok(17)
        );
        assert!(matches!(
            normalise(KeyKind::Vin, &["1ZZAB12C2Z00000_1"]),
            Err(Problem::Character("VIN", '_'))
        ));
        // A reason never repeats what the cell held: it can reach an agent or a terminal.
        let reason = Problem::Character("VIN", '\u{202e}').to_string();
        assert!(
            !reason.contains('\u{202e}') && !reason.contains("202e"),
            "{reason}"
        );
        assert_eq!(normalise(KeyKind::Vin, &["  "]), Err(Problem::Empty("VIN")));
    }

    #[test]
    fn a_wrong_check_digit_is_reported_and_the_vin_still_matched() {
        let good = with_check("1ZZAB12C2Z000001");
        let mut bad = good.clone().into_bytes();
        bad[8] = if bad[8] == b'5' { b'6' } else { b'5' };
        let bad = String::from_utf8(bad).unwrap();
        let found = normalise(KeyKind::Vin, &[&bad]).unwrap();
        assert_eq!(found.fields, bad);
        assert!(matches!(found.warning, Some(Problem::CheckDigit { .. })));
        // Outside North America the ninth character is not a check digit.
        let mut foreign = bad.into_bytes();
        foreign[0] = b'W';
        let foreign = String::from_utf8(foreign).unwrap();
        assert_eq!(normalise(KeyKind::Vin, &[&foreign]).unwrap().warning, None);
    }

    #[test]
    fn invoice_numbers_lose_punctuation_case_and_leading_zeros() {
        for raw in ["INV-000123", "inv 123", "INV/0123", "inv123", " INV.00123 "] {
            assert_eq!(invoice_number(raw).unwrap(), "INV-123", "{raw}");
        }
        assert_eq!(invoice_number("2026-0001-07").unwrap(), "2026-1-7");
        assert_eq!(invoice_number("000").unwrap(), "0");
        assert_ne!(
            invoice_number("12-3").unwrap(),
            invoice_number("1-23").unwrap()
        );
        assert_eq!(invoice_number("--"), Err(Problem::Empty("invoice number")));
    }

    #[test]
    fn amounts_are_minor_units_rounded_half_to_even() {
        for (raw, cents) in [
            ("1234.5", "123450"),
            ("1,234.50", "123450"),
            ("1234", "123400"),
            ("0.125", "12"),
            ("0.135", "14"),
            ("0.1251", "13"),
            ("-10.00", "-1000"),
            ("+7.1", "710"),
            (".5", "50"),
            ("-0.00", "0"),
        ] {
            assert_eq!(amount(raw).unwrap(), cents, "{raw}");
        }
        for bad in ["", "1.2.3", "12a", "1,23.00", "1 000", "abc", "1,2345"] {
            assert!(amount(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn dates_are_read_year_first_and_checked_against_the_calendar() {
        for raw in [
            "2026-03-31",
            "2026/03/31",
            "2026/3/31",
            "2026.03.31",
            "20260331",
            "2026-03-31 00:00:00",
            "2026-03-31T12:00",
        ] {
            assert_eq!(date(raw).unwrap(), "2026-03-31", "{raw}");
        }
        assert_eq!(date("2024-02-29").unwrap(), "2024-02-29");
        for bad in [
            "2026-02-29",
            "1900-02-29",
            "31/03/2026",
            "03/31/2026",
            "2026-13-01",
            "2026-04-31",
            "2026-3/31",
            "2026-003-01",
            "2026-03-",
            "2026-1-1x",
            "x",
        ] {
            assert_eq!(date(bad), Err(Problem::Date), "{bad}");
        }
    }

    #[test]
    fn an_invoice_fingerprint_survives_formatting_and_not_a_change_of_substance() {
        let a = normalise(
            KeyKind::Invoice,
            &["DEB-001 23", "INV-000123", "1,500.00", "2026-01-15"],
        )
        .unwrap();
        let b = normalise(
            KeyKind::Invoice,
            &["deb00123", "inv 123", "1500", "2026/01/15 00:00:00"],
        )
        .unwrap();
        assert_eq!(a, b);
        let other = normalise(
            KeyKind::Invoice,
            &["DEB00123", "INV-124", "1500", "2026-01-15"],
        )
        .unwrap();
        assert_ne!(a.fields, other.fields);
        // Numbered again: the fingerprint differs, the debtor, amount and date do not.
        let a2 = normalise(
            KeyKind::InvoiceAmount,
            &["DEB-00123", "1500.00", "2026-01-15"],
        )
        .unwrap();
        let b2 = normalise(KeyKind::InvoiceAmount, &["deb00123", "1,500", "20260115"]).unwrap();
        assert_eq!(a2, b2);
    }

    #[test]
    fn equipment_and_generic_keys_are_compared_as_written_once_normalised() {
        let a = normalise(KeyKind::Equipment, &["Acme Lifts", "SN-0042 7"]).unwrap();
        let b = normalise(KeyKind::Equipment, &["ACME LIFTS", "sn00427"]).unwrap();
        assert_eq!(a, b);
        assert_eq!(a.fields, "ACMELIFTS\0SN00427");
        let g = normalise(KeyKind::Generic, &["  GPU  Serial 9 "]).unwrap();
        assert_eq!(g.fields, "gpu serial 9");
        assert_eq!(
            normalise(KeyKind::Generic, &[" "]),
            Err(Problem::Empty("identifier"))
        );
    }

    #[test]
    fn keys_of_different_kinds_never_share_a_text() {
        assert_ne!(
            key_text(KeyKind::Generic, "abc"),
            key_text(KeyKind::Vin, "abc")
        );
        for kind in KeyKind::ALL {
            assert_eq!(KeyKind::parse(kind.name()), Some(kind));
        }
        assert_eq!(AssetKind::parse(" Vehicle "), Some(AssetKind::Vehicle));
        assert_eq!(AssetKind::parse("car"), None);
    }
}
