//! XML read with the limits a file of unknown origin needs: a size, a count of nodes and a depth,
//! no document type declaration (so no entity is defined, expanded or fetched), and no schema or
//! external resource followed. The readers of Alteryx workflows and Informatica exports
//! (`src/alteryx/`, `src/informatica/`) read every file through [`parse`].

use roxmltree::{Document, Error, NodeId, ParsingOptions};
use std::borrow::Cow;

/// What a document may cost.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    /// The most bytes of text.
    pub bytes: usize,
    /// The most nodes: elements, text and comments together.
    pub nodes: u32,
    /// The deepest an element may nest.
    pub depth: usize,
}

/// The limits of a file: large enough for a repository's whole Informatica export, small enough
/// that a hostile one costs a bounded amount of memory (a node is about forty bytes).
pub const LIMITS: Limits = Limits {
    bytes: 128 * 1024 * 1024,
    nodes: 4_000_000,
    depth: 128,
};

/// The most attributes in one tag.
pub const MAX_ATTRIBUTES: usize = 500;
/// The most namespace declarations in one tag, and the most that are in scope at once.
pub const MAX_TAG_NAMESPACES: usize = 50;
pub const MAX_NAMESPACES: usize = 500;

/// Looks at `text` once, in linear time, before roxmltree reads it, and returns the text to parse.
/// roxmltree's cost is quadratic in the attributes of one element and cubic in nested namespace
/// declarations, so a file that has more of either than anything real has, or that nests deeper
/// than the limit, is refused here, at the cost of one pass over its bytes.
///
/// A document type declaration that only names an external subset (`<!DOCTYPE POWERMART SYSTEM
/// "powrmart.dtd">`, which Informatica's own export writes) is blanked out, never fetched. One
/// with an internal subset (`[...]`, where entities are defined) is refused.
pub fn clean<'a>(text: &'a str, limits: &Limits) -> Result<Cow<'a, str>, String> {
    if text.len() > limits.bytes {
        return Err(format!(
            "the file is larger than {} MiB",
            limits.bytes / (1024 * 1024)
        ));
    }
    let bytes = text.as_bytes();
    let mut at = 0;
    let mut depth = 0usize;
    // The namespace declarations of each open element, and their sum.
    let mut scope: Vec<usize> = Vec::new();
    let mut live = 0usize;
    let mut blank: Option<(usize, usize)> = None;
    let mut root_seen = false;
    while let Some(found) = find(bytes, at, b'<') {
        at = found;
        let rest = &bytes[at..];
        if rest.starts_with(b"<!--") {
            at = skip_to(bytes, at + 4, b"-->");
        } else if rest.starts_with(b"<![CDATA[") {
            at = skip_to(bytes, at + 9, b"]]>");
        } else if rest.starts_with(b"<?") {
            at = skip_to(bytes, at + 2, b"?>");
        } else if rest.starts_with(b"<!DOCTYPE") {
            if root_seen || blank.is_some() {
                return Err(DOCTYPE.into());
            }
            let end = external_doctype(bytes, at + 9).ok_or(DOCTYPE)?;
            blank = Some((at, end));
            at = end;
        } else if rest.starts_with(b"</") {
            if let Some(n) = scope.pop() {
                live -= n;
            }
            depth = depth.saturating_sub(1);
            at = find(bytes, at, b'>').map_or(bytes.len(), |i| i + 1);
        } else if rest.starts_with(b"<!") {
            at += 2;
        } else {
            root_seen = true;
            let (end, closed, attributes, namespaces) = start_tag(bytes, at + 1);
            if attributes > MAX_ATTRIBUTES {
                return Err(format!("a tag has more than {MAX_ATTRIBUTES} attributes"));
            }
            if namespaces > MAX_TAG_NAMESPACES {
                return Err(format!(
                    "a tag declares more than {MAX_TAG_NAMESPACES} namespaces"
                ));
            }
            if !closed {
                depth += 1;
                live += namespaces;
                scope.push(namespaces);
                if live > MAX_NAMESPACES {
                    return Err(format!(
                        "more than {MAX_NAMESPACES} namespace declarations are in scope at once"
                    ));
                }
                if depth > limits.depth {
                    return Err(format!(
                        "the file nests elements deeper than {} levels",
                        limits.depth
                    ));
                }
            }
            at = end;
        }
    }
    Ok(match blank {
        None => Cow::Borrowed(text),
        Some((from, to)) => {
            // Blanked, with its line breaks kept, so a line number in a message is still right.
            let mut out = String::with_capacity(text.len());
            out.push_str(&text[..from]);
            out.extend(
                text[from..to]
                    .chars()
                    .map(|c| if c == '\n' { '\n' } else { ' ' }),
            );
            out.push_str(&text[to..]);
            Cow::Owned(out)
        }
    })
}

