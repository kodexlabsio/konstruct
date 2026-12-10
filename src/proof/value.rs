//! The values a proof is made of, and their canonical byte encoding.
//!
//! Every cell of a source row and every share is one of these. The encoding is the one the
//! Merkle leaves are hashed from, so two machines that hold the same row hold the same bytes:
//! numbers are normalised (`1.50` and `1.5` are one value), columns are sorted by name, and the
//! type of a value is part of it (the integer `1` and the float `1.0` are different values).

use std::cmp::Ordering;
use std::collections::BTreeMap;

use serde_json::{Map, Number, Value as Json};

use super::Error;

/// An exact decimal number: `mantissa / 10^scale`, with no trailing zero in the fraction.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Dec {
    pub mantissa: i128,
    pub scale: u32,
}

/// The most digits after the point a decimal holds, which keeps products in 128 bits.
pub const MAX_SCALE: u32 = 36;
/// The largest exponent of a decimal in scientific notation that is read.
const MAX_EXPONENT: u32 = 80;

impl Dec {
    pub const ZERO: Dec = Dec {
        mantissa: 0,
        scale: 0,
    };

    pub fn int(value: i128) -> Dec {
        Dec {
            mantissa: value,
            scale: 0,
        }
    }

    pub fn normalised(mut mantissa: i128, mut scale: u32) -> Dec {
        if mantissa == 0 {
            return Dec::ZERO;
        }
        while scale > 0 && mantissa % 10 == 0 {
            mantissa /= 10;
            scale -= 1;
        }
        Dec { mantissa, scale }
    }

    /// Reads `-12.340`, `7`, `+.5` or `1.5e-3`.
    pub fn parse(text: &str) -> Result<Dec, Error> {
        let bad = || Error::new(format!("'{text}' is not a decimal number"));
        let text = text.trim();
        let (body, exponent) = match text.find(['e', 'E']) {
            Some(at) => (
                &text[..at],
                text[at + 1..].parse::<i32>().map_err(|_| bad())?,
            ),
            None => (text, 0),
        };
        // A decimal holds 38 digits and 36 places, so no exponent beyond this means a number it
        // can hold; one that is huge must not make the shifts below loop for as long as it says.
        if exponent.unsigned_abs() > MAX_EXPONENT {
            return Err(Error::new(format!("'{text}' has an exponent out of range")));
        }
        let (negative, digits) = match body.as_bytes().first() {
            Some(b'-') => (true, &body[1..]),
            Some(b'+') => (false, &body[1..]),
            _ => (false, body),
        };
        let (whole, fraction) = digits.split_once('.').unwrap_or((digits, ""));
        if whole.is_empty() && fraction.is_empty() {
            return Err(bad());
        }
        if !whole
            .bytes()
            .chain(fraction.bytes())
            .all(|b| b.is_ascii_digit())
        {
            return Err(bad());
        }
        let mut mantissa: i128 = 0;
        for byte in whole.bytes().chain(fraction.bytes()) {
            mantissa = mantissa
                .checked_mul(10)
                .and_then(|m| m.checked_add(i128::from(byte - b'0')))
                .ok_or_else(|| Error::new(format!("'{text}' has too many digits")))?;
        }
        let mut scale = i64::try_from(fraction.len()).map_err(|_| bad())? - i64::from(exponent);
        while scale < 0 {
            mantissa = mantissa
                .checked_mul(10)
                .ok_or_else(|| Error::new(format!("'{text}' is too large")))?;
            scale += 1;
        }
        let scale = u32::try_from(scale).map_err(|_| bad())?;
        if scale > MAX_SCALE {
            return Err(Error::new(format!("'{text}' has too many decimals")));
        }
        Ok(Dec::normalised(
            if negative { -mantissa } else { mantissa },
            scale,
        ))
    }

    /// The absolute value in millionths, rounded up, which is how much of a metric's total a
    /// share is worth when an auditor draws from the total by amount.
    pub fn mills(self) -> Result<u128, Error> {
        let too_large = || Error::new("an amount is too large to weigh");
        let magnitude = self.mantissa.unsigned_abs();
        if self.scale <= 6 {
            magnitude
                .checked_mul(10u128.pow(6 - self.scale))
                .ok_or_else(too_large)
        } else {
            let divisor = 10u128.pow(self.scale - 6);
            Ok(magnitude / divisor + u128::from(!magnitude.is_multiple_of(divisor)))
        }
    }

