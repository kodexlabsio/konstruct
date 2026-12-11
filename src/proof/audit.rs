//! Reading a proof and checking it: its structure, its id, its signature, that what it evaluates
//! is what its composed formula gives, that its sum tree aggregates to its result, and, for the
//! leaves a holder opens, that each belongs to the commitment and reproduces its share and its
//! filters.

use serde_json::{Map, Value as Json, json};

use super::expr::{self, Context, Expr, agree};
use super::sample;
use super::tree::{
    Hash, Kind, Node, Partial, Partials, Sibling, check_claim, climb, digest, hex, unhex,
    unhex_hash,
};
use super::value::{Leaf, SALT_LEN, Value};
use super::{Error, FORMAT_VERSION, canonical, sign};

pub const PROOF: &str = "konstruct-proof";
pub const REQUEST: &str = "konstruct-proof-request";
pub const OPENINGS: &str = "konstruct-proof-openings";

/// A thing a proof states that an audit cannot check on an opened row, with the kind of thing it
/// is. An auditor accepts a category by name, never the result formula, which is always derived.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Unchecked {
    /// `share` (no share is stated, or one that cannot be read), `filter` (one that cannot be
    /// read), `nested` (the share of an aggregate of an aggregate, which belongs to the inner
    /// step), or what the lineage says no row decides: `having`, `window`, `limit`, `distinct`,
    /// `condition`.
    pub category: String,
    pub text: String,
    /// The aggregate it is about, where it is about one.
    pub aggregate: Option<usize>,
}

impl Unchecked {
    fn new(category: &str, text: String, aggregate: Option<usize>) -> Unchecked {
        Unchecked {
            category: category.to_string(),
            text,
            aggregate,
        }
    }

    pub fn shown(&self) -> String {
        format!("[{}] {}", self.category, self.text)
    }
}

/// The formula a proof states, in the form it is evaluated.
pub struct Formula {
    pub kinds: Vec<Kind>,
    pub result_text: String,
    pub result: Expr,
    /// Whether the formula computes in floating point (a division, a root, a float cast): then
    /// the warehouse's values are within rounding of the evaluator's, and only then. The audit
    /// derives it from the composed formula, so the holder cannot ask for the tolerance.
    pub float: bool,
    /// Per aggregate, the text of its share and the share, where the proof states one that
    /// reads.
    pub shares: Vec<Option<(String, Expr)>>,
    pub predicates: Vec<(String, Expr)>,
    /// What the proof states about its rows that an auditor cannot evaluate: a share that is
    /// not stated or does not parse, a filter that does not parse. An audit does not pass over
    /// these unless the auditor accepts them.
    pub unchecked: Vec<Unchecked>,
}

fn field<'a>(json: &'a Json, path: &str) -> Result<&'a Json, Error> {
    let mut at = json;
    for part in path.split('.') {
        at = at
            .get(part)
            .ok_or_else(|| Error::new(format!("the proof has no '{path}'")))?;
    }
    Ok(at)
}

fn text<'a>(json: &'a Json, path: &str) -> Result<&'a str, Error> {
    field(json, path)?
        .as_str()
        .ok_or_else(|| Error::new(format!("'{path}' is not text")))
}

fn natural(json: &Json, path: &str) -> Result<u64, Error> {
    field(json, path)?
        .as_u64()
        .ok_or_else(|| Error::new(format!("'{path}' is not a whole number")))
}

fn hash_at(json: &Json, path: &str) -> Result<Hash, Error> {
    unhex_hash(text(json, path)?)
        .ok_or_else(|| Error::new(format!("'{path}' is not 64 hexadecimal digits")))
}

impl Formula {
    /// Reads the proof's `formula`. What it states that cannot be evaluated is listed in
    /// `unchecked`: the proof is still a sum tree, but an audit says what it did not check.
    pub fn read(formula: &Json) -> Result<Formula, Error> {
        let aggregates = formula
            .get("aggregates")
            .and_then(Json::as_array)
            .filter(|a| !a.is_empty())
            .ok_or_else(|| Error::new("the proof has no 'formula.aggregates'"))?;
        let mut kinds = Vec::new();
        let mut shares = Vec::new();
        let mut unchecked = Vec::new();
        for (i, aggregate) in aggregates.iter().enumerate() {
            let name = text(aggregate, "function")
                .map_err(|_| Error::new(format!("aggregate {i} has no function")))?;
            kinds.push(Kind::parse(name).ok_or_else(|| {
                Error::new(format!(
                    "aggregate {i} is {name}, which a proof cannot decompose"
                ))
            })?);
            let sql = aggregate
                .get("sql")
                .and_then(Json::as_str)
                .unwrap_or("")
                .to_string();
            shares.push(match aggregate.get("share").and_then(Json::as_str) {
                None => {
                    unchecked.push(Unchecked::new(
                        "share",
                        format!(
                            "aggregate {i} ({sql}) states no share of a row, so no row is checked for it"
                        ),
                        Some(i),
                    ));
                    None
                }
                Some(share) => match expr::parse(share) {
                    Ok(parsed) => Some((share.to_string(), parsed)),
                    Err(error) => {
                        unchecked.push(Unchecked::new(
                            "share",
                            format!(
                                "the share of aggregate {i} ({share}) cannot be evaluated: {error}"
                            ),
                            Some(i),
                        ));
                        None
                    }
                },
            });
        }
        let result_text = formula
            .get("result")
            .and_then(Json::as_str)
            .ok_or_else(|| Error::new("the proof has no 'formula.result'"))?
            .to_string();
        let result = expr::parse(&result_text)
            .map_err(|e| Error::new(format!("the result formula '{result_text}': {e}")))?;
        let mut used = Vec::new();
        result.aggregates(&mut used);
        if let Some(n) = used.iter().find(|n| **n >= kinds.len()) {
            return Err(Error::new(format!(
                "the result formula reads ${n}, but there are {} aggregates",
                kinds.len()
            )));
        }
        if result.reads_columns() {
            return Err(Error::new(
                "the result formula reads a column outside its aggregates",
            ));
        }
        let mut predicates = Vec::new();
        for item in formula
            .get("predicates")
            .and_then(Json::as_array)
            .into_iter()
            .flatten()
        {
            let Some(condition) = item.as_str() else {
                return Err(Error::new("a predicate is text"));
            };
            match expr::parse(condition) {
                Ok(parsed) => predicates.push((condition.to_string(), parsed)),
                Err(error) => {
                    unchecked.push(Unchecked::new(
                        "filter",
                        format!("the filter {condition} cannot be evaluated: {error}"),
                        None,
                    ));
                }
            }
        }
        Ok(Formula {
            kinds,
            result_text,
            result,
            float: formula
                .get("float")
                .and_then(Json::as_bool)
                .unwrap_or(false),
            shares,
            predicates,
            unchecked,
        })
    }

