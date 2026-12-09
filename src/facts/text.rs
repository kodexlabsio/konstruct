//! The plain-text rules of a world's facts: ids and digests of text, the evidence a fact keeps,
//! and the words of a name.

use std::collections::BTreeSet;
use std::sync::LazyLock;

use regex::Regex;
use sha2::{Digest, Sha256};

/// The longest condition on a metric's rows a world holds in full, in characters; a longer one is
/// held by its clause and the digest of its text.
pub const MAX_CONDITION: usize = 2000;

/// The hexadecimal SHA-256 of `bytes`.
pub fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut hex = String::with_capacity(64);
    for byte in digest {
        hex.push(char::from(b"0123456789abcdef"[usize::from(byte >> 4)]));
        hex.push(char::from(b"0123456789abcdef"[usize::from(byte & 15)]));
    }
    hex
}

/// The id a world holds a condition under: the first 20 digits of the SHA-256 of its text (in
/// generalized UTF-8, as Python writes a string with lone surrogates).
pub fn condition_id(text: &[u8]) -> String {
    let mut id = sha256_hex(text);
    id.truncate(20);
    id
}

/// How many characters `text` (generalized UTF-8) holds.
fn characters(text: &[u8]) -> usize {
    text.iter().filter(|&&b| b & 0xC0 != 0x80).count()
}

/// Whether `text` (generalized UTF-8) is longer than a world holds in full.
pub fn is_long(text: &[u8]) -> bool {
    characters(text) > MAX_CONDITION
}

/// `text` (`WHERE: ...`, in generalized UTF-8), or, past [`MAX_CONDITION`] characters, its clause
/// and the digest of what follows it: `WHERE: <digest_name>('<32 digits>')`. None when it is
/// short enough to hold in full.
pub fn bounded(text: &[u8], digest_name: &str) -> Option<Vec<u8>> {
    if !is_long(text) {
        return None;
    }
    let (label, body) = match text.windows(2).position(|w| w == b": ") {
        Some(at) => (&text[..at], &text[at + 2..]),
        None => (text, &text[text.len()..]),
    };
    let mut digest = sha256_hex(body);
    digest.truncate(32);
    let mut bounded = label.to_vec();
    bounded.extend_from_slice(format!(": {digest_name}('{digest}')").as_bytes());
    Some(bounded)
}

/// What Python's `\s` matches: Unicode white space and the separators U+001C to U+001F.
const SPACE: &str = r"[\s\x1c-\x1f]";

const FILE: &str =
    r"[\w./\\-]+\.(?:ya?ml|sql|json|lkml|py|tmdl|bim|ttl|owl|rdf|csv|md|toml)(?::\d+)?";

/// Where a piece of evidence was found (`term in definitions.yml`, `(models/schema.yml:12)`), in
/// text made by [`plain`], where every character is one byte and `\w` and `\b` are Python's.
static IN_FILE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!(r"{SPACE}+in{SPACE}+{FILE}\b|{SPACE}*\({FILE}\)")).expect("a valid pattern")
});

/// The count of lineage edges `konstruct verify` confirmed, which a model added on the way changes.
static EDGES: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^konstruct verify: \d+ of \d+ lineage edges? confirmed\z")
        .expect("a valid pattern")
});

/// The characters Python's `\w` matches beyond ASCII: letters and numbers (`str.isalnum`), not the
/// marks and symbols that Unicode's `Alphabetic` property adds, as Rust's `is_alphanumeric` does.
static WORD: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[\p{L}\p{N}]$").expect("a valid pattern"));

/// The decimal digits Python's `\d` matches beyond ASCII.
static DIGIT: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\p{Nd}$").expect("a valid pattern"));

/// Whether `character` is one `\w` matches in Python's patterns on text.
fn is_word(character: char) -> bool {
    if character.is_ascii() {
        character.is_ascii_alphanumeric() || character == '_'
    } else {
        WORD.is_match(character.encode_utf8(&mut [0; 4]))
    }
}

/// `item` with each character one byte that stands for its class in Python's patterns: ASCII as it
/// is, white space as a space, a digit as `0`, any other word character as `z` (no extension is
/// spelled with it), and anything else as U+0001. Each character's offset in `item` is in the
/// second.
fn plain(item: &str) -> (String, Vec<usize>) {
    let mut proxy = String::with_capacity(item.len());
    let mut offsets = Vec::with_capacity(item.len() + 1);
    for (offset, character) in item.char_indices() {
        offsets.push(offset);
        proxy.push(if character.is_ascii() {
            character
        } else if character.is_whitespace() {
            ' '
        } else if DIGIT.is_match(character.encode_utf8(&mut [0; 4])) {
            '0'
        } else if is_word(character) {
            'z'
        } else {
            '\u{1}'
        });
    }
    offsets.push(item.len());
    (proxy, offsets)
}

