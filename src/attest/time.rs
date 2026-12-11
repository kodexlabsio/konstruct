//! Times as the files hold them: a day as `YYYY-MM-DD`, and a moment in UTC as
//! `YYYY-MM-DDTHH:MM:SS.ffffffZ`, always with six digits of the second, so that their text orders
//! as the times do and every reader reads the same moment.

/// Whether `text` is a day of the proleptic Gregorian calendar from year 1970 to 9999.
pub fn is_day(text: &str) -> bool {
    let b = text.as_bytes();
    if b.len() != 10 || b[4] != b'-' || b[7] != b'-' {
        return false;
    }
    let digits = |r: std::ops::Range<usize>| -> Option<u32> {
        let part = &text[r];
        part.bytes()
            .all(|c| c.is_ascii_digit())
            .then(|| part.parse().ok())
            .flatten()
    };
    let (Some(year), Some(month), Some(day)) = (digits(0..4), digits(5..7), digits(8..10)) else {
        return false;
    };
    (1970..=9999).contains(&year)
        && (1..=12).contains(&month)
        && day >= 1
        && day <= days_in(year, month)
}

fn days_in(year: u32, month: u32) -> u32 {
    match month {
        4 | 6 | 9 | 11 => 30,
        2 if year.is_multiple_of(4) && (!year.is_multiple_of(100) || year.is_multiple_of(400)) => {
            29
        }
        2 => 28,
        _ => 31,
    }
}

/// Whether `text` is a moment in UTC as the files write it.
pub fn is_moment(text: &str) -> bool {
    let b = text.as_bytes();
    if b.len() != 27 || b[10] != b'T' || !text.ends_with('Z') {
        return false;
    }
    if !is_day(&text[..10]) {
        return false;
    }
    let clock = &text[11..19];
    let c = clock.as_bytes();
    if c[2] != b':' || c[5] != b':' {
        return false;
    }
    let two = |at: usize, max: u32| -> bool {
        clock[at..at + 2].bytes().all(|d| d.is_ascii_digit())
            && clock[at..at + 2].parse::<u32>().is_ok_and(|n| n <= max)
    };
    if !(two(0, 23) && two(3, 59) && two(6, 59)) {
        return false;
    }
    let rest = &text[19..text.len() - 1];
    rest.starts_with('.') && rest[1..].bytes().all(|d| d.is_ascii_digit())
}

/// The day of a moment.
pub fn day_of(moment: &str) -> &str {
    &moment[..10]
}

/// Now, as a moment to the microsecond.
pub fn now() -> String {
    let since = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default();
    moment(since.as_secs(), since.subsec_micros())
}

/// Seconds and microseconds since the Unix epoch as a moment.
pub fn moment(seconds: u64, micros: u32) -> String {
    let days = i64::try_from(seconds / 86_400).unwrap_or(0);
    let left = seconds % 86_400;
    // Howard Hinnant's civil_from_days.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{:06}Z",
        left / 3600,
        left / 60 % 60,
        left % 60,
        micros.min(999_999)
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn days_and_moments_are_read_strictly() {
        assert!(is_day("2026-02-28") && is_day("2028-02-29") && !is_day("2026-02-29"));
        assert!(!is_day("2026-13-01") && !is_day("26-01-01") && !is_day("2026-1-01"));
        assert!(
            is_moment("2026-12-11T10:00:00.000000Z") && is_moment("2026-12-11T10:00:00.123456Z")
        );
        assert!(
            !is_moment("2026-12-11T24:00:00.000000Z") && !is_moment("2026-12-11 10:00:00.000000Z")
        );
        assert!(!is_moment("2026-12-11T10:00:00+00:00") && !is_moment("2026-12-11T10:00:00.Z"));
        // Any other number of digits is refused, so that the text orders as the times do.
        assert!(!is_moment("2026-12-11T10:00:00.1234567Z") && !is_moment("2026-12-11T10:00:00Z"));
        assert!(!is_moment("2026-12-11T10:00:00.5Z") && !is_moment("2026-12-11T10:00:00.12345aZ"));
    }

    #[test]
    fn a_moment_is_written_from_seconds() {
        assert_eq!(moment(0, 0), "1970-01-01T00:00:00.000000Z");
        assert_eq!(moment(1_796_983_200, 5), "2026-12-11T10:00:00.000005Z");
        assert_eq!(moment(951_782_400, 999_999), "2000-02-29T00:00:00.999999Z");
        assert!(is_moment(&now()));
    }
}