    /// The values of the aggregates a root's partials make.
    pub fn aggregates(partials: &Partials) -> Result<Vec<Value>, Error> {
        partials
            .iter()
            .map(|partial| partial.result().map(|(value, _)| value))
            .collect()
    }

    /// Whether a computed value may differ from a stated one by the rounding of floating point.
    pub fn loose(&self, computed: &Value) -> bool {
        self.float || matches!(computed, Value::Float(_))
    }

    /// The result the aggregates give.
    pub fn evaluate(&self, aggregates: &[Value]) -> Result<Value, Error> {
        self.result.eval(&Context {
            rows: &[],
            aggregates,
        })
    }

    /// What is wrong with a leaf, by recomputing its shares and its filters from its own rows.
    pub fn check_leaf(&self, leaf: &Leaf) -> Vec<String> {
        self.check_leaf_parts(
            leaf,
            &vec![true; self.shares.len()],
            &vec![true; self.predicates.len()],
        )
        .0
    }

    /// As `check_leaf`, for the shares and the predicates marked in `shares` and `predicates`;
    /// also which of them failed.
    pub fn check_leaf_parts(
        &self,
        leaf: &Leaf,
        shares: &[bool],
        predicates: &[bool],
    ) -> (Vec<String>, Vec<usize>, Vec<usize>) {
        let (mut problems, mut bad_shares, mut bad_predicates) =
            (Vec::new(), Vec::new(), Vec::new());
        let context = Context {
            rows: &leaf.rows,
            aggregates: &[],
        };
        for (i, (text, predicate)) in self.predicates.iter().enumerate() {
            if !predicates[i] {
                continue;
            }
            match predicate.eval(&context) {
                Ok(Value::Bool(true)) => {}
                Ok(other) => {
                    problems.push(format!(
                        "the filter {text} is {} for this row's values, so the row does not belong",
                        other.show()
                    ));
                    bad_predicates.push(i);
                }
                Err(error) => {
                    problems.push(format!("the filter {text} cannot be evaluated: {error}"));
                    bad_predicates.push(i);
                }
            }
        }
        for (i, share) in self.shares.iter().enumerate() {
            let (Some((text, expression)), true) = (share, shares[i]) else {
                continue;
            };
            let Some(stated) = leaf.shares.get(i) else {
                problems.push(format!("the leaf has no share {i}"));
                bad_shares.push(i);
                continue;
            };
            match expression.eval(&context) {
                Ok(computed) if agree(&computed, stated, self.loose(&computed)) => {}
                Ok(computed) => {
                    problems.push(format!(
                        "share {i} is {} but {text} gives {} over this row's values",
                        stated.show(),
                        computed.show()
                    ));
                    bad_shares.push(i);
                }
                Err(error) => {
                    problems.push(format!("share {i}, {text}, cannot be evaluated: {error}"));
                    bad_shares.push(i);
                }
            }
        }
        (problems, bad_shares, bad_predicates)
    }
}

/// The parts of a proof that checking reads, once its structure is known to be sound.
pub struct Proof {
    pub body: Json,
    pub id: Hash,
    pub root: Hash,
    pub leaves: u64,
    pub mass: u128,
    pub aggregate: Partials,
    pub formula: Formula,
}

