//! The top-level blocks of a dbt macro file, found as dbt finds them before it parses any of
//! them (dbt-common's `extract_toplevel_blocks`): a scan of the file's tags that skips comments,
//! expressions and strings, and keeps each `{% macro %}`, `{% test %}`, `{% data_test %}` and
//! `{% materialization %}` block with the text between its opening and closing tags. dbt parses
//! each block on its own and reads nothing outside them, so a tag outside every block (a
//! separator line such as `{% ##### %}`) costs nothing, and a block that does not parse costs
//! only its own macro.
//!
//! dbt refuses a file whose blocks sit inside `{% if %}` or nest in one another; here such a file
//! keeps the blocks that can be told apart, as no macro of it is run where it stands.

/// The kinds of block that define a macro.
const BLOCKS: [&str; 4] = ["macro", "materialization", "test", "data_test"];

/// One top-level block: its kind, the name its opening tag gives, and its whole text.
pub(crate) struct Block<'a> {
    pub kind: &'a str,
    pub name: Option<&'a str>,
    pub text: &'a str,
}

/// A tag `{% kind name ... %}`, from its opening brace to the end of its closing one.
struct Tag<'a> {
    kind: &'a str,
    name: Option<&'a str>,
    start: usize,
    end: usize,
}

/// The tags of a text, in order, as dbt's `TagIterator` reads them.
struct Tags<'a> {
    text: &'a str,
    at: usize,
    /// Whether the scan stopped at what never closes (a comment, an expression, a tag or a
    /// string), after which no tag can be told apart.
    stopped: bool,
}

fn is_name_start(byte: u8) -> bool {
    byte.is_ascii_alphabetic() || byte == b'_'
}

fn is_name(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || byte == b'_'
}

impl<'a> Tags<'a> {
    fn new(text: &'a str) -> Self {
        Tags {
            text,
            at: 0,
            stopped: false,
        }
    }

    fn bytes(&self) -> &'a [u8] {
        self.text.as_bytes()
    }

    /// The name that starts at `from`, if one does.
    fn name_at(&self, from: usize) -> Option<(&'a str, usize)> {
        let bytes = self.bytes();
        if !bytes.get(from).copied().is_some_and(is_name_start) {
            return None;
        }
        let end = bytes[from..]
            .iter()
            .position(|b| !is_name(*b))
            .map_or(bytes.len(), |n| from + n);
        Some((&self.text[from..end], end))
    }

    fn skip_space(&self, mut from: usize) -> usize {
        let bytes = self.bytes();
        while bytes.get(from).is_some_and(u8::is_ascii_whitespace) {
            from += 1;
        }
        from
    }

    /// The end of the string whose opening quote is at `from`, past its closing quote.
    fn string_end(&self, from: usize) -> Option<usize> {
        let bytes = self.bytes();
        let quote = bytes[from];
        let mut at = from + 1;
        while at < bytes.len() {
            match bytes[at] {
                b'\\' => at += 2,
                b if b == quote => return Some(at + 1),
                _ => at += 1,
            }
        }
        None
    }

    /// The end of `closer` from `from` on, past any string before it.
    fn close(&self, mut from: usize, closer: &[u8]) -> Option<usize> {
        let bytes = self.bytes();
        while from < bytes.len() {
            match bytes[from] {
                b'\'' | b'"' => from = self.string_end(from)?,
                _ if bytes[from..].starts_with(closer) => return Some(from + closer.len()),
                _ => from += 1,
            }
        }
        None
    }

    /// The end of a statement tag whose name ends at `from`: past its `%}`, and the whitespace
    /// after a `-%}`, with any string before it skipped.
    fn tag_end(&self, from: usize) -> Option<usize> {
        let end = self.close(from, b"%}")?;
        let trimmed = end >= 3 && self.bytes()[end - 3] == b'-';
        Some(if trimmed { self.skip_space(end) } else { end })
    }

    /// The end of a `{% raw %}` block that starts at `from`, past its `{% endraw %}`.
    fn raw_end(&self, from: usize) -> Option<usize> {
        let mut at = self.tag_end(from)?;
        loop {
            let open = at + self.text[at..].find("{%")?;
            let mut name = open + 2;
            if self.bytes().get(name) == Some(&b'-') {
                name += 1;
            }
            match self.name_at(self.skip_space(name)) {
                Some(("endraw", end)) => return self.tag_end(end),
                _ => at = open + 2,
            }
        }
    }
}

impl<'a> Iterator for Tags<'a> {
    type Item = Tag<'a>;

