//! The atlas as a file holds it, and a definition's features.

use std::collections::{BTreeSet, HashMap};
use std::io::Read;

use serde::Deserialize;
use serde_json::Value;

/// The newest file format this reader understands; older ones are read as they are.
pub const FORMAT: u64 = 1;

/// A public project a definition was read from.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Source {
    pub url: String,
    pub commit: String,
    pub licence: String,
    pub directory: String,
}

/// One definition of a metric, as structure.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Def {
    /// Index into [`Atlas::projects`], checked when the atlas is read (for a project's own
    /// definition, 0 and unused).
    pub project: u32,
    pub name: String,
    pub source: String,
    /// `sum`, `count`, `count_distinct`, `avg`, `min`, `max`, `ratio`, `compound`, `none`, ...
    pub agg: String,
    /// The aggregation of a ratio's numerator, or of the one aggregate.
    pub num: String,
    /// The aggregation of a ratio's denominator.
    pub den: String,
    /// The words of the columns the numerator reads.
    pub num_of: String,
    /// The words of the columns the denominator reads.
    pub den_of: String,
    pub distinct: bool,
    pub filters: Vec<String>,
    pub nulls: Vec<String>,
    /// The entity it is one row per; `None` when that is not known, which is not a grain of
    /// nothing.
    pub grain: Option<Vec<String>>,
    pub joins: Vec<String>,
    /// The formula's fingerprint under its filters, and without them.
    pub whole: String,
    pub formula: String,
}

fn text(value: &Value, key: &str) -> String {
    value
        .get(key)
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned()
}

fn present(value: &Value, key: &str) -> Option<Vec<String>> {
    value.get(key)?.is_array().then(|| list(value, key))
}

fn list(value: &Value, key: &str) -> Vec<String> {
    value
        .get(key)
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(|i| i.as_str().map(str::to_owned))
                .collect()
        })
        .unwrap_or_default()
}

impl Def {
    /// A definition from its record (see `konstruct.analysis.atlas.features`).
    pub fn from_value(value: &Value) -> Def {
        Def {
            project: 0,
            name: text(value, "n"),
            source: text(value, "s"),
            agg: text(value, "a"),
            num: text(value, "num"),
            den: text(value, "den"),
            num_of: text(value, "no"),
            den_of: text(value, "do"),
            distinct: value.get("x").and_then(Value::as_bool).unwrap_or(false),
            filters: list(value, "f"),
            nulls: list(value, "z"),
            grain: present(value, "g"),
            joins: list(value, "j"),
            whole: text(value, "i"),
            formula: text(value, "v"),
        }
    }

    /// What makes two definitions one variant: the aggregation, what a ratio divides by, whether
    /// it counts distinct values, its conditions and its NULL handling. The grain and the joins,
    /// which a model's place in a project brings, and the names of the columns, which differ
    /// between projects, are left out.
    pub fn signature(&self) -> String {
        format!(
            "{}|{}|{}|{}|{}|{}",
            self.agg,
            self.num,
            self.den,
            self.distinct,
            self.filters.join(";"),
            self.nulls.join(",")
        )
    }

    /// Every feature as a word, to measure how near two definitions are.
    pub fn tokens(&self) -> BTreeSet<String> {
        let mut found = BTreeSet::new();
        found.insert(format!("a:{}", self.agg));
        found.insert(format!("num:{}", self.num));
        found.insert(format!("den:{}", self.den));
        found.insert(format!("x:{}", self.distinct));
        found.insert(format!("no:{}", self.num_of));
        found.insert(format!("do:{}", self.den_of));
        found.extend(self.filters.iter().map(|f| format!("f:{f}")));
        found.extend(self.nulls.iter().map(|z| format!("z:{z}")));
        found.extend(self.grain.iter().flatten().map(|g| format!("g:{g}")));
        for (at, join) in self.joins.iter().enumerate() {
            let before = self.joins[..at].iter().filter(|j| *j == join).count();
            found.insert(format!("j:{join}{before}"));
        }
        found
    }
}

/// A metric concept and every definition of it.
#[derive(Clone, Debug, Default)]
pub struct Concept {
    pub key: String,
    pub defs: Vec<Def>,
}

/// The fewest projects that must define a concept for what they do to say what is usual.
pub const MIN_PROJECTS: usize = 3;

impl Concept {
    /// How many projects define it.
    pub fn projects(&self) -> usize {
        self.defs
            .iter()
            .map(|d| d.project)
            .collect::<BTreeSet<_>>()
            .len()
    }

    /// Whether most of its definitions divide one aggregate by another.
    pub fn mostly_ratios(&self) -> bool {
        self.defs.iter().filter(|d| d.agg == "ratio").count() * 2 > self.defs.len()
    }