    /// The number as text, which `parse` reads back.
    pub fn text(self) -> String {
        if self.scale == 0 {
            return self.mantissa.to_string();
        }
        let digits = self.mantissa.unsigned_abs().to_string();
        let sign = if self.mantissa < 0 { "-" } else { "" };
        let scale = self.scale as usize;
        if digits.len() > scale {
            let (whole, fraction) = digits.split_at(digits.len() - scale);
            format!("{sign}{whole}.{fraction}")
        } else {
            format!("{sign}0.{}{digits}", "0".repeat(scale - digits.len()))
        }
    }

    fn lift(self, scale: u32) -> Option<i128> {
        let mut mantissa = self.mantissa;
        for _ in self.scale..scale {
            mantissa = mantissa.checked_mul(10)?;
        }
        Some(mantissa)
    }

    pub fn plus(self, other: Dec) -> Result<Dec, Error> {
        let scale = self.scale.max(other.scale);
        let overflow = || Error::new("a sum is too large for 128 bits");
        let sum = self
            .lift(scale)
            .and_then(|a| other.lift(scale).and_then(|b| a.checked_add(b)))
            .ok_or_else(overflow)?;
        Ok(Dec::normalised(sum, scale))
    }

    pub fn negated(self) -> Dec {
        Dec {
            mantissa: -self.mantissa,
            scale: self.scale,
        }
    }

    pub fn to_f64(self) -> f64 {
        self.text().parse().unwrap_or(f64::NAN)
    }

    pub fn is_zero(self) -> bool {
        self.mantissa == 0
    }

    pub fn compare(self, other: Dec) -> Ordering {
        let scale = self.scale.max(other.scale);
        match (self.lift(scale), other.lift(scale)) {
            (Some(a), Some(b)) => a.cmp(&b),
            _ => self
                .to_f64()
                .partial_cmp(&other.to_f64())
                .unwrap_or(Ordering::Equal),
        }
    }
}

/// One cell, or one share.
#[derive(Clone, Debug)]
pub enum Value {
    Null,
    Bool(bool),
    /// An exact number: an integer or a decimal.
    Num(Dec),
    /// An inexact number, as the warehouse's floating-point types hold it.
    Float(f64),
    Text(String),
    /// A value of another kind, held as the text the warehouse prints it as: a date, a time, a
    /// timestamp, bytes in hex.
    Typed(String, String),
}

impl PartialEq for Value {
    fn eq(&self, other: &Value) -> bool {
        self.canonical() == other.canonical()
    }
}

/// A float the way the encoding holds it: negative zero is zero and every NaN is one NaN.
fn canonical_float(value: f64) -> f64 {
    if value == 0.0 {
        0.0
    } else if value.is_nan() {
        f64::NAN
    } else {
        value
    }
}

impl Value {
    pub fn int(value: i128) -> Value {
        Value::Num(Dec::int(value))
    }

    /// The value as a number, for arithmetic: exact for `Num`, inexact for `Float`.
    pub fn number(&self) -> Option<(Dec, bool)> {
        match self {
            Value::Num(dec) => Some((*dec, false)),
            Value::Float(f) if f.is_finite() => {
                Dec::parse(&format!("{f:e}")).ok().map(|dec| (dec, true))
            }
            _ => None,
        }
    }

    /// The canonical bytes of the value, appended to `out`.
    pub fn encode(&self, out: &mut Vec<u8>) {
        match self {
            Value::Null => out.push(0x00),
            Value::Bool(false) => out.push(0x01),
            Value::Bool(true) => out.push(0x02),
            Value::Num(dec) => encode_dec(*dec, 0x03, out),
            Value::Float(f) => {
                out.push(0x04);
                out.extend_from_slice(&canonical_float(*f).to_bits().to_le_bytes());
            }
            Value::Text(text) => {
                out.push(0x05);
                encode_text(text, out);
            }
            Value::Typed(kind, text) => {
                out.push(0x06);
                encode_text(kind, out);
                encode_text(text, out);
            }
        }
    }

    fn canonical(&self) -> Vec<u8> {
        let mut out = Vec::new();
        self.encode(&mut out);
        out
    }

