//! The sample's selection, its evaluation and the journal tests are linear: ten times the items
//! must take well under a hundred times as long. The ratio, not a wall-clock bound, holds on a
//! slow or emulated machine.

use std::time::{Duration, Instant};

use serde_json::json;

use super::journal;
use super::mus::{Item, evaluate};
use crate::proof::sample::systematic;

fn fastest(work: impl Fn()) -> Duration {
    (0..3)
        .map(|_| {
            let started = Instant::now();
            work();
            started.elapsed()
        })
        .min()
        .unwrap_or_default()
}

#[test]
fn selection_and_projection_are_linear_in_the_sample() {
    let time = |n: u64| {
        let items: Vec<Item> = (0..n)
            .map(|i| Item {
                book: 100.0 + (i % 997) as f64,
                audited: if i % 20 == 0 {
                    50.0
                } else {
                    100.0 + (i % 997) as f64
                },
                known: false,
            })
            .collect();
        fastest(|| {
            let points = systematic(
                b"0123456789abcdef",
                &[1u8; 32],
                u128::from(n) * 1_000_000_000,
                n,
            );
            assert_eq!(points.len() as u64, n);
            evaluate(&items, n as f64 * 1_000.0, n, 0.95).unwrap();
        })
    };
    let small = time(5_000);
    let large = time(50_000);
    assert!(
        large < small * 40,
        "{small:?} for 5,000 items, {large:?} for 50,000"
    );
}

#[test]
fn the_journal_tests_are_linear_in_the_lines() {
    let time = |n: usize| {
        let rows: Vec<_> = (0..n)
            .map(|i| {
                json!({"entry_id": format!("E{i:08}"), "line_no": 1, "account": "revenue",
                       "amount": {"t": "dec", "v": format!("{}.{:02}", 100 + i % 9_000, i % 100)},
                       "entry_date": {"t": "date", "v": "2026-06-02"},
                       "posted_at": {"t": "timestamp", "v": "2026-06-02 10:00:00"},
                       "user_id": format!("u{}", i % 50), "reference": format!("I{i}")})
            })
            .collect();
        let config = journal::config(None, "2026-12-31").unwrap();
        let support = std::collections::HashSet::new();
        fastest(|| {
            journal::run(&rows, &config, Some(&support));
        })
    };
    let small = time(5_000);
    let large = time(50_000);
    assert!(
        large < small * 40,
        "{small:?} for 5,000 lines, {large:?} for 50,000"
    );
}
