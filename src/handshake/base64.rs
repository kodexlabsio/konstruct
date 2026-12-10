//! Standard base64 with padding, read strictly: a file from the other side is untrusted, so a
//! character outside the alphabet, a misplaced pad and bits that should be zero are all refused.

use super::Error;

const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/// `bytes` as base64.
pub fn encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let n = (u32::from(chunk[0]) << 16)
            | (u32::from(*chunk.get(1).unwrap_or(&0)) << 8)
            | u32::from(*chunk.get(2).unwrap_or(&0));
        out.push(ALPHABET[(n >> 18) as usize & 63] as char);
        out.push(ALPHABET[(n >> 12) as usize & 63] as char);
        out.push(if chunk.len() > 1 {
            ALPHABET[(n >> 6) as usize & 63] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            ALPHABET[n as usize & 63] as char
        } else {
            '='
        });
    }
    out
}

fn value(c: u8) -> Option<u32> {
    match c {
        b'A'..=b'Z' => Some(u32::from(c - b'A')),
        b'a'..=b'z' => Some(u32::from(c - b'a') + 26),
        b'0'..=b'9' => Some(u32::from(c - b'0') + 52),
        b'+' => Some(62),
        b'/' => Some(63),
        _ => None,
    }
}

/// The bytes `text` encodes, at most `max` of them.
///
/// # Errors
///
/// [`Error::TooLarge`] when the text decodes to more than `max` bytes and [`Error::Malformed`]
/// when it is not canonical base64.
pub fn decode(text: &str, max: usize, what: &str) -> Result<Vec<u8>, Error> {
    let bytes = text.as_bytes();
    if !bytes.len().is_multiple_of(4) {
        return Err(Error::Malformed(format!("{what} is not base64")));
    }
    if bytes.len() / 4 * 3 > max + 2 {
        return Err(Error::TooLarge(format!(
            "{what} is larger than the {max} bytes allowed"
        )));
    }
    let mut out = Vec::with_capacity(bytes.len() / 4 * 3);
    let blocks = bytes.len() / 4;
    for (i, block) in bytes.as_chunks::<4>().0.iter().enumerate() {
        let last = i + 1 == blocks;
        let pad = if last {
            block.iter().rev().take_while(|&&c| c == b'=').count()
        } else {
            0
        };
        if pad > 2 {
            return Err(Error::Malformed(format!("{what} is not base64")));
        }
        let mut n = 0u32;
        for (k, &c) in block.iter().enumerate() {
            let digit = if k >= 4 - pad {
                0
            } else {
                value(c).ok_or_else(|| Error::Malformed(format!("{what} is not base64")))?
            };
            n = n << 6 | digit;
        }
        // The bits the padding drops must be zero, so one text is one encoding.
        if (pad == 1 && n & 0xff != 0) || (pad == 2 && n & 0xffff != 0) {
            return Err(Error::Malformed(format!("{what} is not canonical base64")));
        }
        out.push((n >> 16) as u8);
        if pad < 2 {
            out.push((n >> 8) as u8);
        }
        if pad < 1 {
            out.push(n as u8);
        }
    }
    if out.len() > max {
        return Err(Error::TooLarge(format!(
            "{what} is larger than the {max} bytes allowed"
        )));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matches_the_rfc_4648_vectors() {
        for (plain, coded) in [
            ("", ""),
            ("f", "Zg=="),
            ("fo", "Zm8="),
            ("foo", "Zm9v"),
            ("foob", "Zm9vYg=="),
            ("fooba", "Zm9vYmE="),
            ("foobar", "Zm9vYmFy"),
        ] {
            assert_eq!(encode(plain.as_bytes()), coded);
            assert_eq!(decode(coded, 100, "x").unwrap(), plain.as_bytes());
        }
    }

    #[test]
    fn refuses_what_is_not_canonical() {
        for bad in [
            "Zg=", "Zg==Zg==", "Z===", "Zh==", "Zm9=", "Zm 9", "Zm9v\n", "Zg=a",
        ] {
            assert!(decode(bad, 100, "x").is_err(), "{bad:?}");
        }
    }

    #[test]
    fn refuses_more_than_the_cap() {
        let text = encode(&[7u8; 100]);
        assert!(matches!(decode(&text, 99, "x"), Err(Error::TooLarge(_))));
        assert_eq!(decode(&text, 100, "x").unwrap().len(), 100);
    }

    #[test]
    fn every_byte_round_trips() {
        let all: Vec<u8> = (0..=255).collect();
        assert_eq!(decode(&encode(&all), 256, "x").unwrap(), all);
    }
}
