//! ed25519 signatures on a proof, with a key the user supplies. Nothing here generates a key,
//! stores one or reads one from anywhere: the 32-byte seed is passed in, used once and dropped.

use ed25519_dalek::{Signature, Signer, SigningKey, VerifyingKey};

use super::Error;

/// The domain a proof's signature is made in.
pub const PROOF: &[u8] = b"konstruct-proof-v1\0";

/// What a signature covers: an id, with a domain prefix so that a signature of a proof is never
/// one of anything else (a diligence pack signs in its own domain).
fn message(domain: &[u8], id: &[u8]) -> Vec<u8> {
    let mut out = domain.to_vec();
    out.extend_from_slice(id);
    out
}

/// The public key of a seed, and the signature of a proof's `id` under it.
pub fn sign(seed: &[u8], id: &[u8]) -> Result<([u8; 32], [u8; 64]), Error> {
    sign_in(PROOF, seed, id)
}

/// Whether `signature` is `public`'s signature of a proof's `id`.
pub fn verify(public: &[u8], id: &[u8], signature: &[u8]) -> Result<(), Error> {
    verify_in(PROOF, public, id, signature)
}

/// The public key of a seed, and the signature of `id` in `domain`.
pub fn sign_in(domain: &[u8], seed: &[u8], id: &[u8]) -> Result<([u8; 32], [u8; 64]), Error> {
    let seed: [u8; 32] = seed
        .try_into()
        .map_err(|_| Error::new("a signing key is 32 bytes"))?;
    let key = SigningKey::from_bytes(&seed);
    let signature = key.sign(&message(domain, id));
    Ok((key.verifying_key().to_bytes(), signature.to_bytes()))
}

/// The public key of a seed, without signing anything.
pub fn public_key(seed: &[u8]) -> Result<[u8; 32], Error> {
    let seed: [u8; 32] = seed
        .try_into()
        .map_err(|_| Error::new("a signing key is 32 bytes"))?;
    Ok(SigningKey::from_bytes(&seed).verifying_key().to_bytes())
}

/// Whether `signature` is `public`'s signature of `id` in `domain`. Strict: a signature that is
/// valid only under the looser rules of some implementations is refused, so every verifier agrees.
pub fn verify_in(domain: &[u8], public: &[u8], id: &[u8], signature: &[u8]) -> Result<(), Error> {
    let public: [u8; 32] = public
        .try_into()
        .map_err(|_| Error::new("a public key is 32 bytes"))?;
    let signature: [u8; 64] = signature
        .try_into()
        .map_err(|_| Error::new("a signature is 64 bytes"))?;
    let key = VerifyingKey::from_bytes(&public)
        .map_err(|_| Error::new("the public key is not a point on the curve"))?;
    key.verify_strict(&message(domain, id), &Signature::from_bytes(&signature))
        .map_err(|_| Error::new("the signature does not match the proof"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_signature_verifies_and_nothing_else_does() {
        let seed = [9u8; 32];
        let (public, signature) = sign(&seed, b"proof id").unwrap();
        assert!(verify(&public, b"proof id", &signature).is_ok());
        assert!(verify(&public, b"proof ie", &signature).is_err());
        let (other, _) = sign(&[10u8; 32], b"x").unwrap();
        assert!(verify(&other, b"proof id", &signature).is_err());
        let mut bent = signature;
        bent[0] ^= 1;
        assert!(verify(&public, b"proof id", &bent).is_err());
        assert!(sign(&seed[..31], b"x").is_err());
        assert_eq!(public_key(&seed).unwrap(), public);
        assert!(public_key(&seed[..31]).is_err());
    }

    #[test]
    fn rfc_8032_test_vector_one() {
        // The public key of RFC 8032's first test seed.
        let seed: Vec<u8> = (0..32)
            .map(|i| {
                u8::from_str_radix(
                    &"9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
                        [i * 2..i * 2 + 2],
                    16,
                )
                .unwrap()
            })
            .collect();
        let (public, _) = sign(&seed, b"").unwrap();
        let text: String = public.iter().map(|b| format!("{b:02x}")).collect();
        assert_eq!(
            text,
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
        );
    }
}