/// Reads and checks the structure of a proof.
pub fn read(source: &str) -> Result<Proof, Error> {
    let body: Json = serde_json::from_str(source)
        .map_err(|e| Error::new(format!("the proof is not JSON: {e}")))?;
    if !body.is_object() {
        return Err(Error::new("the proof is not a JSON object"));
    }
    let format = self::text(&body, "format")?;
    if format != PROOF {
        return Err(Error::new(format!(
            "this is a '{format}', not a konstruct proof"
        )));
    }
    let version = natural(&body, "format_version")?;
    if version == 0 || version > FORMAT_VERSION {
        return Err(Error::new(format!(
            "the proof is format version {version}; this Konstruct reads versions 1 to {FORMAT_VERSION}"
        )));
    }
    for path in [
        "metric.name",
        "formula.composed",
        "formula.digest",
        "result.text",
        "code.commit",
    ] {
        self::text(&body, path)?;
    }
    field(&body, "result.value")?;
    // What the derivation reads must be there, or a proof could drop a condition to have nothing
    // to be held to.
    for path in ["formula.predicates", "lineage.conditions"] {
        let items = field(&body, path)?
            .as_array()
            .ok_or_else(|| Error::new(format!("'{path}' is not a list")))?;
        if items.iter().any(|item| !item.is_string()) {
            return Err(Error::new(format!("'{path}' is not a list of text")));
        }
    }
    let composed = text(&body, "formula.composed")?;
    let stated = text(&body, "formula.digest")?;
    if formula_digest(composed) != stated {
        return Err(Error::new(
            "the formula's digest is not the digest of its text: the proof was not made by Konstruct",
        ));
    }
    let formula = Formula::read(field(&body, "formula")?)?;
    if text(&body, "commitment.algorithm")? != "blake2b-256" {
        return Err(Error::new("the commitment's algorithm is not blake2b-256"));
    }
    let leaves = natural(&body, "commitment.leaves")?;
    if leaves == 0 {
        return Err(Error::new("the commitment holds no leaves"));
    }
    let mass = text(&body, "commitment.mass")?
        .parse::<u128>()
        .map_err(|_| Error::new("'commitment.mass' is not a whole number"))?;
    let partials = field(&body, "commitment.aggregate")?
        .as_array()
        .ok_or_else(|| Error::new("'commitment.aggregate' is not a list"))?;
    if partials.len() != formula.kinds.len() {
        return Err(Error::new(format!(
            "'commitment.aggregate' has {} entries for {} aggregates",
            partials.len(),
            formula.kinds.len()
        )));
    }
    let aggregate = formula
        .kinds
        .iter()
        .zip(partials)
        .map(|(kind, json)| Partial::from_json(*kind, json))
        .collect::<Result<Partials, _>>()?;
    Ok(Proof {
        id: hash_at(&body, "id")?,
        root: hash_at(&body, "commitment.root")?,
        leaves,
        mass,
        aggregate,
        formula,
        body,
    })
}

/// The id of a proof: a digest of its canonical body, without the id and the signature.
pub fn id_of(body: &Json) -> Hash {
    let mut bare = body.clone();
    if let Some(map) = bare.as_object_mut() {
        map.remove("id");
        map.remove("signature");
    }
    digest(&[b"konstruct-proof-id\0", canonical(&bare).as_bytes()])
}

/// The digest a proof states for its composed formula: a name for it, which the lockfile and the
/// facts of two builds use too, and which says nothing the formula's text does not.
pub fn formula_digest(composed: &str) -> String {
    format!(
        "blake2b-256:{}",
        hex(&digest(&[b"konstruct-formula\0", composed.as_bytes()]))
    )
}

/// A short name for a key that is safe to print where the key itself may be a secret: the start
/// of a digest of it.
pub fn fingerprint(key: &[u8]) -> String {
    hex(&digest(&[b"konstruct-key-fingerprint\0", key])[..8])
}

fn check(name: &'static str, status: &'static str, message: impl Into<String>) -> Json {
    json!({"name": name, "status": status, "message": message.into()})
}

fn report(checks: Vec<Json>, extra: Map<String, Json>) -> Json {
    let ok = checks.iter().all(|c| c["status"] != "fail");
    let mut map = extra;
    map.insert("ok".into(), Json::Bool(ok));
    map.insert("checks".into(), Json::Array(checks));
    Json::Object(map)
}

/// What an audit is asked to do beyond reading the proof.
#[derive(Default)]
pub struct Options<'a> {
    /// The public key (hex) the proof is expected to be signed by.
    pub expected_key: Option<&'a str>,
    /// The categories of what an auditor cannot evaluate that this audit passes by, and says so;
    /// `*` is every category. The result formula is never one: it is always derived.
    pub accept: &'a [String],
    /// The shares, filters and result formula that the composed formula and the lineage give,
    /// which the proof's own must equal: `{"aggregates": [{"function", "share"}], "result",
    /// "predicates"}`, each of share and result null where they cannot be derived.
    pub derived: Option<&'a Json>,
}

