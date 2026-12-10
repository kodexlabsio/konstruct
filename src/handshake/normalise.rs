//! Identifiers as both sides must write them before they are hashed: the same customer is the same
//! bytes whichever system the row came from.
//!
//! Two parties only intersect on what they write alike, so each normaliser is conservative and a
//! rule that merges distinct people (a Gmail address read without its dots, say) is an opt-in the
//! offer records and the other side must follow.

use super::Error;

/// How an identifier is normalised; [`Normaliser::spec`] is the text that names it in an offer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Normaliser {
    /// Used as it is, apart from refusing an empty one.
    Exact,
    /// Trimmed, white space collapsed to one space, lower case.
    Text,
    /// An email address: [`Normaliser::Text`] rules, one `@`, and optionally without a `+tag` and
    /// without dots in the local part (with `googlemail.com` read as `gmail.com`).
    Email { plus: bool, dots: bool },
    /// A phone number as E.164 digits, with the country code a number written nationally gets.
    Phone { country: Option<String> },
}

const MAX_ID_BYTES: usize = 512;

impl Normaliser {
    /// The normaliser a spec names: `exact`, `text`, `email`, `email+plus`, `email+dots`,
    /// `email+plus+dots`, `phone` or `phone:44`.
    ///
    /// # Errors
    ///
    /// [`Error::Input`] for a spec that names none.
    pub fn parse(spec: &str) -> Result<Self, Error> {
        let bad = || {
            Error::Input(format!(
                "unknown normaliser {spec:?} (expected exact, text, email, email+plus, email+dots, \
                 email+plus+dots, phone or phone:<country code>)"
            ))
        };
        let (head, rest) = match spec.split_once(['+', ':']) {
            Some((head, _)) => (head, &spec[head.len()..]),
            None => (spec, ""),
        };
        match head {
            "exact" | "text" if rest.is_empty() => Ok(if head == "exact" {
                Normaliser::Exact
            } else {
                Normaliser::Text
            }),
            "email" => {
                let (mut plus, mut dots) = (false, false);
                for part in rest.split('+').skip(1) {
                    match part {
                        "plus" if !plus => plus = true,
                        "dots" if !dots => dots = true,
                        _ => return Err(bad()),
                    }
                }
                if !rest.is_empty() && !rest.starts_with('+') {
                    return Err(bad());
                }
                Ok(Normaliser::Email { plus, dots })
            }
            "phone" => match rest.strip_prefix(':') {
                None if rest.is_empty() => Ok(Normaliser::Phone { country: None }),
                Some(code)
                    if (1..=3).contains(&code.len())
                        && code.bytes().all(|b| b.is_ascii_digit())
                        && !code.starts_with('0') =>
                {
                    Ok(Normaliser::Phone {
                        country: Some(code.to_owned()),
                    })
                }
                _ => Err(bad()),
            },
            _ => Err(bad()),
        }
    }

    /// The spec that [`Normaliser::parse`] reads back to this normaliser.
    pub fn spec(&self) -> String {
        match self {
            Normaliser::Exact => "exact".into(),
            Normaliser::Text => "text".into(),
            Normaliser::Email { plus, dots } => format!(
                "email{}{}",
                if *plus { "+plus" } else { "" },
                if *dots { "+dots" } else { "" }
            ),
            Normaliser::Phone { country: None } => "phone".into(),
            Normaliser::Phone { country: Some(c) } => format!("phone:{c}"),
        }
    }

    /// The identifier as it is hashed, or `None` for one that is empty or not of this kind (an
    /// email without an `@`, a phone number that is not one), which is left out of the set.
    pub fn apply(&self, raw: &str) -> Option<String> {
        let out = match self {
            Normaliser::Exact => {
                if raw.trim().is_empty() {
                    return None;
                }
                raw.to_owned()
            }
            Normaliser::Text => text(raw),
            Normaliser::Email { plus, dots } => email(raw, *plus, *dots)?,
            Normaliser::Phone { country } => phone(raw, country.as_deref())?,
        };
        (!out.is_empty() && out.len() <= MAX_ID_BYTES).then_some(out)
    }
}