    /// Whether enough projects define it to benchmark against.
    pub fn usual(&self) -> bool {
        self.projects() >= MIN_PROJECTS
    }
}

/// The atlas.
#[derive(Clone, Debug, Default)]
pub struct Atlas {
    pub built: String,
    pub projects: Vec<Source>,
    pub concepts: Vec<Concept>,
    index: HashMap<String, usize>,
}

/// The most an atlas may hold once decompressed: the shipped one is under a megabyte.
pub const MAX_BYTES: u64 = 4 << 20;

/// What a list in the file may hold, counted as it is read: a file of empty records is small
/// compressed and large once built, so the size of the text alone does not bound the memory.
/// Each is some ten times what the shipped atlas holds.
const MAX_PROJECTS: usize = 10_000;
const MAX_CONCEPTS: usize = 10_000;
const MAX_DEFS: usize = 50_000;
const MAX_LIST: usize = 64;

thread_local! {
    /// The definitions read so far in this file, across every concept.
    static DEFS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

struct Capped<T> {
    cap: usize,
    what: &'static str,
    total: bool,
    item: std::marker::PhantomData<T>,
}

impl<'de, T: Deserialize<'de>> serde::de::Visitor<'de> for Capped<T> {
    type Value = Vec<T>;

    fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("a list")
    }

    fn visit_seq<A: serde::de::SeqAccess<'de>>(self, mut seq: A) -> Result<Vec<T>, A::Error> {
        let mut out = Vec::new();
        while let Some(item) = seq.next_element::<T>()? {
            let spent = if self.total {
                DEFS.with(|d| {
                    d.set(d.get() + 1);
                    d.get()
                })
            } else {
                out.len() + 1
            };
            if spent > self.cap {
                return Err(serde::de::Error::custom(format!(
                    "the atlas holds more than {} {}",
                    self.cap, self.what
                )));
            }
            out.push(item);
        }
        Ok(out)
    }
}

fn capped<'de, D, T>(d: D, cap: usize, what: &'static str, total: bool) -> Result<Vec<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    d.deserialize_seq(Capped {
        cap,
        what,
        total,
        item: std::marker::PhantomData,
    })
}

fn projects_of<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Vec<RawSource>, D::Error> {
    capped(d, MAX_PROJECTS, "projects", false)
}

fn concepts_of<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Vec<RawConcept>, D::Error> {
    capped(d, MAX_CONCEPTS, "concepts", false)
}

fn defs_of<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Vec<RawDef>, D::Error> {
    capped(d, MAX_DEFS, "definitions", true)
}

fn words_of<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Vec<String>, D::Error> {
    capped(d, MAX_LIST, "items in a list", false)
}

/// A list of words that may be `null`, which is what an unknown grain is.
struct Words(Vec<String>);

impl<'de> Deserialize<'de> for Words {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Words, D::Error> {
        words_of(d).map(Words)
    }
}

fn shape(error: impl std::fmt::Display) -> Unreadable {
    let error = error.to_string();
    // A count over a limit says so by itself; the rest is a file of the wrong shape.
    if error.starts_with("the atlas holds more than") {
        return Unreadable(error);
    }
    Unreadable(format!(
        "the atlas is not an object with lists of projects and concepts: {error}"
    ))
}

fn parse(error: serde_json::Error) -> Unreadable {
    if error.is_syntax() || error.is_eof() {
        Unreadable(format!("the atlas is not JSON: {error}"))
    } else {
        shape(error)
    }
}

/// Why an atlas could not be read.
#[derive(Debug)]
pub struct Unreadable(pub String);

impl std::fmt::Display for Unreadable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

/// The atlas as the file holds it. Read into these records, a key the atlas does not know (a
/// hostile file's padding) is skipped without being built into a tree.
#[derive(Deserialize)]
struct File {
    #[serde(default)]
    built: String,
    #[serde(deserialize_with = "projects_of")]
    projects: Vec<RawSource>,
    #[serde(deserialize_with = "concepts_of")]
    concepts: Vec<RawConcept>,
}