/// Checks a proof without any data: its structure, id, signature, that what it evaluates is
/// what its composed formula gives, and its sum tree.
pub fn audit(text: &str, options: &Options<'_>) -> Json {
    let proof = match read(text) {
        Ok(proof) => proof,
        Err(error) => {
            return report(vec![check("structure", "fail", error.0)], Map::new());
        }
    };
    let mut checks = vec![check(
        "structure",
        "pass",
        format!(
            "a version {} proof of {} over {} leaves",
            proof.body["format_version"],
            proof.body["metric"]["name"].as_str().unwrap_or("?"),
            proof.leaves
        ),
    )];
    let mut extra = Map::new();
    extra.insert("id".into(), Json::String(hex(&proof.id)));

    let id = id_of(&proof.body);
    checks.push(if id == proof.id {
        check(
            "id",
            "pass",
            format!("the contents match the id {}", hex(&id)),
        )
    } else {
        check(
            "id",
            "fail",
            format!(
                "the contents hash to {} but the proof says {}: it was changed after it was made",
                hex(&id),
                hex(&proof.id)
            ),
        )
    });

    checks.push(signature(&proof, options.expected_key, &mut extra));

    let (derivation, unchecked) = unchecked_of(&proof, options.derived);
    checks.push(derivation);
    checks.push(sum_tree(&proof));
    let (covered, accepted) = coverage(
        &unchecked,
        options.accept,
        proof.formula.shares.iter().flatten().count(),
        proof.formula.predicates.len(),
    );
    checks.push(covered);
    extra.insert("unchecked".into(), unchecked_json(&unchecked));
    if !accepted.is_empty() {
        extra.insert("accepted_unchecked".into(), json!(accepted));
    }
    extra.insert("leaves".into(), json!(proof.leaves));
    extra.insert("root".into(), Json::String(hex(&proof.root)));
    extra.insert("mass".into(), Json::String(proof.mass.to_string()));
    report(checks, extra)
}

/// The check that every share and filter an opened row is held to can be evaluated: it passes
/// only when nothing is left unchecked, or when the auditor accepted the category of what is.
/// Also what was accepted.
fn coverage(
    unchecked: &[Unchecked],
    accept: &[String],
    shares: usize,
    filters: usize,
) -> (Json, Vec<String>) {
    if unchecked.is_empty() {
        return (
            check(
                "recompute",
                "pass",
                format!(
                    "every share and filter is evaluated on an opened row: {shares} share(s) and {filters} filter(s)"
                ),
            ),
            Vec::new(),
        );
    }
    let everything = accept.iter().any(|a| a == "*");
    let (taken, left): (Vec<&Unchecked>, Vec<&Unchecked>) = unchecked
        .iter()
        .partition(|u| everything || accept.contains(&u.category));
    let list = |items: &[&Unchecked]| {
        items
            .iter()
            .map(|u| u.shown())
            .collect::<Vec<_>>()
            .join("; ")
    };
    let accepted: Vec<String> = taken.iter().map(|u| u.shown()).collect();
    if left.is_empty() {
        return (
            check(
                "recompute",
                "skip",
                format!(
                    "accepted without checking, as the auditor asked: {}; an opened row is checked against the commitment for these only",
                    list(&taken)
                ),
            ),
            accepted,
        );
    }
    let mut categories: Vec<&str> = left.iter().map(|u| u.category.as_str()).collect();
    categories.sort_unstable();
    categories.dedup();
    (
        check(
            "recompute",
            "fail",
            format!(
                "{} thing(s) cannot be checked against an opened row: {}. Pass --accept {} to accept exactly these categories",
                left.len(),
                list(&left),
                categories.join(",")
            ),
        ),
        accepted,
    )
}

fn unchecked_json(unchecked: &[Unchecked]) -> Json {
    Json::Array(
        unchecked
            .iter()
            .map(|u| json!({"category": u.category, "text": u.text}))
            .collect(),
    )
}

/// What the audit cannot check, from the derivation and from the formula the proof states, and
/// the derivation's own check. An aggregate of an aggregate has no share a row gives, and its
/// gap is of the `nested` category.
fn unchecked_of(proof: &Proof, derived: Option<&Json>) -> (Json, Vec<Unchecked>) {
    let (check, mut items) = derivation(proof, derived);
    let nested = |at: Option<usize>| {
        at.and_then(|i| derived?.get("aggregates")?.get(i)?.get("nested")?.as_bool())
            .unwrap_or(false)
    };
    for item in &proof.formula.unchecked {
        let mut item = item.clone();
        if item.category == "share" && nested(item.aggregate) {
            item.category = "nested".into();
            item.text = format!(
                "{}; its leaves are groups of rows, and the leaves themselves were not verified against the rows beneath them",
                item.text
            );
        }
        items.push(item);
    }
    (check, items)
}

/// Whether the shares, the filters and the result formula the proof evaluates are the ones its
/// composed formula and lineage give. Without a derivation, none is known, and the proof's own
/// are unchecked. Returns the check and what could not be derived.
fn derivation(proof: &Proof, derived: Option<&Json>) -> (Json, Vec<Unchecked>) {
    let Some(derived) = derived else {
        // Nothing to hold the proof's own shares, filters and result formula to is a failure,
        // not a pass: a proof is not audited by what it says of itself.
        return (
            check(
                "derivation",
                "fail",
                "the shares, filters and result formula could not be derived from the composed formula and the lineage, so nothing holds the proof's own to them",
            ),
            Vec::new(),
        );
    };
    let (problems, unchecked) = compare_derived(&proof.body["formula"], derived);
    if problems.is_empty() {
        (
            check(
                "derivation",
                "pass",
                format!(
                    "the shares, filters and result formula{} follow from the composed formula {}",
                    if unchecked.is_empty() {
                        ""
                    } else {
                        " that can be derived"
                    },
                    proof.body["formula"]["composed"].as_str().unwrap_or("?")
                ),
            ),
            unchecked,
        )
    } else {
        (check("derivation", "fail", problems.join("; ")), unchecked)
    }
}