/// Characters that show nothing and so are not part of what an identifier says.
fn invisible(c: char) -> bool {
    matches!(c, '\u{200b}'..='\u{200d}' | '\u{2060}' | '\u{feff}')
}

fn text(raw: &str) -> String {
    let cleaned: String = raw.chars().filter(|&c| !invisible(c)).collect();
    cleaned
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase()
}

fn email(raw: &str, plus: bool, dots: bool) -> Option<String> {
    let whole = text(raw);
    if whole.contains(' ') || whole.matches('@').count() != 1 {
        return None;
    }
    let (local, domain) = whole.split_once('@')?;
    if local.is_empty() || !domain.contains('.') || domain.starts_with('.') || domain.ends_with('.')
    {
        return None;
    }
    let mut local = local.to_owned();
    if plus && let Some(at) = local.find('+') {
        local.truncate(at);
    }
    if dots {
        local.retain(|c| c != '.');
    }
    if local.is_empty() {
        return None;
    }
    let domain = if dots && domain == "googlemail.com" {
        "gmail.com"
    } else {
        domain
    };
    Some(format!("{local}@{domain}"))
}

fn phone(raw: &str, country: Option<&str>) -> Option<String> {
    let raw = raw.trim();
    let international = raw.starts_with('+');
    let body = if international { &raw[1..] } else { raw };
    let mut digits = String::with_capacity(body.len());
    for c in body.chars() {
        match c {
            '0'..='9' => digits.push(c),
            ' ' | '-' | '.' | '(' | ')' | '/' | '\u{a0}' => {}
            _ => return None,
        }
    }
    let international_digits = if international {
        digits
    } else if let Some(rest) = digits.strip_prefix("00") {
        rest.to_owned()
    } else {
        let national = digits.strip_prefix('0').unwrap_or(&digits);
        format!("{}{national}", country?)
    };
    let ok =
        (8..=15).contains(&international_digits.len()) && !international_digits.starts_with('0');
    ok.then(|| format!("+{international_digits}"))
}

/// A wording with its case, spacing and last full stop made alike, so two sides that wrote the
/// same sentence differently still agree.
fn wording(text: &str) -> String {
    let lower = text.to_lowercase();
    let joined = lower.split_whitespace().collect::<Vec<_>>().join(" ");
    joined.trim_end_matches('.').to_string()
}