const DOCTYPE: &str =
    "the file has a document type declaration with an internal subset, which is not read";

fn find(bytes: &[u8], from: usize, byte: u8) -> Option<usize> {
    bytes
        .get(from..)?
        .iter()
        .position(|&b| b == byte)
        .map(|i| i + from)
}

/// The index after `end`, or the end of the text.
fn skip_to(bytes: &[u8], from: usize, end: &[u8]) -> usize {
    bytes
        .get(from..)
        .and_then(|rest| rest.windows(end.len()).position(|w| w == end))
        .map_or(bytes.len(), |i| from + i + end.len())
}

/// Where a document type declaration that has an external identifier and no internal subset
/// ends (after its `>`), or None for any other.
fn external_doctype(bytes: &[u8], mut at: usize) -> Option<usize> {
    let blank = |b: u8| matches!(b, b' ' | b'\t' | b'\r' | b'\n');
    let skip = |at: &mut usize| {
        while bytes.get(*at).is_some_and(|&b| blank(b)) {
            *at += 1;
        }
    };
    let literal = |at: &mut usize| -> Option<()> {
        let quote = *bytes.get(*at)?;
        if quote != b'"' && quote != b'\'' {
            return None;
        }
        *at = find(bytes, *at + 1, quote)? + 1;
        Some(())
    };
    skip(&mut at);
    // The name.
    while bytes
        .get(at)
        .is_some_and(|&b| !blank(b) && b != b'>' && b != b'[')
    {
        at += 1;
    }
    skip(&mut at);
    let public = bytes.get(at..)?.starts_with(b"PUBLIC");
    if !public && !bytes.get(at..)?.starts_with(b"SYSTEM") {
        return None;
    }
    at += 6;
    skip(&mut at);
    literal(&mut at)?;
    if public {
        skip(&mut at);
        // The system literal is optional in a DOCTYPE only for XML's own productions; be strict.
        literal(&mut at)?;
    }
    skip(&mut at);
    (bytes.get(at) == Some(&b'>')).then_some(at + 1)
}

/// A start tag from after its `<`: where it ends, whether it closes itself, and how many
/// attributes and namespace declarations it has.
fn start_tag(bytes: &[u8], mut at: usize) -> (usize, bool, usize, usize) {
    let (mut attributes, mut namespaces) = (0, 0);
    // The element's name.
    while bytes
        .get(at)
        .is_some_and(|b| !b.is_ascii_whitespace() && *b != b'>' && *b != b'/')
    {
        at += 1;
    }
    loop {
        while bytes.get(at).is_some_and(u8::is_ascii_whitespace) {
            at += 1;
        }
        match bytes.get(at) {
            None => return (bytes.len(), false, attributes, namespaces),
            Some(b'>') => return (at + 1, false, attributes, namespaces),
            Some(b'/') => {
                return (
                    find(bytes, at, b'>').map_or(bytes.len(), |i| i + 1),
                    true,
                    attributes,
                    namespaces,
                );
            }
            Some(_) => {}
        }
        let start = at;
        while bytes
            .get(at)
            .is_some_and(|b| !b.is_ascii_whitespace() && !matches!(b, b'=' | b'>' | b'/'))
        {
            at += 1;
        }
        if at == start {
            // Not an attribute: let the parser say what it is.
            return (at + 1, false, attributes, namespaces);
        }
        attributes += 1;
        if bytes[start..at].starts_with(b"xmlns") {
            namespaces += 1;
        }
        while bytes.get(at).is_some_and(u8::is_ascii_whitespace) {
            at += 1;
        }
        if bytes.get(at) == Some(&b'=') {
            at += 1;
            while bytes.get(at).is_some_and(u8::is_ascii_whitespace) {
                at += 1;
            }
            if let Some(&quote) = bytes.get(at).filter(|&&q| q == b'"' || q == b'\'') {
                at = find(bytes, at + 1, quote).map_or(bytes.len(), |i| i + 1);
            }
        }
        if attributes > MAX_ATTRIBUTES + 1 {
            // Enough to refuse; the rest of the tag is not worth reading.
            return (at, false, attributes, namespaces);
        }
    }
}