/// How the proof's formula differs from what was derived, and what could not be derived.
pub fn compare_derived(stated: &Json, derived: &Json) -> (Vec<String>, Vec<Unchecked>) {
    let (mut problems, mut unchecked): (Vec<String>, Vec<Unchecked>) = (Vec::new(), Vec::new());
    let empty = Vec::new();
    let have = stated
        .get("aggregates")
        .and_then(Json::as_array)
        .unwrap_or(&empty);
    let want = derived
        .get("aggregates")
        .and_then(Json::as_array)
        .unwrap_or(&empty);
    if have.len() == want.len() {
        for (i, (have, want)) in have.iter().zip(want).enumerate() {
            let function = |json: &Json| {
                json.get("function")
                    .and_then(Json::as_str)
                    .map(str::to_string)
            };
            if function(have) != function(want) {
                problems.push(format!(
                    "aggregate {i} is {} but the composed formula has {}",
                    function(have).unwrap_or_default(),
                    function(want).unwrap_or_default()
                ));
            }
            let share = |json: &Json| json.get("share").and_then(Json::as_str).map(str::to_string);
            match (share(have), share(want)) {
                (Some(a), Some(b)) if a != b => problems.push(format!(
                    "the share of aggregate {i} is {a} but the composed formula gives {b}"
                )),
                (Some(a), None) => problems.push(format!(
                    "the share of aggregate {i}, {a}, is not one the composed formula gives"
                )),
                (None, Some(b)) => problems.push(format!(
                    "the share of aggregate {i} is left out where the composed formula gives {b}"
                )),
                _ => {}
            }
        }
    } else {
        problems.push(format!(
            "the proof has {} aggregates and the composed formula has {}",
            have.len(),
            want.len()
        ));
    }
    let strings = |json: &Json| -> Vec<String> {
        json.get("predicates")
            .and_then(Json::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(Json::as_str)
                    .map(str::to_string)
                    .collect()
            })
            .unwrap_or_default()
    };
    let (have_filters, want_filters) = (strings(stated), strings(derived));
    for filter in &have_filters {
        if !want_filters.contains(filter) {
            problems.push(format!(
                "the filter {filter} is not one the conditions give"
            ));
        }
    }
    for filter in &want_filters {
        if !have_filters.contains(filter) {
            problems.push(format!("the filter {filter} is left out of the proof"));
        }
    }
    let float = |json: &Json| json.get("float").and_then(Json::as_bool).unwrap_or(false);
    if float(stated) != float(derived) {
        problems.push(format!(
            "the proof says its values are {} but the composed formula computes in {}",
            if float(stated) {
                "floating point"
            } else {
                "exact decimals"
            },
            if float(derived) {
                "floating point"
            } else {
                "exact decimals"
            },
        ));
    }
    let result = |json: &Json| {
        json.get("result")
            .and_then(Json::as_str)
            .map(str::to_string)
    };
    match (result(stated), result(derived)) {
        (Some(a), Some(b)) if a != b => problems.push(format!(
            "the result is {a} but the composed formula gives {b}"
        )),
        (Some(_), None) => problems.push(
            "the result formula cannot be derived from the composed formula, and the result formula is never accepted unchecked"
                .to_string(),
        ),
        (None, _) => problems.push("the proof states no result formula".to_string()),
        _ => {}
    }
    for item in derived
        .get("unchecked")
        .and_then(Json::as_array)
        .unwrap_or(&empty)
    {
        match (
            item.get("category").and_then(Json::as_str),
            item.get("text").and_then(Json::as_str),
        ) {
            (Some(category), Some(text)) => {
                unchecked.push(Unchecked::new(category, text.to_string(), None));
            }
            _ => unchecked.push(Unchecked::new(
                "condition",
                item.as_str().unwrap_or("a condition").to_string(),
                None,
            )),
        }
    }
    // A name that reads as another (non-ASCII look-alikes, mixed scripts) is not accepted:
    // it would make a share or filter read one column and show another.
    for name in derived
        .get("suspicious")
        .and_then(Json::as_array)
        .unwrap_or(&empty)
        .iter()
        .filter_map(Json::as_str)
    {
        problems.push(format!(
            "the name {name} can be mistaken for another: it has characters that look like others or mixes scripts"
        ));
    }
    (problems, unchecked)
}