/// Evidence without the file and line it was found in: None for the count of lineage edges
/// `konstruct verify` confirmed, which a model added on the way changes, and which the metric's
/// confidence already says.
pub fn evidence(item: &str) -> Option<String> {
    // Python's `$` also matches before a final line break.
    if EDGES.is_match(item.strip_suffix('\n').unwrap_or(item)) {
        return None;
    }
    let (proxy, offsets) = plain(item);
    let mut kept = String::with_capacity(item.len());
    let mut from = 0;
    for found in IN_FILE.find_iter(&proxy) {
        kept.push_str(&item[offsets[from]..offsets[found.start()]]);
        from = found.end();
    }
    kept.push_str(&item[offsets[from]..]);
    Some(kept)
}

/// Whether `expression` is a column and nothing more (`orders.amount`, `"a"."b"`), which passes
/// that column on.
pub fn is_bare(expression: &str) -> bool {
    // Python's `$` also matches before a final line break.
    let expression = expression.strip_suffix('\n').unwrap_or(expression);
    expression.split('.').all(|part| {
        !part.is_empty()
            && part
                .chars()
                .all(|c| is_word(c) || matches!(c, '$' | '`' | '"' | '[' | ']'))
    })
}

/// The words of a name that tell it from another: those of more than two letters that are not
/// `and`, `the` or `by`, in lower case.
pub fn words(name: &str) -> BTreeSet<String> {
    name.to_lowercase()
        .split(|c: char| !is_word(c))
        .filter(|w| w.chars().count() > 2 && !matches!(*w, "and" | "the" | "by"))
        .map(str::to_owned)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_condition_has_the_id_its_text_always_had() {
        // sha256(b"WHERE: x > 1")[:20], as hashlib gives it.
        assert_eq!(condition_id(b""), "e3b0c44298fc1c149afb");
        assert_eq!(condition_id(b"WHERE: x > 1").len(), 20);
    }

    #[test]
    fn a_long_condition_is_held_by_its_clause_and_the_digest_of_its_text() {
        let long = format!("WHERE: {}", "x".repeat(MAX_CONDITION));
        let held = bounded(long.as_bytes(), "DIGEST").expect("past the bound");
        let text = String::from_utf8(held).unwrap();
        assert!(text.starts_with("WHERE: DIGEST('") && text.ends_with("')"));
        assert_eq!(text.len(), "WHERE: DIGEST('')".len() + 32);
        let exact = format!("WHERE: {}", "x".repeat(MAX_CONDITION - 7));
        assert_eq!(bounded(exact.as_bytes(), "DIGEST"), None);
    }

    #[test]
    fn evidence_keeps_its_kind_and_loses_its_file() {
        assert_eq!(evidence("term in definitions.yml").unwrap(), "term");
        assert_eq!(evidence("key (models/schema.yml:12)").unwrap(), "key");
        assert_eq!(
            evidence("tested in tests/a_b.sql, again").unwrap(),
            "tested, again"
        );
        assert_eq!(
            evidence("konstruct verify: 3 of 4 lineage edges confirmed"),
            None
        );
        assert_eq!(
            evidence("konstruct verify: 1 of 1 lineage edge confirmed\n"),
            None
        );
        assert!(evidence("konstruct verify: 1 of 1 lineage edge confirmed\n\n").is_some());
    }

    #[test]
    fn a_word_is_a_letter_or_a_number_as_python_counts_them() {
        // Letters, numbers of any kind and `_`; not the marks and symbols Unicode calls alphabetic.
        for word in ['a', 'Z', '_', '7', 'é', 'क', '½', '²', '٣', 'Ⅻ'] {
            assert!(is_word(word), "{word:?}");
        }
        for other in [
            'ि', 'ा', '\u{301}', '\u{24b6}', '\u{203f}', '\u{200d}', '-', ' ', '🙂',
        ] {
            assert!(!is_word(other), "{other:?}");
        }
    }

    #[test]
    fn evidence_finds_a_file_by_python_word_characters() {
        // Decomposed accents are marks, so the name ends where Python's `\w` ends it.
        assert_eq!(
            evidence("term in models/kpi\u{301}.yml").unwrap(),
            "term in models/kpi\u{301}.yml"
        );
        assert_eq!(evidence("x in a\u{bd}.sql").unwrap(), "x");
        assert_eq!(evidence("x in ab.sql\u{bd}").unwrap(), "x in ab.sql\u{bd}");
    }

    #[test]
    fn a_bare_expression_is_a_column_and_nothing_more() {
        for bare in ["x", "orders.amount", "\"a\".\"b\"", "[t].[c]", "a$b", "x\n"] {
            assert!(is_bare(bare), "{bare:?}");
        }
        for other in ["", "a..b", ".a", "a.", "a + b", "sum(x)", "a b", "x\n\n"] {
            assert!(!is_bare(other), "{other:?}");
        }
    }

    #[test]
    fn the_words_of_a_name_leave_out_the_short_and_the_common() {
        let found: Vec<_> = words("Net_revenue by the Region and MONTH")
            .into_iter()
            .collect();
        assert_eq!(found, ["month", "net_revenue", "region"]);
    }
}