#[derive(Deserialize)]
struct Header {
    format: Option<u64>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct RawSource {
    u: String,
    c: String,
    l: String,
    d: String,
}

#[derive(Deserialize)]
struct RawConcept {
    #[serde(default)]
    k: String,
    #[serde(deserialize_with = "defs_of")]
    d: Vec<RawDef>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct RawDef {
    p: Option<u64>,
    n: String,
    s: String,
    a: String,
    num: String,
    den: String,
    no: String,
    #[serde(rename = "do")]
    den_of: String,
    x: bool,
    #[serde(deserialize_with = "words_of")]
    f: Vec<String>,
    #[serde(deserialize_with = "words_of")]
    z: Vec<String>,
    g: Option<Words>,
    #[serde(deserialize_with = "words_of")]
    j: Vec<String>,
    i: String,
    v: String,
}

impl Atlas {
    /// The atlas in `bytes`: JSON, gzipped or not.
    pub fn read(bytes: &[u8]) -> Result<Atlas, Unreadable> {
        let plain;
        let json: &[u8] = if bytes.starts_with(&[0x1f, 0x8b]) {
            let mut out = Vec::new();
            flate2::read::GzDecoder::new(bytes)
                .take(MAX_BYTES + 1)
                .read_to_end(&mut out)
                .map_err(|e| Unreadable(format!("the atlas is not readable: {e}")))?;
            plain = out;
            &plain
        } else {
            bytes
        };
        if json.len() as u64 > MAX_BYTES {
            return Err(Unreadable(format!(
                "the atlas is larger than {} MiB once decompressed",
                MAX_BYTES >> 20
            )));
        }
        DEFS.with(|d| d.set(0));
        let header: Header = serde_json::from_slice(json).map_err(parse)?;
        Atlas::check(header.format)?;
        let file: File = serde_json::from_slice(json).map_err(parse)?;
        Atlas::build(file)
    }

    /// The atlas in a parsed value (for a small one made by hand).
    pub fn from_value(value: &Value) -> Result<Atlas, Unreadable> {
        DEFS.with(|d| d.set(0));
        let header: Header = Header::deserialize(value).map_err(shape)?;
        Atlas::check(header.format)?;
        Atlas::build(File::deserialize(value).map_err(shape)?)
    }

    fn check(format: Option<u64>) -> Result<(), Unreadable> {
        let format = format.unwrap_or(1);
        if format > FORMAT {
            return Err(Unreadable(format!(
                "the atlas is of format {format}; this Konstruct reads up to {FORMAT}"
            )));
        }
        Ok(())
    }

    fn build(file: File) -> Result<Atlas, Unreadable> {
        let projects: Vec<Source> = file
            .projects
            .into_iter()
            .map(|p| Source {
                url: p.u,
                commit: p.c,
                licence: p.l,
                directory: p.d,
            })
            .collect();
        let mut concepts: Vec<Concept> = Vec::new();
        for c in file.concepts {
            let mut defs = Vec::new();
            for d in c.d {
                let project =
                    d.p.filter(|&p| (p as usize) < projects.len())
                        .ok_or_else(|| {
                            Unreadable(format!(
                                "a definition of {} names a project the atlas does not list",
                                c.k
                            ))
                        })?;
                defs.push(Def {
                    project: project as u32,
                    name: d.n,
                    source: d.s,
                    agg: d.a,
                    num: d.num,
                    den: d.den,
                    num_of: d.no,
                    den_of: d.den_of,
                    distinct: d.x,
                    filters: d.f,
                    nulls: d.z,
                    grain: d.g.map(|w| w.0),
                    joins: d.j,
                    whole: d.i,
                    formula: d.v,
                });
            }
            concepts.push(Concept { key: c.k, defs });
        }
        let index = concepts
            .iter()
            .enumerate()
            .map(|(at, c)| (c.key.clone(), at))
            .collect();
        Ok(Atlas {
            built: file.built,
            projects,
            concepts,
            index,
        })
    }

    /// The concept with this key, when enough projects define it ([`MIN_PROJECTS`]).
    pub fn concept(&self, key: &str) -> Option<usize> {
        self.index
            .get(key)
            .copied()
            .filter(|&at| self.concepts[at].usual())
    }

    /// How many definitions the atlas holds.
    pub fn definitions(&self) -> usize {
        self.concepts.iter().map(|c| c.defs.len()).sum()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::io::Write;

    fn gz(bytes: &[u8]) -> Vec<u8> {
        let mut out = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast());
        out.write_all(bytes).unwrap();
        out.finish().unwrap()
    }

    #[test]
    fn a_definition_of_a_project_the_atlas_lacks_is_unreadable() {
        for p in [json!(1), json!(7), json!(-1), json!("0"), json!(null)] {
            let value = json!({"projects": [{"u": "u"}],
                "concepts": [{"k": "revenue", "d": [{"p": 0}, {"p": p}]}]});
            let error = Atlas::from_value(&value).unwrap_err().to_string();
            assert!(error.contains("project"), "{error}");
        }
    }