fn signature(proof: &Proof, expected: Option<&str>, extra: &mut Map<String, Json>) -> Json {
    // What the auditor expects is a public key, never printed: it may have been given where a
    // secret was meant, and what an error says ends up in logs.
    let expected = match expected.map(|key| unhex(key.trim()).filter(|k| k.len() == 32)) {
        Some(None) => {
            return check(
                "signature",
                "fail",
                "the expected signer is not a public key: 32 bytes as 64 hexadecimal digits",
            );
        }
        Some(Some(key)) => Some(key),
        None => None,
    };
    let Some(signature) = proof.body.get("signature") else {
        extra.insert("signed".into(), Json::Bool(false));
        return match expected {
            Some(_) => check(
                "signature",
                "fail",
                "the proof is not signed, and a signer was expected",
            ),
            None => check(
                "signature",
                "skip",
                "unsigned: the id only shows the contents were not damaged, since anyone can make one",
            ),
        };
    };
    let (Some(public), Some(value)) = (
        signature
            .get("public_key")
            .and_then(Json::as_str)
            .and_then(unhex),
        signature
            .get("signature")
            .and_then(Json::as_str)
            .and_then(unhex),
    ) else {
        return check(
            "signature",
            "fail",
            "the signature is malformed: a public key and a signature in hex",
        );
    };
    extra.insert("signed".into(), Json::Bool(true));
    extra.insert("public_key".into(), Json::String(hex(&public)));
    if let Err(error) = sign::verify(&public, &proof.id, &value) {
        return check("signature", "fail", error.0);
    }
    match expected {
        Some(key) if key != public => check(
            "signature",
            "fail",
            format!(
                "signed by {} (fingerprint {}) and not by the expected key (fingerprint {})",
                hex(&public),
                fingerprint(&public),
                fingerprint(&key)
            ),
        ),
        Some(_) => check(
            "signature",
            "pass",
            format!("signed by the expected key {}", hex(&public)),
        ),
        None => check(
            "signature",
            "pass",
            format!(
                "a valid ed25519 signature by {} (not compared with a key you trust)",
                hex(&public)
            ),
        ),
    }
}

fn sum_tree(proof: &Proof) -> Json {
    let outcome = || -> Result<String, String> {
        check_claim(&proof.aggregate, proof.mass, proof.leaves).map_err(|e| e.0)?;
        let values = Formula::aggregates(&proof.aggregate).map_err(|e| e.0)?;
        let computed = proof.formula.evaluate(&values).map_err(|e| e.0)?;
        let stated = Value::from_json(&proof.body["result"]["value"]).map_err(|e| e.0)?;
        // The warehouse's floats are not exact decimals; whether the result is one is a matter
        // of how it is computed, which the audit derives, not of how the author wrote it.
        if agree(&computed, &stated, proof.formula.loose(&computed)) {
            Ok(format!(
                "the root aggregates ({}) to {} = {}",
                values
                    .iter()
                    .map(Value::show)
                    .collect::<Vec<_>>()
                    .join(", "),
                proof.formula.result_text,
                stated.show()
            ))
        } else {
            Err(format!(
                "the committed rows aggregate to {} but the proof states {}",
                computed.show(),
                stated.show()
            ))
        }
    };
    match outcome() {
        Ok(message) => check("aggregate", "pass", message),
        Err(message) => check("aggregate", "fail", message),
    }
}

/// A request for openings: which proof, how many leaves and how many points of the total, and
/// the auditor's seed. The points are not asked for where the total weighs nothing.
pub fn request(
    proof: &str,
    leaf_sample: u64,
    unit_sample: u64,
    seed: &[u8],
) -> Result<Json, Error> {
    let proof = read(proof)?;
    if !(sample::MIN_SEED..=sample::MAX_SEED).contains(&seed.len()) {
        return Err(Error::new(format!(
            "a seed is {} to {} bytes",
            sample::MIN_SEED,
            sample::MAX_SEED
        )));
    }
    if leaf_sample.max(unit_sample) > sample::MAX_SAMPLE {
        return Err(Error::new(format!(
            "a sample of more than {} is refused",
            sample::MAX_SAMPLE
        )));
    }
    if leaf_sample == 0 && unit_sample == 0 {
        return Err(Error::new("a sample is at least one leaf or one point"));
    }
    Ok(json!({
        "format": REQUEST,
        "format_version": FORMAT_VERSION,
        "proof": hex(&proof.id),
        "root": hex(&proof.root),
        "leaves": proof.leaves,
        "mass": proof.mass.to_string(),
        "leaf_sample": leaf_sample.min(proof.leaves),
        "unit_sample": if proof.mass == 0 { 0 } else { unit_sample },
        "seed": hex(seed),
    }))
}

/// What a request asks for: leaves chosen uniformly, and points of the total mass.
#[derive(Debug)]
pub struct Wanted {
    pub leaves: Vec<u64>,
    pub points: Vec<u128>,
}

/// Reads a request, refusing what would make the reader allocate or loop without bound, and
/// works out what it asks for.
pub fn requested(request: &Json) -> Result<Wanted, Error> {
    if text(request, "format")? != REQUEST {
        return Err(Error::new("this is not a sample request"));
    }
    let seed = unhex(text(request, "seed")?).ok_or_else(|| Error::new("the seed is not hex"))?;
    if !(sample::MIN_SEED..=sample::MAX_SEED).contains(&seed.len()) {
        return Err(Error::new(format!(
            "the seed is {} bytes, where a request's is {} to {}",
            seed.len(),
            sample::MIN_SEED,
            sample::MAX_SEED
        )));
    }
    let root = hash_at(request, "root")?;
    let leaves = natural(request, "leaves")?;
    let leaf_sample = natural(request, "leaf_sample")?;
    let unit_sample = natural(request, "unit_sample")?;
    if leaf_sample.max(unit_sample) > sample::MAX_SAMPLE {
        return Err(Error::new(format!(
            "the request asks for more than the {} a sample is limited to",
            sample::MAX_SAMPLE
        )));
    }
    let mass = text(request, "mass")?
        .parse::<u128>()
        .map_err(|_| Error::new("the request's mass is not a whole number"))?;
    // A request names how its points are drawn: independently (the default, and every request
    // `konstruct audit` writes) or at a fixed interval, as monetary unit sampling draws them.
    let points = match request.get("selection").and_then(Json::as_str) {
        None | Some("random") => sample::points(&seed, &root, mass, unit_sample),
        Some("systematic") => sample::systematic(&seed, &root, mass, unit_sample),
        Some(other) => {
            return Err(Error::new(format!(
                "the request draws its points by '{other}', which is not a selection this reads"
            )));
        }
    };
    Ok(Wanted {
        leaves: sample::indices(&seed, &root, leaves, leaf_sample),
        points,
    })
}