    /// How two values order, where they can: numbers by value, text and typed text of one kind
    /// by their bytes.
    pub fn order(&self, other: &Value) -> Option<Ordering> {
        match (self, other) {
            (Value::Num(a), Value::Num(b)) => Some(a.compare(*b)),
            (Value::Float(_) | Value::Num(_), Value::Float(_) | Value::Num(_)) => {
                let (a, b) = (self.float()?, other.float()?);
                a.partial_cmp(&b)
            }
            (Value::Text(a), Value::Text(b)) => Some(a.as_bytes().cmp(b.as_bytes())),
            (Value::Typed(k, a), Value::Typed(l, b)) if k == l => {
                Some(a.as_bytes().cmp(b.as_bytes()))
            }
            (Value::Bool(a), Value::Bool(b)) => Some(a.cmp(b)),
            _ => None,
        }
    }

    fn float(&self) -> Option<f64> {
        match self {
            Value::Num(dec) => Some(dec.to_f64()),
            Value::Float(f) => Some(*f),
            _ => None,
        }
    }

    /// The value as JSON: what a leaf in a data file or an opening holds.
    pub fn to_json(&self) -> Json {
        match self {
            Value::Null => Json::Null,
            Value::Bool(b) => Json::Bool(*b),
            Value::Num(dec) if dec.scale == 0 && i64::try_from(dec.mantissa).is_ok() => {
                Json::from(dec.mantissa as i64)
            }
            Value::Num(dec) => tagged("dec", &dec.text()),
            Value::Float(f) => match Number::from_f64(canonical_float(*f)) {
                Some(number) => Json::Number(number),
                None => tagged("float", &format!("{f}")),
            },
            Value::Text(text) => Json::String(text.clone()),
            Value::Typed(kind, text) => tagged(kind, text),
        }
    }

    /// Reads a value as `to_json` writes it, or as the Python side passes it: JSON null, true,
    /// false, an integer, a float, a string, or `{"t": kind, "v": text}`.
    pub fn from_json(json: &Json) -> Result<Value, Error> {
        Ok(match json {
            Json::Null => Value::Null,
            Json::Bool(b) => Value::Bool(*b),
            Json::Number(n) => {
                if let Some(i) = n.as_i64() {
                    Value::int(i128::from(i))
                } else if let Some(u) = n.as_u64() {
                    Value::int(i128::from(u))
                } else {
                    Value::Float(n.as_f64().unwrap_or(f64::NAN))
                }
            }
            Json::String(text) => Value::Text(text.clone()),
            Json::Object(map) => {
                let kind = map.get("t").and_then(Json::as_str);
                let text = map.get("v").and_then(Json::as_str);
                match (kind, text, map.len()) {
                    (Some("dec"), Some(text), 2) => Value::Num(Dec::parse(text)?),
                    (Some("float"), Some(text), 2) => Value::Float(match text {
                        "NaN" => f64::NAN,
                        "inf" => f64::INFINITY,
                        "-inf" => f64::NEG_INFINITY,
                        other => other
                            .parse()
                            .map_err(|_| Error::new(format!("'{other}' is not a float")))?,
                    }),
                    (Some(kind), Some(text), 2) => Value::Typed(kind.to_string(), text.to_string()),
                    _ => return Err(Error::new("a value object is {\"t\": kind, \"v\": text}")),
                }
            }
            Json::Array(_) => return Err(Error::new("a cell cannot be a list")),
        })
    }

    /// The value as the proof's text shows it.
    pub fn show(&self) -> String {
        match self {
            Value::Null => "NULL".to_string(),
            Value::Bool(b) => b.to_string(),
            Value::Num(dec) => dec.text(),
            Value::Float(f) => format!("{f}"),
            Value::Text(text) | Value::Typed(_, text) => text.clone(),
        }
    }
}

fn tagged(kind: &str, text: &str) -> Json {
    let mut map = Map::new();
    map.insert("t".to_string(), Json::String(kind.to_string()));
    map.insert("v".to_string(), Json::String(text.to_string()));
    Json::Object(map)
}

fn encode_dec(dec: Dec, tag: u8, out: &mut Vec<u8>) {
    out.push(tag);
    out.push(dec.scale as u8);
    out.extend_from_slice(&dec.mantissa.to_be_bytes());
}

