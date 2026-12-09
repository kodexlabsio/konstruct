//! Ranked word search over a graph's nodes.
//!
//! A node's words are the runs of ASCII letters and digits in its label, relation key and
//! synonyms, and separately in its description. A query word scores by its rarity across all
//! nodes' names: most when it is one of a node's words, less when it is only part of the label,
//! and a little when the description has it. Plural query words match their singular too. Exact
//! names, business terms and relations rank higher; tests lower.
//!
//! Text arrives in lower case, as Python's `str.lower()` makes it, so the results do not depend
//! on how the two languages fold case.

use std::cmp::Ordering;

use crate::fnv::FnvHashMap;
use crate::graph;
use crate::keys;
use crate::substring;
use crate::words::Words;

/// Words a question is made of that say nothing about what it is asking for.
pub const STOPWORDS: &[&str] = &[
    "a", "about", "all", "an", "and", "any", "are", "as", "at", "be", "by", "can", "could", "do",
    "does", "find", "for", "from", "get", "give", "how", "i", "if", "in", "into", "is", "it",
    "list", "me", "my", "of", "on", "or", "our", "should", "show", "tell", "that", "the", "their",
    "there", "these", "this", "those", "to", "use", "used", "uses", "using", "we", "what", "when",
    "where", "which", "who", "why", "will", "with", "would",
];

/// A query word and the singular forms it also matches.
pub(crate) fn forms(token: &str) -> Vec<&str> {
    let mut forms = vec![token];
    if token.len() > 3 && token.ends_with('s') {
        forms.push(&token[..token.len() - 1]);
    }
    if token.len() > 4 && token.ends_with("es") {
        forms.push(&token[..token.len() - 2]);
    }
    forms
}

/// Short words an acronym leaves out ("Return on Investment" is ROI).
const MINOR: &[&str] = &[
    "a", "an", "and", "for", "in", "of", "on", "per", "the", "to",
];

/// The acronyms a business term's label can be abbreviated to: the initials of its words, with
/// and without the minor ones, leaving out a trailing parenthesised group, which is usually the
/// acronym itself and is a word of the label already. An acronym has at least three letters: two
/// are the initials of too many ordinary phrases ("us" is "Unique sessions"). A label of one word
/// has none.
pub(crate) fn initials(words: &mut Words, label: &str) -> Vec<String> {
    let label = label.trim_end();
    let label = match label.strip_suffix(')').and_then(|rest| rest.rfind('(')) {
        Some(open) => &label[..open],
        None => label,
    };
    let all: Vec<&str> = words.of(label).collect();
    let mut found = Vec::new();
    for keep in [false, true] {
        let acronym: String = all
            .iter()
            .filter(|w| keep || MINOR.binary_search(w).is_err())
            .filter_map(|w| w.chars().next())
            .collect();
        if acronym.chars().count() >= 3 && !found.contains(&acronym) {
            found.push(acronym);
        }
    }
    found
}

/// How a node's kind weighs its score.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Standing {
    /// A business term: what a person asking in words usually means.
    Term,
    Relation,
    Test,
    Other,
}

impl Standing {
    fn weigh(self, score: f64) -> f64 {
        match self {
            Self::Term => score * 1.5,
            Self::Relation => score * 1.2,
            Self::Test => score * 0.5,
            Self::Other => score,
        }
    }
}

/// One node as the index is built from it; all text in lower case.
#[derive(Clone, Debug)]
pub struct Document<'a> {
    pub id: &'a str,
    pub kind: &'a str,
    pub standing: Standing,
    pub name: &'a str,
    pub label: &'a str,
    /// The label, relation key and synonyms, whose words are the node's names.
    pub names: &'a str,
    pub description: &'a str,
    pub synonyms: Vec<&'a str>,
}

#[derive(Debug)]
struct Entry {
    id: Box<str>,
    /// The id's length in code points, as Python counts it.
    id_length: usize,
    kind: Box<str>,
    standing: Standing,
    name: Box<str>,
    label: Box<str>,
    /// Word numbers, sorted.
    names: Vec<u32>,
    /// The word numbers of a business term's acronyms, sorted.
    acronyms: Vec<u32>,
    description: Vec<u32>,
    synonyms: Vec<Box<str>>,
}

/// The search index of one graph.
#[derive(Debug, Default)]
pub struct SearchIndex {
    entries: Vec<Entry>,
    vocabulary: FnvHashMap<Box<str>, u32>,
    /// For each word number, how many nodes have the word among their names.
    frequency: Vec<u32>,
    /// The boundaries of the words of the text being added.
    words: Words,
}