/// Checks the openings of a request against a proof: each leaf against the commitment, and
/// against the formula where the proof can recompute it.
pub fn check_openings(
    proof_text: &str,
    request_text: &str,
    openings_text: &str,
    options: &Options<'_>,
) -> Json {
    let parse = |what: &str, text: &str| {
        serde_json::from_str::<Json>(text)
            .map_err(|e| Error::new(format!("the {what} is not JSON: {e}")))
    };
    match openings(proof_text, request_text, openings_text, options, &parse) {
        Ok(report) => report,
        Err(error) => report(vec![check("openings", "fail", error.0)], Map::new()),
    }
}

fn openings(
    proof_text: &str,
    request_text: &str,
    openings_text: &str,
    options: &Options<'_>,
    parse: &dyn Fn(&str, &str) -> Result<Json, Error>,
) -> Result<Json, Error> {
    let proof = read(proof_text)?;
    let request = parse("sample request", request_text)?;
    let given = parse("openings", openings_text)?;
    let mut checks = Vec::new();
    if hex(&proof.id) != text(&request, "proof")? || hex(&proof.root) != text(&request, "root")? {
        return Err(Error::new("the sample request is for another proof"));
    }
    if natural(&request, "leaves")? != proof.leaves
        || text(&request, "mass")? != proof.mass.to_string()
    {
        return Err(Error::new(
            "the sample request counts the leaves or their mass differently from the proof",
        ));
    }
    if text(&given, "format")? != OPENINGS {
        return Err(Error::new("this is not a file of openings"));
    }
    if given.get("request") != Some(&request) {
        return Err(Error::new(
            "the openings answer another request than the one issued",
        ));
    }
    let wanted = requested(&request)?;
    let keyed = |list: &str, key: &str| -> Result<std::collections::BTreeMap<u64, &Json>, Error> {
        let mut map = std::collections::BTreeMap::new();
        for entry in given
            .get(list)
            .and_then(Json::as_array)
            .map(Vec::as_slice)
            .unwrap_or_default()
        {
            map.insert(natural(entry, key)?, entry);
        }
        Ok(map)
    };
    let by_index = keyed("openings", "index")?;
    let by_slot = keyed("units", "slot")?;
    let missing_leaves: Vec<String> = wanted
        .leaves
        .iter()
        .filter(|i| !by_index.contains_key(i))
        .map(u64::to_string)
        .collect();
    let missing_points: Vec<String> = (0..wanted.points.len() as u64)
        .filter(|i| !by_slot.contains_key(i))
        .map(|i| i.to_string())
        .collect();
    let asked = wanted.leaves.len() + wanted.points.len();
    checks.push(if missing_leaves.is_empty() && missing_points.is_empty() {
        check(
            "sample",
            "pass",
            format!(
                "all {} requested leaves and {} points of the total are opened",
                wanted.leaves.len(),
                wanted.points.len()
            ),
        )
    } else {
        let mut parts = Vec::new();
        if !missing_leaves.is_empty() {
            parts.push(format!("leaves {}", missing_leaves.join(", ")));
        }
        if !missing_points.is_empty() {
            parts.push(format!("points {}", missing_points.join(", ")));
        }
        check(
            "sample",
            "fail",
            format!(
                "{} were asked for and not opened: a request that goes unanswered is a failure",
                parts.join(" and ")
            ),
        )
    });
    let mut failures = missing_leaves.len() + missing_points.len();
    let mut recomputed = 0usize;
    let mut on_path = 0usize;
    let mut problems_found: Vec<Json> = Vec::new();
    let mut settle = |label: String, outcome: Result<Leaf, Error>| match outcome {
        Ok(leaf) => {
            on_path += 1;
            let problems = proof.formula.check_leaf(&leaf);
            if problems.is_empty() {
                recomputed += 1;
            } else {
                failures += 1;
                for problem in problems {
                    problems_found.push(check("recompute", "fail", format!("{label}: {problem}")));
                }
            }
        }
        Err(error) => {
            failures += 1;
            problems_found.push(check("path", "fail", format!("{label}: {}", error.0)));
        }
    };
    for index in &wanted.leaves {
        if let Some(entry) = by_index.get(index) {
            settle(
                format!("leaf {index}"),
                open_one(&proof, *index, entry, None),
            );
        }
    }
    for (slot, point) in wanted.points.iter().enumerate() {
        if let Some(entry) = by_slot.get(&(slot as u64)) {
            let outcome = natural(entry, "index")
                .and_then(|index| open_one(&proof, index, entry, Some(*point)));
            settle(format!("point {slot}"), outcome);
        }
    }
    if on_path > 0 {
        checks.push(check(
            "path",
            "pass",
            format!("{on_path} opened leaves lead to the committed root and its aggregates"),
        ));
    }
    if recomputed > 0 {
        checks.push(check(
            "recompute",
            "pass",
            format!(
                "{recomputed} opened leaves: the shares and filters that can be evaluated hold on their own rows"
            ),
        ));
    }
    let (_, unchecked) = unchecked_of(&proof, options.derived);
    if !unchecked.is_empty() {
        checks.push(coverage(&unchecked, options.accept, 0, 0).0);
    }
    checks.extend(problems_found);
    let mut extra = Map::new();
    extra.insert("sample".into(), json!(wanted.leaves.len()));
    extra.insert("points".into(), json!(wanted.points.len()));
    extra.insert("asked".into(), json!(asked));
    extra.insert("leaves".into(), json!(proof.leaves));
    extra.insert("failures".into(), json!(failures));
    extra.insert("recomputed".into(), json!(recomputed));
    extra.insert(
        "soundness".into(),
        soundness(
            proof.leaves,
            wanted.leaves.len() as u64,
            wanted.points.len() as u64,
            proof.mass,
            stated_magnitude(&proof.body),
        ),
    );
    Ok(report(checks, extra))
}

