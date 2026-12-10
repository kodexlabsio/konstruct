use super::*;

fn record(mode: &str, blob: &str, size: &str, name: &str) -> Vec<u8> {
    format!("{mode} blob {blob} {size:>7}\t{name}\0").into_bytes()
}

fn listing(records: &[Vec<u8>], scope: &str) -> Listing {
    Listing::read(&records.concat(), scope).ok().unwrap()
}

#[test]
fn a_name_that_leaves_the_tree_is_not_safe() {
    for bad in ["", ".", "..", "a//b", "a/./b", "a/../b", "/a", "a/", "a\\b"] {
        assert!(!is_safe(bad.as_bytes()), "{bad}");
    }
    assert!(is_safe("a/b.c/d e".as_bytes()));
    assert!(is_safe("..a/b..".as_bytes()));
}

#[test]
fn python_reads_sizes_as_int_does() {
    assert_eq!(py_int(b"12"), Some(12));
    assert_eq!(py_int(b"+1_0"), Some(10));
    assert_eq!(py_int(b"-5"), Some(-5));
    assert_eq!(py_int(b"007"), Some(7));
    for bad in [
        &b""[..],
        b"_1",
        b"1_",
        b"1__0",
        b"+_1",
        b"-",
        b"1.0",
        b"0x1",
        b"\xd9\xa1",
    ] {
        assert_eq!(py_int(bad), None, "{bad:?}");
    }
    assert_eq!(bytes_repr(b"a'b\xff"), "b\"a'b\\xff\"");
    assert_eq!(bytes_repr(b"it's \"x\""), "b'it\\'s \"x\"'");
}

#[test]
fn links_lead_through_links_and_nowhere_else() {
    let records = [
        record("100644", "a1", "3", "p/models/orders.sql"),
        record("120000", "l1", "1", "p/alias.sql"),
        record("120000", "l2", "1", "p/alias_of_alias.sql"),
        record("120000", "l3", "1", "p/escape.txt"),
        record("120000", "l4", "1", "p/loop_a"),
        record("120000", "l5", "1", "p/loop_b"),
        record("120000", "l6", "1", "p/through/../alias.sql"),
        record("120000", "l7", "1", "p/dir"),
    ];
    let mut found = listing(&records, "p/");
    found.keep(|_| Ok::<_, ()>(true)).unwrap();
    // The link whose name leaves the tree is not read at all.
    assert_eq!(found.links(|_| Ok::<_, ()>(true)).unwrap().len(), 6);
    let leads: HashMap<&[u8], &[u8]> = HashMap::from([
        (&b"l1"[..], &b"models/orders.sql"[..]),
        (b"l2", b"alias.sql"),
        (b"l3", b"../outside.txt"),
        (b"l4", b"loop_b"),
        (b"l5", b"loop_a"),
        (b"l6", b"x"),
        (b"l7", b"models/../models"),
    ]);
    found
        .follow(|blob| Ok::<_, ()>(leads[blob].to_vec()))
        .unwrap();
    let written = found.plan(&HashMap::new()).1;
    let names: Vec<&str> = written
        .iter()
        .flat_map(|(_, n)| n.iter().map(String::as_str))
        .collect();
    assert_eq!(names.len(), 3);
    for name in ["p/alias.sql", "p/alias_of_alias.sql", "p/models/orders.sql"] {
        assert!(names.contains(&name), "{name}");
    }
    assert_eq!(written.len(), 1);
}

#[test]
fn a_part_that_is_not_text_can_still_be_stepped_over() {
    let records = [
        record("100644", "a1", "3", "p/b"),
        record("120000", "l1", "1", "p/l"),
    ];
    let mut found = listing(&records, "p/");
    found.keep(|_| Ok::<_, ()>(true)).unwrap();
    found.links(|_| Ok::<_, ()>(true)).unwrap();
    found
        .follow(|_| Ok::<_, ()>(b"\xff/../b".to_vec()))
        .unwrap();
    let written = found.plan(&HashMap::new()).1;
    assert_eq!(written[0].1, ["p/b", "p/l"]);
}

#[test]
fn data_files_are_a_pointer_or_a_filter_or_data() {
    let records = [
        record("100644", "b1", "130", "p/a.CSV"),
        record("100644", "b2", "9000", "p/b.csv"),
        record("100644", "b3", "130", "p/c.tsv"),
        record("100644", "b4", "130", "p/d.parquet"),
        record("100644", "b5", "130", "p/e.txt"),
    ];
    let mut found = listing(&records, "p/");
    found.keep(|_| Ok::<_, ()>(true)).unwrap();
    assert_eq!(found.data().count(), 4);
    let changed = HashSet::from(["p/d.parquet".to_owned()]);
    assert_eq!(found.pointers(&changed), [b"b1".to_vec(), b"b3".to_vec()]);
    let (held, unread) = found
        .settle(&changed, |blob| Some(blob == b"b1"))
        .ok()
        .unwrap();
    assert_eq!(unread, ["a.CSV", "d.parquet"]);
    assert_eq!(held, ["b.csv", "c.tsv", "e.txt"]);
}

#[test]
fn check_attr_output_is_read_three_fields_at_a_time() {
    let out =
        b"a.csv\0filter\0lfs\0b.csv\0filter\0unspecified\0c.csv\0filter\0unset\0d.csv\0filter\0x\0";
    assert_eq!(attributes(out), ["a.csv", "d.csv"]);
    assert!(attributes(b"").is_empty());
}