impl SearchIndex {
    pub fn new<'a>(documents: impl IntoIterator<Item = Document<'a>>) -> Self {
        let mut index = Self::default();
        documents
            .into_iter()
            .for_each(|document| index.add(document));
        index
    }

    /// Add the next node; nodes are numbered in the order added.
    pub fn add(&mut self, document: Document<'_>) {
        let names = self.word_numbers(document.names);
        // Kept apart from the names, so that an acronym ranks below a name it is not.
        let mut acronyms = Vec::new();
        if document.standing == Standing::Term {
            for acronym in initials(&mut self.words, document.label) {
                acronyms.extend(self.word_numbers(&acronym));
            }
            acronyms.sort_unstable();
            acronyms.dedup();
            acronyms.retain(|a| names.binary_search(a).is_err());
        }
        for &word in names.iter().chain(&acronyms) {
            self.frequency[word as usize] += 1;
        }
        let description = self.word_numbers(document.description);
        self.entries.push(Entry {
            id: document.id.into(),
            id_length: keys::length(document.id),
            kind: document.kind.into(),
            standing: document.standing,
            name: document.name.into(),
            label: document.label.into(),
            names,
            acronyms,
            description,
            synonyms: document.synonyms.into_iter().map(Into::into).collect(),
        });
    }

    fn word_numbers(&mut self, text: &str) -> Vec<u32> {
        let Self {
            vocabulary,
            frequency,
            words,
            ..
        } = self;
        // Looked up before it is inserted, so only a new word is copied into the vocabulary.
        let mut numbers: Vec<u32> = words
            .of(text)
            .map(|word| match vocabulary.get(word) {
                Some(&number) => number,
                None => {
                    let next = graph::ordinal(vocabulary.len());
                    vocabulary.insert(word.into(), next);
                    frequency.push(0);
                    next
                }
            })
            .collect();
        numbers.sort_unstable();
        numbers.dedup();
        numbers
    }

    /// Whether `needle` (in lower case) is a node's label or name, or a business term's synonym.
    fn named(entry: &Entry, needle: &str) -> bool {
        let synonym =
            entry.standing == Standing::Term && entry.synonyms.iter().any(|s| &**s == needle);
        &*entry.label == needle || &*entry.name == needle || synonym
    }

    /// Whether node `ordinal` is named exactly `needle`, as [`Self::search`] ranks it.
    pub fn is_named(&self, ordinal: u32, needle: &str) -> bool {
        self.entries
            .get(ordinal as usize)
            .is_some_and(|entry| Self::named(entry, needle))
    }

    /// The nodes matching `text` (in lower case), best first, at most `limit` of them, each with
    /// its score. `needle` is the whole query, trimmed; a node named exactly that ranks first.
    /// With `kinds`, only nodes of those kinds are returned.
    pub fn search(
        &self,
        text: &str,
        needle: &str,
        limit: Option<usize>,
        kinds: &[&str],
    ) -> Vec<(u32, f64)> {
        let tokens: Vec<&str> = Words::default()
            .of(text)
            .filter(|w| STOPWORDS.binary_search(w).is_err())
            .collect();
        if tokens.is_empty() {
            return Vec::new();
        }
        let total = self.entries.len().max(1) as f64;
        // Each query word's forms, with their word numbers (None when no node has the word) and
        // the word's weight: rarer words weigh more.
        let query: Vec<(Vec<&str>, Vec<u32>, f64)> = tokens
            .iter()
            .map(|token| {
                let forms = forms(token);
                let numbers: Vec<u32> = forms
                    .iter()
                    .filter_map(|f| self.vocabulary.get(*f).copied())
                    .collect();
                let most = numbers
                    .iter()
                    .map(|&n| self.frequency[n as usize])
                    .max()
                    .unwrap_or(0);
                let weight = (1.0 + total / f64::from(1 + most)).ln();
                (forms, numbers, weight)
            })
            .collect();
        let mut scored: Vec<(u32, f64)> = Vec::new();
        for (ordinal, entry) in self.entries.iter().enumerate() {
            if !kinds.is_empty() && !kinds.contains(&&*entry.kind) {
                continue;
            }
            let mut score = 0.0;
            for (forms, numbers, weight) in &query {
                if numbers.iter().any(|n| entry.names.binary_search(n).is_ok()) {
                    score += 3.0 * weight;
                } else if numbers
                    .iter()
                    .any(|n| entry.acronyms.binary_search(n).is_ok())
                {
                    score += 2.0 * weight;
                } else if forms
                    .iter()
                    .any(|f| substring::contains(entry.label.as_bytes(), f.as_bytes()))
                {
                    score += 1.5 * weight;
                }
                if numbers
                    .iter()
                    .any(|n| entry.description.binary_search(n).is_ok())
                {
                    score += 0.5 * weight;
                }
            }
            if score == 0.0 {
                continue;
            }
            if Self::named(entry, needle) {
                score += 10.0;
            }
            scored.push((graph::ordinal(ordinal), entry.standing.weigh(score)));
        }
        let order = |a: &(u32, f64), b: &(u32, f64)| -> Ordering {
            let (left, right) = (&self.entries[a.0 as usize], &self.entries[b.0 as usize]);
            b.1.total_cmp(&a.1)
                .then(left.id_length.cmp(&right.id_length))
                .then_with(|| left.id.cmp(&right.id))
        };
        if let Some(limit) = limit
            && limit < scored.len()
        {
            if limit == 0 {
                return Vec::new();
            }
            scored.select_nth_unstable_by(limit - 1, order);
            scored.truncate(limit);
        }
        scored.sort_unstable_by(order);
        scored
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn document<'a>(
        id: &'a str,
        kind: &'a str,
        label: &'a str,
        description: &'a str,
    ) -> Document<'a> {
        let standing = match kind {
            "term" => Standing::Term,
            "model" | "table" => Standing::Relation,
            "test" => Standing::Test,
            _ => Standing::Other,
        };
        let name = label.rsplit('.').next().unwrap_or(label);
        Document {
            id,
            kind,
            standing,
            name,
            label,
            names: label,
            description,
            synonyms: Vec::new(),
        }
    }

    #[test]
    fn minor_words_are_sorted_for_binary_search() {
        assert!(MINOR.windows(2).all(|pair| pair[0] < pair[1]));
    }

    #[test]
    fn terms_are_found_by_their_acronym_and_their_initials() {
        let index = SearchIndex::new([
            document(
                "term.a",
                "term",
                "signal-to-noise quality indicator (snqi)",
                "",
            ),
            document("term.b", "term", "return on investment", ""),
            document("term.c", "term", "revenue", ""),
            document("column.d", "column", "sales.net_revenue_rate", ""),
        ]);
        let found = |query: &str| -> Vec<u32> {
            index
                .search(query, query, None, &[])
                .iter()
                .map(|r| r.0)
                .collect()
        };
        assert_eq!(found("snqi"), [0]);
        assert_eq!(found("sqi"), Vec::<u32>::new());
        // Initials of the content words, and of every word.
        assert_eq!(found("roi"), [1]);
        // Two letters are the initials of too many phrases to be an acronym.
        assert!(found("ri").is_empty());
        assert!(found("sq").is_empty());
        // A column is not abbreviated, and a one-word term has no initials.
        assert!(found("snr").is_empty());
        assert!(found("nrr").is_empty());
    }

    #[test]
    fn a_name_ranks_above_an_acronym() {
        let index = SearchIndex::new([
            document("term.a", "term", "return on investment", ""),
            document("column.b", "column", "sales.roi", ""),
        ]);
        let found: Vec<u32> = index
            .search("roi", "roi", None, &[])
            .iter()
            .map(|r| r.0)
            .collect();
        // The column is named roi, the term only abbreviates to it.
        assert_eq!(found, [1, 0]);
    }

    #[test]
    fn stopwords_are_sorted_for_binary_search() {
        assert!(STOPWORDS.windows(2).all(|pair| pair[0] < pair[1]));
    }

    #[test]
    fn plural_forms() {
        assert_eq!(forms("classes"), ["classes", "classe", "class"]);
        assert_eq!(forms("bus"), ["bus"]);
    }

    #[test]
    fn names_rank_above_descriptions_and_rare_words_above_common_ones() {
        let index = SearchIndex::new([
            document("model.a.orders", "model", "orders", ""),
            document("model.a.orders#amount", "column", "orders.amount", ""),
            document(
                "model.a.refunds#amount",
                "column",
                "refunds.amount",
                "money returned for orders",
            ),
        ]);
        let results = index.search("orders", "orders", None, &[]);
        let order: Vec<u32> = results.iter().map(|r| r.0).collect();
        assert_eq!(order, [0, 1, 2]);
        assert!(results[2].1 < results[1].1);
        assert_eq!(
            index.search("amount", "amount", Some(5), &["column"]).len(),
            2
        );
        assert!(index.search("the of", "the of", None, &[]).is_empty());
        assert!(index.search("nothing", "nothing", None, &[]).is_empty());
    }

    #[test]
    fn plurals_and_label_substrings_match() {
        let index = SearchIndex::new([
            document("model.a.payment", "model", "payment", ""),
            document("t", "test", "paymentsx", ""),
        ]);
        let results = index.search("payments", "payments", None, &[]);
        assert_eq!(results.iter().map(|r| r.0).collect::<Vec<_>>(), [0, 1]);
    }

    #[test]
    fn limits_keep_the_best() {
        let documents: Vec<Document<'_>> = ["c", "bb", "a"]
            .iter()
            .map(|&id| document(id, "column", "x", ""))
            .collect();
        let index = SearchIndex::new(documents);
        let all = index.search("x", "y", None, &[]);
        // Equal scores: shorter ids first, then by id.
        assert_eq!(all.iter().map(|r| r.0).collect::<Vec<_>>(), [2, 0, 1]);
        assert_eq!(index.search("x", "y", Some(2), &[]), all[..2]);
        assert!(index.search("x", "y", Some(0), &[]).is_empty());
    }

    #[test]
    fn synonyms_of_terms_count_as_exact_names() {
        let mut term = document("term.revenue", "term", "revenue", "");
        term.synonyms = vec!["sales"];
        term.names = "revenue sales";
        let index = SearchIndex::new([term, document("model.a.sales", "column", "sales", "")]);
        let results = index.search("sales", "sales", None, &[]);
        assert_eq!(results[0].0, 0);
    }
}