/// `text` as a document, or why it is refused.
pub fn parse<'a>(text: &'a str, limits: &Limits) -> Result<Document<'a>, String> {
    if text.len() > limits.bytes {
        return Err(format!(
            "the file is larger than {} MiB",
            limits.bytes / (1024 * 1024)
        ));
    }
    let options = ParsingOptions {
        // A DTD is where entities are defined; an entity can name a file or a URL, and a few
        // nested ones expand to gigabytes. Nothing Alteryx or Informatica writes has one.
        allow_dtd: false,
        nodes_limit: limits.nodes,
        // No resolver: an entity that is not defined in the document is an error, so none can
        // name a file or a URL.
        ..ParsingOptions::default()
    };
    let document = Document::parse_with_options(text, options).map_err(|error| match error {
        Error::DtdDetected => "the file has a document type declaration, which is not read".into(),
        Error::NodesLimitReached => format!("the file has more than {} nodes", limits.nodes),
        other => format!("not XML: {other}"),
    })?;
    check_depth(&document, limits.depth)?;
    Ok(document)
}

/// Refuses a document nested deeper than `depth`, counting without recursion: a node comes after
/// its parent in document order, so each depth is its parent's and one more.
fn check_depth(document: &Document, depth: usize) -> Result<(), String> {
    let mut depths: Vec<u32> = vec![0; document.descendants().count()];
    for node in document.descendants() {
        let own = node
            .parent()
            .map_or(0, |parent| depths[parent.id().get() as usize])
            + u32::from(node.is_element());
        depths[node.id().get() as usize] = own;
        if own as usize > depth {
            return Err(format!(
                "the file nests elements deeper than {depth} levels"
            ));
        }
    }
    Ok(())
}

/// The line of a node, for messages.
pub fn line(document: &Document, id: NodeId) -> u32 {
    document
        .text_pos_at(document.get_node(id).map_or(0, |n| n.range().start))
        .row
}

/// The value of an attribute, with an absent one empty.
pub fn attr<'a>(node: roxmltree::Node<'a, '_>, name: &str) -> &'a str {
    node.attribute(name).unwrap_or("")
}

/// The first child element called `name`.
pub fn child<'a, 'input>(
    node: roxmltree::Node<'a, 'input>,
    name: &str,
) -> Option<roxmltree::Node<'a, 'input>> {
    node.children()
        .find(|c| c.is_element() && c.tag_name().name() == name)
}

/// The child elements called `name`.
pub fn children<'a, 'input>(
    node: roxmltree::Node<'a, 'input>,
    name: &'a str,
) -> impl Iterator<Item = roxmltree::Node<'a, 'input>> {
    node.children()
        .filter(move |c| c.is_element() && c.tag_name().name() == name)
}