/// A length, as a LEB128 integer.
pub fn varint(mut value: u64, out: &mut Vec<u8>) {
    loop {
        let byte = (value & 0x7f) as u8;
        value >>= 7;
        if value == 0 {
            out.push(byte);
            return;
        }
        out.push(byte | 0x80);
    }
}

fn encode_text(text: &str, out: &mut Vec<u8>) {
    varint(text.len() as u64, out);
    out.extend_from_slice(text.as_bytes());
}

/// A number in a sum, with whether any term of it was inexact.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Acc {
    pub value: Dec,
    pub inexact: bool,
}

impl Acc {
    pub fn encode(self, out: &mut Vec<u8>) {
        out.push(u8::from(self.inexact));
        encode_dec(self.value, 0x03, out);
    }
}

/// One row of a source table: the relation's name and its cells by column name.
#[derive(Clone, Debug, PartialEq)]
pub struct SourceRow {
    pub relation: String,
    pub values: BTreeMap<String, Value>,
}

impl SourceRow {
    pub fn encode(&self, out: &mut Vec<u8>) {
        encode_text(&self.relation, out);
        varint(self.values.len() as u64, out);
        for (name, value) in &self.values {
            encode_text(name, out);
            value.encode(out);
        }
    }

    pub fn to_json(&self) -> Json {
        let mut values = Map::new();
        for (name, value) in &self.values {
            values.insert(name.clone(), value.to_json());
        }
        let mut map = Map::new();
        map.insert("relation".to_string(), Json::String(self.relation.clone()));
        map.insert("values".to_string(), Json::Object(values));
        Json::Object(map)
    }

    pub fn from_json(json: &Json) -> Result<SourceRow, Error> {
        let map = json
            .as_object()
            .ok_or_else(|| Error::new("a source row is an object"))?;
        let relation = map
            .get("relation")
            .and_then(Json::as_str)
            .ok_or_else(|| Error::new("a source row names its relation"))?;
        let cells = map
            .get("values")
            .and_then(Json::as_object)
            .ok_or_else(|| Error::new("a source row has values"))?;
        let mut values = BTreeMap::new();
        for (name, cell) in cells {
            values.insert(name.clone(), Value::from_json(cell)?);
        }
        Ok(SourceRow {
            relation: relation.to_string(),
            values,
        })
    }
}

/// One leaf of the commitment: the source rows that make up one input row of the step that
/// computes the metric, and that input row's share of each aggregate, with a salt that blinds it:
/// the leaf's hash is of the salt and the rows, so a node beside an opened one cannot be
/// confirmed by guessing the row.
#[derive(Clone, Debug, PartialEq)]
pub struct Leaf {
    pub rows: Vec<SourceRow>,
    pub shares: Vec<Value>,
    /// 32 random bytes, or empty for a leaf not yet blinded.
    pub salt: Vec<u8>,
}

/// The bytes of a leaf's salt.
pub const SALT_LEN: usize = 32;

impl Leaf {
    /// The canonical bytes: the rows in byte order, then the shares.
    pub fn encode(&self) -> Vec<u8> {
        let mut rows: Vec<Vec<u8>> = self
            .rows
            .iter()
            .map(|row| {
                let mut bytes = Vec::new();
                row.encode(&mut bytes);
                bytes
            })
            .collect();
        rows.sort();
        let mut out = vec![b'L'];
        varint(self.salt.len() as u64, &mut out);
        out.extend_from_slice(&self.salt);
        varint(rows.len() as u64, &mut out);
        for row in &rows {
            out.extend_from_slice(row);
        }
        varint(self.shares.len() as u64, &mut out);
        for share in &self.shares {
            share.encode(&mut out);
        }
        out
    }

    pub fn to_json(&self) -> Json {
        let mut map = Map::new();
        map.insert(
            "rows".to_string(),
            Json::Array(self.rows.iter().map(SourceRow::to_json).collect()),
        );
        map.insert(
            "shares".to_string(),
            Json::Array(self.shares.iter().map(Value::to_json).collect()),
        );
        if !self.salt.is_empty() {
            map.insert(
                "salt".to_string(),
                Json::String(super::tree::hex(&self.salt)),
            );
        }
        Json::Object(map)
    }