/// The leaf an opening holds, if its path leads to the commitment and, for a point of the
/// total, if it is the leaf that covers the point.
pub fn open_one(
    proof: &Proof,
    index: u64,
    entry: &Json,
    point: Option<u128>,
) -> Result<Leaf, Error> {
    let leaf = Leaf::from_json(field(entry, "leaf")?)?;
    if leaf.salt.len() != SALT_LEN {
        return Err(Error::new(
            "the leaf has no salt, so it is not a committed leaf",
        ));
    }
    let node = Node::of_leaf(&proof.formula.kinds, &leaf)?;
    let path = field(entry, "path")?
        .as_array()
        .ok_or_else(|| Error::new("the path is not a list"))?
        .iter()
        .map(|step| {
            let partials = field(step, "partials")?
                .as_array()
                .ok_or_else(|| Error::new("a sibling's partials are a list"))?
                .iter()
                .zip(&proof.formula.kinds)
                .map(|(json, kind)| Partial::from_json(*kind, json))
                .collect::<Result<Partials, _>>()?;
            Ok(Sibling {
                hash: hash_at(step, "hash")?,
                partials,
                mass: text(step, "mass")?
                    .parse::<u128>()
                    .map_err(|_| Error::new("a sibling's mass is a whole number"))?,
            })
        })
        .collect::<Result<Vec<_>, Error>>()?;
    let climbed = climb(node, index, proof.leaves, &path)?;
    if climbed.sealed != proof.root {
        return Err(Error::new(
            "its path does not lead to the committed root: the row, its share or the path was changed",
        ));
    }
    if climbed.root.partials != proof.aggregate || climbed.root.mass != proof.mass {
        return Err(Error::new(
            "its path leads to the root but to different aggregates than the proof states",
        ));
    }
    if let Some(point) = point {
        climbed.covers(point)?;
    }
    Ok(leaf)
}

/// What a sample is worth. Of `n` leaves chosen uniformly, the chance of missing `k` bad
/// leaves; of `m` points chosen in the total, the chance of missing a wrong part that is a given
/// fraction of it.
/// The size of the number a proof states, as a float, where it is a number.
fn stated_magnitude(body: &Json) -> Option<f64> {
    let value = Value::from_json(&body["result"]["value"]).ok()?;
    let (number, _) = value.number()?;
    Some(number.to_f64().abs())
}

/// How many times the result the total mass is, or None where the result is 0. A large ratio
/// means rows that cancel (or large rows next to a small result), which dilute the draws by
/// amount: they find a node that states a given fraction of the mass, which is a small part of
/// the result.
pub const LARGE_MASS_RATIO: f64 = 10.0;

pub fn soundness(leaves: u64, n: u64, m: u64, mass: u128, result: Option<f64>) -> Json {
    let mut ks: Vec<u64> = [
        1,
        leaves.div_ceil(1000),
        leaves.div_ceil(100),
        leaves.div_ceil(20),
        leaves.div_ceil(10),
    ]
    .into_iter()
    .filter(|k| *k >= 1 && *k <= leaves)
    .collect();
    ks.sort_unstable();
    ks.dedup();
    let rows: Vec<Json> = ks
        .iter()
        .map(|k| {
            json!({
                "bad": k,
                "miss": sample::miss_probability(leaves, *k, n),
                "bound": (1.0 - *k as f64 / leaves as f64).powf(n as f64),
            })
        })
        .collect();
    let units: Vec<Json> = [0.001, 0.01, 0.05, 0.1]
        .iter()
        .map(|f| json!({"fraction": f, "bound": sample::units_miss_bound(*f, m)}))
        .collect();
    let ratio = result
        .filter(|size| *size > 0.0)
        .map(|size| mass as f64 / 1e6 / size);
    json!({"sample": n, "leaves": leaves, "rows": rows, "points": m, "units": units,
           "mass": mass.to_string(), "mass_ratio": ratio,
           "mass_is_large": ratio.is_none_or(|r| r > LARGE_MASS_RATIO)})
}