/// The definitions a side states, each as the SHA-256 of its normalised wording, by name. A fact
/// with several wordings (a metric's filters) is the sorted wordings joined with `and`; a fact with
/// no wording is left out.
///
/// Only equality can be learned from a digest, though a short wording (a currency code) can be
/// guessed from it.
pub fn definition_digests(
    facts: &[(String, Vec<String>)],
) -> std::collections::BTreeMap<String, String> {
    let mut out = std::collections::BTreeMap::new();
    for (name, texts) in facts {
        let mut parts: Vec<String> = texts.iter().map(|t| wording(t)).collect();
        parts.sort();
        let joined = parts.join(" and ");
        if joined.is_empty() {
            continue;
        }
        let digest =
            super::sha256_hex(format!("konstruct-handshake-v1/{name}\0{joined}").as_bytes());
        out.insert(name.clone(), digest);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn n(spec: &str) -> Normaliser {
        Normaliser::parse(spec).unwrap()
    }

    #[test]
    fn specs_round_trip() {
        for spec in [
            "exact",
            "text",
            "email",
            "email+plus",
            "email+dots",
            "email+plus+dots",
            "phone",
            "phone:44",
        ] {
            assert_eq!(n(spec).spec(), spec);
        }
        assert_eq!(n("email+dots+plus").spec(), "email+plus+dots");
    }

    #[test]
    fn unknown_specs_are_refused() {
        for spec in [
            "",
            "Email",
            "email+x",
            "email+plus+plus",
            "email:plus",
            "phone:",
            "phone:0",
            "phone:1234",
            "phone+44",
            "text+plus",
            "exact:1",
        ] {
            assert!(Normaliser::parse(spec).is_err(), "{spec:?}");
        }
    }

    #[test]
    fn text_folds_case_white_space_and_invisible_characters() {
        let text = n("text");
        assert_eq!(
            text.apply("  Ada\t  LOVELACE \n"),
            Some("ada lovelace".into())
        );
        assert_eq!(text.apply("Ad\u{200b}a"), Some("ada".into()));
        assert_eq!(text.apply("   "), None);
    }

    #[test]
    fn exact_keeps_case_and_refuses_only_the_empty() {
        assert_eq!(n("exact").apply("AbC-1"), Some("AbC-1".into()));
        assert_eq!(n("exact").apply(" "), None);
    }

    #[test]
    fn email_folds_case_and_keeps_dots_and_tags_by_default() {
        let email = n("email");
        assert_eq!(
            email.apply(" Ada.Lovelace+News@Example.COM "),
            Some("ada.lovelace+news@example.com".into())
        );
    }

    #[test]
    fn email_rules_are_opt_in() {
        assert_eq!(
            n("email+plus").apply("ada+news@example.com"),
            Some("ada@example.com".into())
        );
        assert_eq!(
            n("email+dots").apply("a.d.a@example.com"),
            Some("ada@example.com".into())
        );
        assert_eq!(
            n("email+plus+dots").apply("A.da+x@googlemail.com"),
            Some("ada@gmail.com".into())
        );
        assert_eq!(n("email+plus").apply("+x@example.com"), None);
    }

    #[test]
    fn email_refuses_what_is_not_an_address() {
        let email = n("email");
        for bad in [
            "",
            "ada",
            "ada@",
            "@example.com",
            "a@b@example.com",
            "ada@example",
            "ada lovelace@example.com",
            "ada@.com",
            "ada@example.",
        ] {
            assert_eq!(email.apply(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn phone_reads_international_and_national_numbers() {
        let none = n("phone");
        assert_eq!(none.apply("+44 7911 123456"), Some("+447911123456".into()));
        assert_eq!(
            none.apply("0044 (7911) 123-456"),
            Some("+447911123456".into())
        );
        assert_eq!(
            none.apply("07911 123456"),
            None,
            "a national number needs a country code"
        );
        let uk = n("phone:44");
        assert_eq!(uk.apply("07911 123456"), Some("+447911123456".into()));
        assert_eq!(uk.apply("+1 (415) 555-0132"), Some("+14155550132".into()));
    }

    #[test]
    fn phone_refuses_letters_and_lengths_that_are_not_e164() {
        let uk = n("phone:44");
        for bad in [
            "call me",
            "+44 7911 x123",
            "+0123456789",
            "+123",
            "+1234567890123456",
            "",
        ] {
            assert_eq!(uk.apply(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn an_identifier_past_the_cap_is_left_out() {
        assert_eq!(n("exact").apply(&"a".repeat(MAX_ID_BYTES + 1)), None);
        assert!(n("exact").apply(&"a".repeat(MAX_ID_BYTES)).is_some());
    }

    #[test]
    fn definitions_agree_across_case_spacing_and_a_last_full_stop() {
        let a = definition_digests(&[("metric.definition".into(), vec!["Total  Paid.".into()])]);
        let b = definition_digests(&[("metric.definition".into(), vec!["total paid".into()])]);
        assert_eq!(a, b);
        assert_eq!(a.len(), 1);
        let c = definition_digests(&[("metric.definition".into(), vec!["total refunded".into()])]);
        assert_ne!(a, c);
    }

    #[test]
    fn a_definition_without_words_is_left_out_and_filters_are_in_any_order() {
        let none = definition_digests(&[
            ("metric.unit".into(), vec![]),
            ("x".into(), vec!["  ".into()]),
        ]);
        assert!(none.is_empty());
        let one = definition_digests(&[("metric.filters".into(), vec!["B".into(), "a".into()])]);
        let two = definition_digests(&[("metric.filters".into(), vec!["a".into(), "b".into()])]);
        assert_eq!(one, two);
    }
}