    fn next(&mut self) -> Option<Tag<'a>> {
        while !self.stopped {
            let bytes = self.bytes();
            let Some(open) = self.text[self.at..].find('{').map(|n| self.at + n) else {
                self.at = bytes.len();
                return None;
            };
            let found = match bytes.get(open + 1) {
                Some(b'#') => self.text[open + 2..].find("#}").map(|n| open + 2 + n + 2),
                Some(b'{') => self.close(open + 2, b"}}"),
                Some(b'%') => {
                    let mut name = open + 2;
                    if bytes.get(name) == Some(&b'-') {
                        name += 1;
                    }
                    // A tag with no name after its brace (`{% ##### %}`) is not one dbt reads:
                    // the scan goes on from the next brace.
                    let Some((kind, after)) = self.name_at(self.skip_space(name)) else {
                        self.at = open + 2;
                        continue;
                    };
                    let spaced = self.skip_space(after);
                    let block_name = (spaced > after).then(|| self.name_at(spaced)).flatten();
                    let end = if kind == "raw" {
                        self.raw_end(after)
                    } else {
                        self.tag_end(block_name.map_or(after, |(_, end)| end))
                    };
                    let Some(end) = end else {
                        self.stopped = true;
                        return None;
                    };
                    self.at = end;
                    return Some(Tag {
                        kind,
                        name: block_name.map(|(name, _)| name),
                        start: open,
                        end,
                    });
                }
                _ => {
                    self.at = open + 1;
                    continue;
                }
            };
            match found {
                Some(end) => self.at = end,
                None => self.stopped = true,
            }
        }
        None
    }
}

/// The top-level blocks of `text` that define macros, in order, and the names of the macros its
/// `{% macro %}` tags declare, whether or not their blocks are whole.
pub(crate) fn blocks(text: &str) -> (Vec<Block<'_>>, Vec<&str>) {
    let mut tags = Tags::new(text);
    let mut found = Vec::new();
    let mut declared = Vec::new();
    let mut open: Option<Tag<'_>> = None;
    for tag in tags.by_ref() {
        if tag.kind == "macro" {
            declared.extend(tag.name);
        }
        if BLOCKS.contains(&tag.kind) {
            // A block opened inside another, which dbt refuses, ends the one it is in.
            open = Some(tag);
        } else if let Some(current) = open.take_if(|current| {
            tag.kind
                .strip_prefix("end")
                .is_some_and(|kind| kind == current.kind)
        }) {
            found.push(Block {
                kind: current.kind,
                name: current.name,
                text: &text[current.start..tag.end],
            });
        }
    }
    if tags.stopped {
        // What follows a tag that never closes cannot be read, but the macros it names were meant.
        declared.extend(declared_after(&text[tags.at..]));
    }
    (found, declared)
}

/// The names `{% macro name` gives anywhere in `text`, read without the rest of its syntax.
fn declared_after(text: &str) -> Vec<&str> {
    let tags = Tags::new(text);
    let mut names = Vec::new();
    let mut at = 0;
    while let Some(open) = text[at..].find("{%").map(|n| at + n) {
        let mut from = open + 2;
        if text.as_bytes().get(from) == Some(&b'-') {
            from += 1;
        }
        if let Some(("macro", after)) = tags.name_at(tags.skip_space(from)) {
            let spaced = tags.skip_space(after);
            if spaced > after {
                names.extend(tags.name_at(spaced).map(|(name, _)| name));
            }
        }
        at = open + 2;
    }
    names
}

#[cfg(test)]
mod tests {
    use super::blocks;

    fn kinds_and_names(text: &str) -> (Vec<(String, String)>, Vec<String>) {
        let (found, declared) = blocks(text);
        (
            found
                .iter()
                .map(|b| (b.kind.to_string(), b.name.unwrap_or("").to_string()))
                .collect(),
            declared.iter().map(|n| (*n).to_string()).collect(),
        )
    }

    #[test]
    fn a_tag_outside_every_block_is_not_read() {
        let text =
            "{% macro a() %}A{% endmacro %}\n{% ##### %}\n{%- macro b(x='%}') -%}B{%- endmacro -%}";
        let (found, declared) = blocks(text);
        assert_eq!(found.len(), 2);
        assert_eq!(found[0].text, "{% macro a() %}A{% endmacro %}");
        assert_eq!(found[1].text, "{%- macro b(x='%}') -%}B{%- endmacro -%}");
        assert_eq!(declared, ["a", "b"]);
    }

    #[test]
    fn comments_expressions_and_raw_blocks_hide_the_tags_in_them() {
        let text = "{# {% macro hidden() %}{% endmacro %} #}{{ '{% macro no() %}' }}\
            {% raw %}{% macro raw() %}{% endmacro %}{% endraw %}{% test t(model) %}x{% endtest %}";
        assert_eq!(
            kinds_and_names(text),
            (vec![("test".into(), "t".into())], Vec::new())
        );
    }

    #[test]
    fn a_block_opened_inside_another_ends_it() {
        let text = "{% macro outer() %}{% macro inner() %}I{% endmacro %}{% endmacro %}";
        assert_eq!(
            kinds_and_names(text),
            (
                vec![("macro".into(), "inner".into())],
                vec!["outer".into(), "inner".into()]
            )
        );
    }

    #[test]
    fn what_follows_a_tag_that_never_closes_is_only_named() {
        let text = "{% macro a() %}A{% endmacro %}{{ 'open }}{% macro b() %}B{% endmacro %}";
        assert_eq!(
            kinds_and_names(text),
            (
                vec![("macro".into(), "a".into())],
                vec!["a".into(), "b".into()]
            )
        );
    }

    #[test]
    fn a_text_of_braces_alone_is_read_in_one_pass() {
        let text = "{".repeat(200_000) + &"{%".repeat(100_000);
        let started = std::time::Instant::now();
        let (found, _) = blocks(&text);
        assert!(found.is_empty());
        assert!(started.elapsed().as_secs() < 2);
    }
}