    #[test]
    fn an_unknown_grain_is_null_and_a_known_one_is_a_list() {
        let value = json!({"projects": [{"u": "u"}], "concepts": [{"k": "revenue",
            "d": [{"p": 0, "g": null}, {"p": 0, "g": ["order"]}, {"p": 0}]}]});
        let atlas = Atlas::from_value(&value).unwrap();
        let grains: Vec<_> = atlas.concepts[0]
            .defs
            .iter()
            .map(|d| d.grain.clone())
            .collect();
        assert_eq!(grains, [None, Some(vec!["order".to_owned()]), None]);
        let text = br#"{"projects":[{"u":"u"}],"concepts":[{"k":"x","d":[{"p":0,"g":null}]}]}"#;
        assert!(Atlas::read(text).is_ok());
    }

    #[test]
    fn a_file_of_the_wrong_shape_is_unreadable() {
        for value in [
            json!([]),
            json!("atlas"),
            json!({}),
            json!({"projects": []}),
            json!({"concepts": []}),
            json!({"projects": {}, "concepts": []}),
            json!({"projects": [], "concepts": [{"k": "x"}]}),
        ] {
            assert!(Atlas::from_value(&value).is_err(), "{value}");
        }
        assert!(Atlas::from_value(&json!({"projects": [], "concepts": []})).is_ok());
    }

    #[test]
    fn a_gzip_is_read_and_a_bomb_is_not_unpacked() {
        let body = br#"{"projects":[],"concepts":[]}"#;
        assert!(Atlas::read(&gz(body)).is_ok());
        let mut bomb = br#"{"projects":[],"concepts":[],"pad":""#.to_vec();
        bomb.resize(bomb.len() + MAX_BYTES as usize, b'a');
        bomb.extend_from_slice(b"\"}");
        let error = Atlas::read(&gz(&bomb)).unwrap_err().to_string();
        assert!(error.contains("decompressed"), "{error}");
        assert!(Atlas::read(b"\x1f\x8bnot gzip").is_err());
    }

    #[test]
    fn a_padded_array_is_refused_at_the_limit_and_skipped_below_it() {
        let padded = |bytes: usize| {
            let mut text = br#"{"projects":[],"concepts":[],"pad":["#.to_vec();
            text.extend(std::iter::repeat_n(*b"0,", bytes / 2).flatten());
            text.extend_from_slice(b"0]}");
            text
        };
        let big = padded(MAX_BYTES as usize + 2);
        assert!(
            Atlas::read(&gz(&big))
                .unwrap_err()
                .to_string()
                .contains("decompressed")
        );
        assert!(Atlas::read(&big).is_err());
        // Under the limit the padding is skipped, not built into a tree.
        assert!(Atlas::read(&gz(&padded(MAX_BYTES as usize / 2))).is_ok());
    }

    #[test]
    fn records_of_nothing_are_counted_as_they_are_read() {
        let repeat = |one: &str, times: usize| vec![one; times].join(",");
        let atlas = |projects: &str, concepts: &str| {
            format!(r#"{{"projects":[{projects}],"concepts":[{concepts}]}}"#).into_bytes()
        };
        let defs = repeat(r#"{"p":0}"#, MAX_DEFS + 1);
        let empty_defs = repeat("{}", MAX_DEFS + 1);
        let spread = repeat(r#"{"p":0}"#, MAX_DEFS / MAX_CONCEPTS + 1);
        let words = format!(r#"{{"p":0,"f":[{}]}}"#, repeat(r#""""#, MAX_LIST + 1));
        let cases = [
            (
                "definitions",
                atlas("{}", &format!(r#"{{"k":"a","d":[{defs}]}}"#)),
            ),
            (
                "definitions",
                atlas("{}", &format!(r#"{{"k":"a","d":[{empty_defs}]}}"#)),
            ),
            (
                "definitions",
                atlas(
                    "{}",
                    &repeat(&format!(r#"{{"k":"a","d":[{spread}]}}"#), MAX_CONCEPTS),
                ),
            ),
            ("projects", atlas(&repeat("{}", MAX_PROJECTS + 1), "")),
            (
                "concepts",
                atlas("", &repeat(r#"{"d":[]}"#, MAX_CONCEPTS + 1)),
            ),
            (
                "items",
                atlas("{}", &format!(r#"{{"k":"a","d":[{words}]}}"#)),
            ),
        ];
        for (what, text) in cases {
            assert!(
                (text.len() as u64) < MAX_BYTES,
                "{what} case fits the size limit"
            );
            for bytes in [text.clone(), gz(&text)] {
                let error = Atlas::read(&bytes).unwrap_err().to_string();
                assert!(
                    error.contains("more than") && error.contains(what),
                    "{what}: {error}"
                );
            }
        }
        // The limits leave a good atlas alone, and the count starts again with each file.
        let ok = atlas(
            "{}",
            &format!(r#"{{"k":"a","d":[{}]}}"#, repeat(r#"{"p":0}"#, MAX_DEFS)),
        );
        assert!(Atlas::read(&ok).is_ok());
        assert!(Atlas::read(&ok).is_ok());
    }
}
