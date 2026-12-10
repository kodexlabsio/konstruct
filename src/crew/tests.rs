use super::redact;

#[test]
fn secrets_are_redacted() {
    let text = concat!(
        "key sk-ant-api03-abcdefghijklmnop and AKIAABCDEFGHIJKLMNOP, ",
        "url postgres://admin:hunter22@db.internal:5432/shop, ",
        "password = 'correct horse' and \"api_key\": \"abcd1234efgh\" ",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345 ",
        "ghp_abcdefghijklmnopqrstuvwxyz0123 ",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAK\n-----END RSA PRIVATE KEY----- done"
    );
    let (out, count) = redact(text).unwrap();
    for secret in [
        "abcdefghijklmnop",
        "AKIAABCDEFGHIJKLMNOP",
        "hunter22",
        "correct",
        "abcd1234efgh",
        "abcdefghijklmnopqrstuvwxyz012345",
        "ghp_abcdef",
        "MIIBOgIBAAJBAK",
    ] {
        assert!(!out.contains(secret), "{secret} survived: {out}");
    }
    assert!(
        out.contains("postgres://admin:[REDACTED]@db.internal"),
        "{out}"
    );
    assert!(out.contains("Bearer [REDACTED]"), "{out}");
    assert!(out.ends_with(" done"), "{out}");
    assert_eq!(count, 8);
    // Numbers and plain prose are left alone.
    let (plain, none) = redact("Revenue was 2,339.76 in March; 40 orders, tokens: 1200.").unwrap();
    assert_eq!(none, 0);
    assert_eq!(
        plain,
        "Revenue was 2,339.76 in March; 40 orders, tokens: 1200."
    );
}

#[test]
fn redaction_scales_with_its_input_on_hostile_input() {
    // Prefixes that start a match and seldom finish one, repeated: a backtracking matcher would be
    // quadratic here. What is replaced grows in proportion to the input; the time is measured by
    // .kodex/scripts/crew_benchmark.py as a ratio of sizes.
    for unit in [
        "sk-",
        "password=",
        "-----BEGIN PRIVATE KEY-----",
        "a://b:",
        "eyJabcdefgh.",
        "Bearer ",
    ] {
        let (small, small_count) = redact(&unit.repeat(1_000)).unwrap();
        let (large, large_count) = redact(&unit.repeat(10_000)).unwrap();
        assert!(
            large_count.abs_diff(small_count * 10) <= 10,
            "{unit}: {small_count} then {large_count}"
        );
        assert!(
            large.len().abs_diff(small.len() * 10) <= 10 * unit.len() + 200,
            "{unit}"
        );
    }
}