/// The text of the first child element called `name`, trimmed.
pub fn child_text<'a>(node: roxmltree::Node<'a, '_>, name: &str) -> Option<&'a str> {
    child(node, name).and_then(|c| c.text()).map(str::trim)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SMALL: Limits = Limits {
        bytes: 1024,
        nodes: 50,
        depth: 8,
    };

    #[test]
    fn reads_plain_xml() {
        assert!(parse("<a><b x=\"1\"/></a>", &SMALL).is_ok());
    }

    #[test]
    fn refuses_a_file_over_the_size_limit() {
        let big = format!("<a>{}</a>", "x".repeat(2000));
        assert!(parse(&big, &SMALL).unwrap_err().contains("larger than"));
    }

    #[test]
    fn refuses_a_document_type_declaration() {
        let text = "<!DOCTYPE a [<!ENTITY e \"x\">]><a>&e;</a>";
        assert!(parse(text, &SMALL).unwrap_err().contains("document type"));
    }

    #[test]
    fn refuses_an_external_entity() {
        let text = "<?xml version=\"1.0\"?><!DOCTYPE a [<!ENTITY e SYSTEM \"file:///etc/passwd\">]><a>&e;</a>";
        assert!(parse(text, &SMALL).is_err());
    }

    #[test]
    fn refuses_a_billion_laughs_document() {
        let text = "<!DOCTYPE l [<!ENTITY a \"aaaaaaaaaa\"><!ENTITY b \"&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;\"><!ENTITY c \"&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;\">]><l>&c;</l>";
        assert!(parse(text, &LIMITS).is_err());
    }

    #[test]
    fn refuses_an_unknown_entity_reference() {
        assert!(parse("<a>&xxe;</a>", &SMALL).is_err());
    }

    #[test]
    fn refuses_nesting_deeper_than_the_limit() {
        let deep = format!("{}{}", "<a>".repeat(20), "</a>".repeat(20));
        assert!(parse(&deep, &SMALL).unwrap_err().contains("deeper"));
        let fine = format!("{}{}", "<a>".repeat(8), "</a>".repeat(8));
        assert!(parse(&fine, &SMALL).is_ok());
    }

    #[test]
    fn nesting_far_beyond_any_stack_is_refused_without_recursion() {
        let deep = format!("{}{}", "<a>".repeat(200_000), "</a>".repeat(200_000));
        let limits = Limits {
            bytes: usize::MAX,
            nodes: u32::MAX,
            depth: 128,
        };
        assert!(parse(&deep, &limits).is_err());
    }

    fn cleaned(text: &str) -> Result<String, String> {
        clean(text, &LIMITS).map(Cow::into_owned)
    }

    #[test]
    fn an_external_document_type_is_blanked_never_fetched() {
        let system = "<?xml version=\"1.0\" encoding=\"Windows-1252\"?>\n<!DOCTYPE POWERMART SYSTEM \"powrmart.dtd\">\n<POWERMART CREATION_DATE=\"x\"><a/></POWERMART>";
        let text = cleaned(system).unwrap();
        assert!(!text.contains("DOCTYPE"));
        assert!(parse(&text, &LIMITS).is_ok());
        assert_eq!(text.lines().count(), system.lines().count());
        let public = "<!DOCTYPE a PUBLIC \"-//X//DTD//EN\" \"http://example.com/a.dtd\"><a/>";
        assert!(parse(&cleaned(public).unwrap(), &LIMITS).is_ok());
    }

    #[test]
    fn a_document_type_with_an_internal_subset_is_still_refused() {
        for text in [
            "<!DOCTYPE a SYSTEM \"a.dtd\" [<!ENTITY e \"x\">]><a>&e;</a>",
            "<!DOCTYPE a [<!ENTITY e \"x\">]><a>&e;</a>",
            "<!DOCTYPE a><a/>",
        ] {
            assert!(
                cleaned(text).unwrap_err().contains("document type"),
                "{text}"
            );
        }
    }

    #[test]
    fn an_entity_is_not_defined_by_an_external_document_type() {
        let text = cleaned("<!DOCTYPE a SYSTEM \"a.dtd\"><a>&e;</a>").unwrap();
        assert!(parse(&text, &LIMITS).is_err());
    }

    #[test]
    fn a_document_type_inside_a_comment_or_text_is_not_one() {
        let text = "<a><!-- <!DOCTYPE x [ --><![CDATA[<!DOCTYPE y [ ]]></a>";
        assert!(parse(&cleaned(text).unwrap(), &LIMITS).is_ok());
    }

    #[test]
    fn refuses_more_attributes_in_a_tag_than_anything_real_has() {
        let many = format!(
            "<a {}/>",
            (0..5000)
                .map(|i| format!("a{i}=\"\""))
                .collect::<Vec<_>>()
                .join(" ")
        );
        assert!(cleaned(&many).unwrap_err().contains("attributes"));
        let fine = format!(
            "<a {}/>",
            (0..100)
                .map(|i| format!("a{i}=\"\""))
                .collect::<Vec<_>>()
                .join(" ")
        );
        assert!(cleaned(&fine).is_ok());
    }

    #[test]
    fn refuses_nested_namespace_declarations_beyond_a_few_hundred() {
        let many = format!(
            "<a>{}{}</a>",
            (0..2000)
                .map(|i| format!("<b xmlns:p{i}=\"u{i}\">"))
                .collect::<String>(),
            "</b>".repeat(2000)
        );
        let limits = Limits {
            depth: 10_000,
            ..LIMITS
        };
        assert!(clean(&many, &limits).unwrap_err().contains("namespace"));
        let tag = format!(
            "<a {}/>",
            (0..200)
                .map(|i| format!("xmlns:p{i}=\"u{i}\""))
                .collect::<Vec<_>>()
                .join(" ")
        );
        assert!(cleaned(&tag).unwrap_err().contains("namespace"));
    }

    #[test]
    fn the_pre_scan_refuses_depth_before_the_parser_sees_it() {
        let deep = format!("{}{}", "<a>".repeat(5000), "</a>".repeat(5000));
        assert!(cleaned(&deep).unwrap_err().contains("deeper"));
    }

    #[test]
    fn the_pre_scan_reads_markup_that_looks_odd_but_is_fine() {
        let text = "<?xml version=\"1.0\"?><a x='>' y=\"it's\"><b/><c></c><![CDATA[ < > ]]><!-- <x --></a>";
        assert_eq!(cleaned(text).unwrap(), text);
    }

    #[test]
    fn refuses_more_nodes_than_the_limit() {
        let wide = format!("<a>{}</a>", "<b/>".repeat(100));
        assert!(parse(&wide, &SMALL).unwrap_err().contains("nodes"));
    }
}