    pub fn from_json(json: &Json) -> Result<Leaf, Error> {
        let map = json
            .as_object()
            .ok_or_else(|| Error::new("a leaf is an object"))?;
        let rows = map
            .get("rows")
            .and_then(Json::as_array)
            .ok_or_else(|| Error::new("a leaf has rows"))?
            .iter()
            .map(SourceRow::from_json)
            .collect::<Result<Vec<_>, _>>()?;
        let shares = map
            .get("shares")
            .and_then(Json::as_array)
            .ok_or_else(|| Error::new("a leaf has shares"))?
            .iter()
            .map(Value::from_json)
            .collect::<Result<Vec<_>, _>>()?;
        let salt = match map.get("salt") {
            None | Some(Json::Null) => Vec::new(),
            Some(Json::String(text)) => super::tree::unhex(text)
                .filter(|bytes| bytes.len() == SALT_LEN)
                .ok_or_else(|| Error::new("a leaf's salt is 32 bytes as 64 hexadecimal digits"))?,
            Some(_) => return Err(Error::new("a leaf's salt is text")),
        };
        Ok(Leaf { rows, shares, salt })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decimals_are_normalised_and_read_back() {
        for (text, shown) in [
            ("1.50", "1.5"),
            ("-0.0", "0"),
            ("007", "7"),
            ("+.5", "0.5"),
            ("1.5e-3", "0.0015"),
            ("2e2", "200"),
            ("-12.340", "-12.34"),
        ] {
            assert_eq!(Dec::parse(text).unwrap().text(), shown, "{text}");
        }
        assert!(Dec::parse("1.2.3").is_err());
        assert!(Dec::parse("abc").is_err());
        assert!(Dec::parse("").is_err());
    }

    #[test]
    fn equal_numbers_have_one_encoding_and_types_differ() {
        let a = Value::Num(Dec::parse("1.50").unwrap());
        let b = Value::Num(Dec::parse("1.5").unwrap());
        assert_eq!(a, b);
        assert_ne!(Value::int(1), Value::Float(1.0));
        assert_eq!(Value::Float(-0.0), Value::Float(0.0));
        assert_eq!(Value::Float(f64::NAN), Value::Float(-f64::NAN));
        assert_ne!(Value::Text("1".into()), Value::int(1));
    }

    #[test]
    fn leaves_encode_the_same_in_any_column_and_row_order() {
        let row = |relation: &str, cells: &[(&str, i128)]| SourceRow {
            relation: relation.to_string(),
            values: cells
                .iter()
                .map(|(n, v)| ((*n).to_string(), Value::int(*v)))
                .collect(),
        };
        let one = Leaf {
            rows: vec![row("a", &[("x", 1), ("y", 2)]), row("b", &[("z", 3)])],
            shares: vec![Value::int(5)],
            salt: vec![1; 32],
        };
        let two = Leaf {
            rows: vec![row("b", &[("z", 3)]), row("a", &[("y", 2), ("x", 1)])],
            shares: vec![Value::int(5)],
            salt: vec![1; 32],
        };
        assert_eq!(one.encode(), two.encode());
        let three = Leaf {
            shares: vec![Value::int(6)],
            ..one.clone()
        };
        assert_ne!(one.encode(), three.encode());
        let salted = Leaf {
            salt: vec![2; 32],
            ..one.clone()
        };
        assert_ne!(one.encode(), salted.encode());
    }

    #[test]
    fn values_survive_json() {
        for value in [
            Value::Null,
            Value::Bool(true),
            Value::int(-7),
            Value::Num(Dec::parse("12.50").unwrap()),
            Value::Num(Dec::parse("123456789012345678901234567890").unwrap()),
            Value::Float(0.1),
            Value::Float(f64::INFINITY),
            Value::Text("a\"b".into()),
            Value::Typed("date".into(), "2024-01-31".into()),
        ] {
            let back = Value::from_json(&value.to_json()).unwrap();
            assert_eq!(back, value, "{value:?}");
        }
    }

    #[test]
    fn sums_are_exact() {
        let a = Dec::parse("0.1").unwrap();
        let b = Dec::parse("0.2").unwrap();
        assert_eq!(a.plus(b).unwrap(), Dec::parse("0.3").unwrap());
        assert!(Dec::int(i128::MAX).plus(Dec::int(1)).is_err());
    }
}
