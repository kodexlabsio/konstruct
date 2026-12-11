//! JSON read strictly: an object that gives a key twice is refused at any depth. A reader that kept
//! the first or the last of two keys would read a file one way while another reader reads it the
//! other, so a record could show one figure to one verifier and another to the next.

use serde::de::{self, Deserialize, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Number, Value};

use super::Error;

struct Strict(Value);

impl<'de> Deserialize<'de> for Strict {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_any(StrictVisitor).map(Strict)
    }
}

struct StrictVisitor;

impl<'de> Visitor<'de> for StrictVisitor {
    type Value = Value;

    fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("a JSON value")
    }

    fn visit_bool<E>(self, v: bool) -> Result<Value, E> {
        Ok(Value::Bool(v))
    }

    fn visit_i64<E>(self, v: i64) -> Result<Value, E> {
        Ok(Value::Number(v.into()))
    }

    fn visit_u64<E>(self, v: u64) -> Result<Value, E> {
        Ok(Value::Number(v.into()))
    }

    fn visit_f64<E: de::Error>(self, v: f64) -> Result<Value, E> {
        Number::from_f64(v)
            .map(Value::Number)
            .ok_or_else(|| E::custom("a number that is not finite"))
    }

    fn visit_str<E>(self, v: &str) -> Result<Value, E> {
        Ok(Value::String(v.to_owned()))
    }

    fn visit_string<E>(self, v: String) -> Result<Value, E> {
        Ok(Value::String(v))
    }

    fn visit_unit<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }

    fn visit_none<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Value, A::Error> {
        let mut items = Vec::new();
        while let Some(Strict(item)) = seq.next_element()? {
            items.push(item);
        }
        Ok(Value::Array(items))
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Value, A::Error> {
        let mut out = Map::new();
        while let Some(key) = map.next_key::<String>()? {
            if out.contains_key(&key) {
                return Err(de::Error::custom(format!(
                    "the key {:?} is given twice",
                    key.chars().take(40).collect::<String>()
                )));
            }
            let Strict(value) = map.next_value()?;
            out.insert(key, value);
        }
        Ok(Value::Object(out))
    }
}

/// `bytes` as JSON, refusing a key given twice in any object. serde_json's own limit on nesting
/// applies, so a file nested deeply is refused, not a crash.
///
/// # Errors
///
/// [`Error::Malformed`], naming `what`, for bytes that are not JSON or give a key twice.
pub fn parse(bytes: &[u8], what: &str) -> Result<Value, Error> {
    serde_json::from_slice::<Strict>(bytes)
        .map(|Strict(value)| value)
        .map_err(|e| Error::Malformed(format!("{what} is not JSON as Konstruct writes it: {e}")))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_key_given_twice_is_refused_at_any_depth() {
        assert!(parse(br#"{"a": 1, "b": [{"c": 2}]}"#, "x").is_ok());
        let error = parse(br#"{"a": 1, "a": 2}"#, "x").unwrap_err();
        assert!(error.to_string().contains("given twice"), "{error}");
        assert!(parse(br#"{"a": [{"c": 1, "c": 1}]}"#, "x").is_err());
        assert!(parse(br#"{"a": {"b": {"c": 1, "d": 2, "c": 3}}}"#, "x").is_err());
    }

    #[test]
    fn deep_nesting_and_junk_are_refused_not_a_crash() {
        let deep = "[".repeat(100_000);
        assert!(parse(deep.as_bytes(), "x").is_err());
        assert!(parse(b"{\"a\": 1} trailing", "x").is_err());
        assert!(parse(b"\xff\xfe", "x").is_err());
    }
}
