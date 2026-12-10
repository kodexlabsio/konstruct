//! Secrets taken out of a text: keys, tokens, private keys, passwords in URLs and in assignments.

use std::sync::LazyLock;

use regex::{Captures, Regex};

/// What a secret is replaced with.
pub const REDACTED: &str = "[REDACTED]";

/// The longest text read; a longer one is cut there first.
pub const MAX_TEXT: usize = 64 * 1024 * 1024;

/// One pattern, its alternatives each a kind of secret. A group named `keep1` to `keep4` is
/// written back and the rest of the match replaced, so an assignment keeps its name and a URL its
/// user. None only if the patterns do not compile, which the tests rule out.
static SECRETS: LazyLock<Option<Regex>> = LazyLock::new(|| {
    let patterns = [
        // A private key block, ended or not.
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[A-Za-z0-9+/=\s]*(?:-----END [A-Z0-9 ]*PRIVATE KEY-----)?",
        r"\bsk-ant-[A-Za-z0-9_\-]{8,}",
        r"\bsk-[A-Za-z0-9_\-]{20,}",
        r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
        r"\bgh[pousr]_[A-Za-z0-9]{20,}",
        r"\bgithub_pat_[A-Za-z0-9_]{20,}",
        r"\bglpat-[A-Za-z0-9_\-]{20,}",
        r"\bxox[abprs]-[A-Za-z0-9\-]{10,}",
        r"\bAIza[0-9A-Za-z_\-]{35}",
        r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}",
        r"(?P<keep1>(?i:bearer)\s+)[A-Za-z0-9._~+/\-]{16,}=*",
        // Basic credentials, which are only encoded: after the header's name, as "basic" is a word.
        r#"(?P<keep4>(?i:authorization)["']?\s*[:=]\s*["']?(?i:basic)\s+)[A-Za-z0-9+/]{8,}=*"#,
        // The password of a URL: scheme://user:password@host.
        r"(?P<keep2>\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s:/@]+:)[^\s@/]+@",
        // An assignment to a name that says it is secret: password = ..., "api_key": "...". The
        // word may sit inside a longer name: a password anywhere in it (PGPASSWORD, DB_PASSWORD),
        // the others as one of its parts (AWS_SECRET_ACCESS_KEY, GITHUB_TOKEN), so that a name such
        // as secretary_count or token_count is not one.
        concat!(
            r#"(?P<keep3>(?i:\b(?:[A-Za-z0-9_]*(?:password|passwd)[A-Za-z0-9_]*"#,
            r"|(?:[A-Za-z0-9]+_)*(?:secret|access_key|api_key|apikey|private_key|credentials?)",
            r"(?:_[A-Za-z0-9]+)*|(?:[A-Za-z0-9]+_)*(?:pwd|token))\b)",
            // A quote may be escaped, as in JSON text; the value ends before a backslash, so an
            // escaped quote after it is left whole.
            r#"(?:\\?["'])?\s*[:=]\s*(?:\\?["'])?)[^\s"',;}\\]{4,}"#,
        ),
    ];
    Regex::new(&patterns.join("|")).ok()
});

/// `text` with every secret it holds replaced by [`REDACTED`], and how many were; an error, never
/// the text unredacted, if the patterns could not be compiled.
pub fn redact(text: &str) -> Result<(String, usize), String> {
    let Some(secrets) = SECRETS.as_ref() else {
        return Err("the secret patterns could not be compiled".into());
    };
    let text = if text.len() > MAX_TEXT {
        let mut end = MAX_TEXT;
        while end > 0 && !text.is_char_boundary(end) {
            end -= 1;
        }
        text.get(..end).unwrap_or_default()
    } else {
        text
    };
    let mut count = 0usize;
    let out = secrets.replace_all(text, |captures: &Captures<'_>| {
        count += 1;
        let keep = ["keep1", "keep2", "keep3", "keep4"]
            .iter()
            .find_map(|name| captures.name(name))
            .map_or("", |m| m.as_str());
        let whole = captures.get(0).map_or("", |m| m.as_str());
        // A URL's password ends at the @, which stays.
        let tail = if whole.ends_with('@') && keep.contains("://") {
            "@"
        } else {
            ""
        };
        format!("{keep}{REDACTED}{tail}")
    });
    Ok((out.into_owned(), count))
}
