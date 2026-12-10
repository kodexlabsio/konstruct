use std::collections::HashMap;
use std::path::PathBuf;

use super::store::{Change, MAX_PINS, Pin, Status, Store, canonical, item_id};

struct Scratch(PathBuf);

impl Scratch {
    fn new(name: &str) -> Self {
        let path =
            std::env::temp_dir().join(format!("konstruct-memory-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&path);
        Self(path)
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn pin(key: &str, digest: &str) -> Pin {
    Pin {
        key: key.into(),
        digest: digest.into(),
    }
}

fn now(pairs: &[(&str, Option<&str>)]) -> HashMap<String, Option<String>> {
    pairs
        .iter()
        .map(|(k, v)| ((*k).to_string(), v.map(str::to_string)))
        .collect()
}

#[test]
fn the_same_content_is_stored_once_whatever_the_order() {
    let scratch = Scratch::new("once");
    let mut store = Store::open(&scratch.0).unwrap();
    let pins = vec![pin("column:b", "2"), pin("column:a", "1")];
    let (first, new) = store
        .add("finding", r#"{"x":1,"y":[1,2]}"#, pins.clone(), "x")
        .unwrap();
    assert!(new);
    let reversed = vec![pins[1].clone(), pins[0].clone()];
    let (second, new) = store
        .add("finding", r#"{"y":[1,2],"x":1}"#, reversed, "x")
        .unwrap();
    assert!(!new);
    assert_eq!(first, second);
    // Other pins make another item.
    let (third, new) = store
        .add(
            "finding",
            r#"{"x":1,"y":[1,2]}"#,
            vec![pin("column:a", "9")],
            "",
        )
        .unwrap();
    assert!(new && third != first);
    assert_eq!(store.body(&first).unwrap(), r#"{"x":1,"y":[1,2]}"#);
}

#[test]
fn an_item_goes_stale_with_the_exact_change() {
    let scratch = Scratch::new("stale");
    let mut store = Store::open(&scratch.0).unwrap();
    let (kept, _) = store
        .add("finding", "{}", vec![pin("column:a", "1")], "")
        .unwrap();
    let (moved, _) = store
        .add(
            "answer",
            "{}",
            vec![pin("column:a", "1"), pin("term:revenue", "t1")],
            "",
        )
        .unwrap();
    let (gone, _) = store
        .add("finding", "[]", vec![pin("file:data/x.csv", "f1")], "")
        .unwrap();
    let found = store.invalidate(&now(&[
        ("column:a", Some("1")),
        ("term:revenue", Some("t2")),
    ]));
    let stale: Vec<&str> = found
        .stale
        .iter()
        .map(|(at, _)| store.entries()[*at].id.as_str())
        .collect();
    assert_eq!(stale, [moved.as_str(), gone.as_str()]);
    assert_eq!(
        found.stale[0].1,
        [Change {
            key: "term:revenue".into(),
            before: "t1".into(),
            after: Some("t2".into())
        }]
    );
    // A fact missing from what is current is gone.
    assert_eq!(found.stale[1].1[0].after, None);
    assert_eq!(store.entry(&kept).unwrap().status, Status::Fresh);
    assert_eq!(store.entry(&moved).unwrap().status, Status::Stale);
    // A stale item stays stale, with the change that made it so, through a save and a reopen.
    store.save().unwrap();
    let reopened = Store::open(&scratch.0).unwrap();
    let entry = reopened.entry(&moved).unwrap();
    assert_eq!(entry.status, Status::Stale);
    assert_eq!(entry.changes[0].key, "term:revenue");
    assert_eq!(reopened.live_keys(), ["column:a"]);
}

#[test]
fn a_diff_invalidates_only_what_it_names() {
    let scratch = Scratch::new("diff");
    let mut store = Store::open(&scratch.0).unwrap();
    store
        .add("finding", "1", vec![pin("column:a", "1")], "")
        .unwrap();
    store
        .add("finding", "2", vec![pin("column:b", "2")], "")
        .unwrap();
    let before: HashMap<String, String> = [("column:a", "1"), ("column:b", "2"), ("column:c", "3")]
        .iter()
        .map(|(k, v)| ((*k).into(), (*v).into()))
        .collect();
    let mut after = before.clone();
    after.insert("column:b".into(), "22".into());
    after.remove("column:c");
    let changes = Store::diff(&before, &after);
    assert_eq!(changes.len(), 2);
    let found = store.apply(&changes);
    assert_eq!(found.stale.len(), 1);
    assert_eq!(store.entries()[1].status, Status::Stale);
    assert_eq!(store.entries()[0].status, Status::Fresh);
}

#[test]
fn invalidation_visits_each_key_and_pin_once() {
    // The work is counted, not timed: ten times the pins is ten times the work.
    let mut work = Vec::new();
    for size in [100usize, 1_000] {
        let scratch = Scratch::new(&format!("linear{size}"));
        let mut store = Store::open(&scratch.0).unwrap();
        for item in 0..size {
            let pins = (0..8)
                .map(|p| pin(&format!("column:c{}", (item + p) % size), "d"))
                .collect();
            store.add("finding", &item.to_string(), pins, "").unwrap();
        }
        let current: HashMap<String, Option<String>> = (0..size)
            .map(|k| {
                (
                    format!("column:c{k}"),
                    Some(if k == 0 { "e".into() } else { "d".into() }),
                )
            })
            .collect();
        let found = store.invalidate(&current);
        assert_eq!(found.keys_visited, size);
        assert_eq!(found.pins_visited, size * 8);
        assert_eq!(found.stale.len(), 8);
        work.push(found.keys_visited + found.pins_visited);
    }
    assert_eq!(work[1], work[0] * 10);
}

#[test]
fn bounds_and_bad_input_are_refused_not_panicked_on() {
    let scratch = Scratch::new("bounds");
    let mut store = Store::open(&scratch.0).unwrap();
    assert!(store.add("Finding!", "{}", vec![], "").is_err());
    assert!(store.add("finding", "{not json", vec![], "").is_err());
    let many: Vec<Pin> = (0..=MAX_PINS).map(|i| pin(&format!("k{i}"), "d")).collect();
    assert!(store.add("finding", "{}", many, "").is_err());
    assert!(store.drop_item("nope", "x").is_err());
    assert!(store.observe("m", f64::NAN).is_err());
    std::fs::create_dir_all(&scratch.0).unwrap();
    std::fs::write(
        scratch.0.join("index.json"),
        b"{\"format_version\": 1, \"seq\": 0, \"items\": [",
    )
    .unwrap();
    assert!(Store::open(&scratch.0).is_err());
    std::fs::write(
        scratch.0.join("index.json"),
        br#"{"format_version": 9, "seq": 0, "items": []}"#,
    )
    .unwrap();
    assert!(Store::open(&scratch.0).is_err());
}

#[test]
fn an_altered_object_is_refused() {
    let scratch = Scratch::new("altered");
    let mut store = Store::open(&scratch.0).unwrap();
    let (id, _) = store
        .add("finding", r#"{"value":1}"#, vec![pin("column:a", "1")], "")
        .unwrap();
    let path = scratch
        .0
        .join("objects")
        .join(&id[..2])
        .join(format!("{}.json", &id[2..]));
    let text = std::fs::read_to_string(&path)
        .unwrap()
        .replace(r#""value":1"#, r#""value":2"#);
    std::fs::write(&path, text).unwrap();
    assert!(
        store
            .body(&id)
            .unwrap_err()
            .to_string()
            .contains("does not match its id")
    );
}

#[test]
fn a_band_is_drawn_from_the_values_observed() {
    let scratch = Scratch::new("band");
    let mut store = Store::open(&scratch.0).unwrap();
    for value in [10.0, 11.0, 9.0] {
        store.observe("revenue", value).unwrap();
    }
    assert!(store.band("revenue", 3.0).is_none());
    store.observe("revenue", 10.0).unwrap();
    let band = store.band("revenue", 3.0).unwrap();
    assert_eq!(band.count, 4);
    assert!((band.mean - 10.0).abs() < 1e-9);
    assert!(band.low < 9.0 && band.high > 11.0);
    assert!(15.0 > band.high);
}

#[test]
fn search_ranks_by_words_and_skips_what_is_not_asked_for() {
    let scratch = Scratch::new("search");
    let mut store = Store::open(&scratch.0).unwrap();
    let (a, _) = store
        .add("finding", "1", vec![], "Revenue fell in March")
        .unwrap();
    let (b, _) = store
        .add("finding", "2", vec![], "Revenue by region")
        .unwrap();
    store.drop_item(&b, "wrong").unwrap();
    let found = store.search(&["revenue".into(), "march".into()], &[Status::Fresh], 10);
    assert_eq!(found.len(), 1);
    assert_eq!(store.entries()[found[0]].id, a);
}

#[test]
fn canonical_json_sorts_keys() {
    let value: serde_json::Value =
        serde_json::from_str(r#"{"b": {"d": 1, "c": [true, null]}, "a": "x"}"#).unwrap();
    assert_eq!(
        canonical(&value),
        r#"{"a":"x","b":{"c":[true,null],"d":1}}"#
    );
}

#[test]
fn two_stores_on_one_memory_keep_each_others_changes() {
    // Two crews at once: B opens the memory, A marks an item stale and saves, then B remembers
    // something else and saves. The stale mark is kept, and so is what each one added.
    let scratch = Scratch::new("two");
    let mut a = Store::open(&scratch.0).unwrap();
    let (first, _) = a
        .add("finding", "1", vec![pin("column:x", "d1")], "first")
        .unwrap();
    a.save().unwrap();
    let mut b = Store::open(&scratch.0).unwrap();
    let mut again = Store::open(&scratch.0).unwrap();
    again.invalidate(&now(&[("column:x", Some("d2"))]));
    let (from_a, _) = again
        .add("finding", "2", vec![pin("column:y", "e1")], "from a")
        .unwrap();
    again.observe("metric:m", 1.0).unwrap();
    again.save().unwrap();
    let (from_b, _) = b
        .add("answer", "3", vec![pin("column:z", "f1")], "from b")
        .unwrap();
    b.observe("metric:m", 2.0).unwrap();
    b.save().unwrap();
    // B holds what A saved as soon as it saved.
    assert_eq!(b.entry(&first).unwrap().status, Status::Stale);
    let whole = Store::open(&scratch.0).unwrap();
    assert_eq!(whole.entry(&first).unwrap().status, Status::Stale);
    assert_eq!(whole.entry(&first).unwrap().changes[0].key, "column:x");
    assert!(whole.entry(&from_a).is_some() && whole.entry(&from_b).is_some());
    assert_eq!(whole.observed("metric:m"), [1.0, 2.0]);
    let mut seqs: Vec<u64> = whole.entries().iter().map(|e| e.seq).collect();
    seqs.dedup();
    assert_eq!(seqs, [1, 2, 3]);
    // A change B makes to an item wins over what it read, as it is the later one.
    b.drop_item(&first, "wrong").unwrap();
    b.save().unwrap();
    assert_eq!(
        Store::open(&scratch.0)
            .unwrap()
            .entry(&first)
            .unwrap()
            .status,
        Status::Dropped
    );
}

#[test]
fn the_same_content_stored_again_is_fresh_again() {
    let scratch = Scratch::new("again");
    let mut store = Store::open(&scratch.0).unwrap();
    let (id, _) = store
        .add("finding", "1", vec![pin("column:x", "d1")], "x")
        .unwrap();
    store.invalidate(&now(&[("column:x", Some("d2"))]));
    assert_eq!(store.entry(&id).unwrap().status, Status::Stale);
    // The fact is back as it was, and the same finding is verified again: it is fresh.
    let (same, new) = store
        .add("finding", "1", vec![pin("column:x", "d1")], "x")
        .unwrap();
    assert!(!new && same == id);
    let entry = store.entry(&id).unwrap();
    assert_eq!(entry.status, Status::Fresh);
    assert!(entry.changes.is_empty() && entry.replaced_by.is_none());
    // An item does not replace itself.
    assert!(store.supersede(&id, &id).is_err());
}

#[test]
fn the_summary_is_part_of_an_items_content() {
    let scratch = Scratch::new("summary");
    let mut store = Store::open(&scratch.0).unwrap();
    let (one, _) = store
        .add(
            "finding",
            "1",
            vec![pin("column:x", "d1")],
            "revenue was 10",
        )
        .unwrap();
    let (other, new) = store
        .add(
            "finding",
            "1",
            vec![pin("column:x", "d1")],
            "revenue was 99",
        )
        .unwrap();
    assert!(new && one != other);
    store.save().unwrap();
    // A summary altered in the index no longer matches the item's content.
    let path = scratch.0.join("index.json");
    let text = std::fs::read_to_string(&path)
        .unwrap()
        .replace("revenue was 10", "revenue was 11");
    std::fs::write(&path, text).unwrap();
    let reopened = Store::open(&scratch.0).unwrap();
    assert!(
        reopened
            .body(&one)
            .unwrap_err()
            .to_string()
            .contains("does not match")
    );
}

#[test]
fn an_item_written_before_items_held_their_summary_is_read() {
    let scratch = Scratch::new("legacy");
    let pins = vec![pin("column:x", "d1")];
    let body: serde_json::Value = serde_json::from_str(r#"{"text":"old"}"#).unwrap();
    let id = item_id("finding", &body, &pins, None);
    let object = serde_json::json!({
        "format_version": 1, "id": id, "kind": "finding", "body": body, "pins": pins,
    });
    let objects = scratch.0.join("objects").join(&id[..2]);
    std::fs::create_dir_all(&objects).unwrap();
    std::fs::write(
        objects.join(format!("{}.json", &id[2..])),
        object.to_string(),
    )
    .unwrap();
    let index = serde_json::json!({
        "format_version": 1, "seq": 1, "items": [{
            "id": id, "kind": "finding", "seq": 1, "summary": "old", "pins": pins,
            "status": "fresh",
        }],
    });
    std::fs::write(scratch.0.join("index.json"), index.to_string()).unwrap();
    let store = Store::open(&scratch.0).unwrap();
    assert_eq!(store.body(&id).unwrap(), r#"{"text":"old"}"#);
}

#[cfg(unix)]
#[test]
fn the_store_never_writes_through_a_link() {
    let scratch = Scratch::new("link");
    let elsewhere = Scratch::new("link-elsewhere");
    std::fs::create_dir_all(&elsewhere.0).unwrap();
    std::fs::create_dir_all(&scratch.0).unwrap();
    std::os::unix::fs::symlink(&elsewhere.0, scratch.0.join("objects")).unwrap();
    let mut store = Store::open(&scratch.0).unwrap();
    let refused = store
        .add("finding", "1", vec![pin("column:x", "d1")], "x")
        .unwrap_err();
    assert!(refused.to_string().contains("link"), "{refused}");
    assert_eq!(std::fs::read_dir(&elsewhere.0).unwrap().count(), 0);
    // Nor through a link in place of the memory itself.
    let linked = Scratch::new("link-memory");
    std::os::unix::fs::symlink(&elsewhere.0, &linked.0).unwrap();
    assert!(Store::open(&linked.0).is_err());
}
