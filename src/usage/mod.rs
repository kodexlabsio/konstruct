//! Column usage from warehouse query history: the SQL each reader sends, the counts of runs and
//! distinct users per column, and the query texts a warehouse shows or withholds.
//!
//! The drivers that run the SQL stay in Python (`konstruct.inputs.usage`); everything between the
//! settings and the connection, and between the rows and the answer, is here.

use std::collections::{BTreeSet, HashSet};
use std::hash::BuildHasherDefault;

use crate::fnv::{Fnv1a, FnvHashMap};

type FnvHashSet<T> = HashSet<T, BuildHasherDefault<Fnv1a>>;

#[cfg(feature = "python")]
pub(crate) mod python;

/// The Snowflake object domains that hold columns.
const SNOWFLAKE_DOMAINS: [&str; 6] = [
    "Table",
    "View",
    "Materialized view",
    "External table",
    "Dynamic table",
    "Iceberg table",
];

/// What Databricks shows in place of a statement's text.
pub const DATABRICKS_REDACTED: &str = "<REDACTED>";

/// Who may see a statement's text on Databricks.
pub const DATABRICKS_TEXT_ACCESS: &str = "Databricks shows a statement's text only to account admins \
and members of the account-level databricks_pii_access group";

/// What every reader's query depends on.
#[derive(Debug, Clone, Copy)]
pub struct Window<'a> {
    /// The number of days, as the digits Python's `str` gives an `int`, which has no bound.
    pub days: &'a str,
    /// The most rows asked for, as digits likewise.
    pub max_queries: &'a str,
    /// Service accounts to leave out.
    pub exclude_users: &'a [String],
}

/// `values` as SQL string literals, separated by commas.
fn literals<I, S>(values: I) -> String
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut out = String::new();
    for (i, value) in values.into_iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        out.push('\'');
        out.push_str(&value.as_ref().replace('\'', "''"));
        out.push('\'');
    }
    out
}

/// The clause that leaves out `users` from `column`, empty when there are none. `fold` upper-cases
/// both sides, as Snowflake user names are.
fn exclusion(column: &str, users: &[String], fold: bool) -> String {
    if users.is_empty() {
        return String::new();
    }
    if fold {
        format!(
            "\n  and upper({column}) not in ({})",
            literals(users.iter().map(|u| u.to_uppercase()))
        )
    } else {
        format!("\n  and {column} not in ({})", literals(users))
    }
}

/// Counts per column from `SNOWFLAKE.ACCOUNT_USAGE.ACCESS_HISTORY`; `base` counts the underlying
/// tables, otherwise the objects as queried.
pub fn snowflake_sql(window: Window, base: bool) -> String {
    let source = if base {
        "base_objects_accessed"
    } else {
        "direct_objects_accessed"
    };
    format!(
        "select f.value:\"objectName\"::string as object_name, \
c.value:\"columnName\"::string as column_name, \
count(distinct ah.query_id) as queries, count(distinct ah.user_name) as users\n\
from snowflake.account_usage.access_history ah,\n  \
lateral flatten(input => ah.{source}) f,\n  \
lateral flatten(input => f.value:\"columns\") c\n\
where ah.query_start_time >= dateadd(day, -{days}, current_timestamp())\n  \
and f.value:\"objectDomain\"::string in ({domains}){exclude}\n\
group by 1, 2",
        days = window.days,
        domains = literals(SNOWFLAKE_DOMAINS),
        exclude = exclusion("ah.user_name", window.exclude_users, true),
    )
}

/// Counts per column from `system.access.column_lineage`.
pub fn databricks_sql(window: Window) -> String {
    format!(
        "select source_table_full_name, source_column_name, \
count(distinct coalesce(statement_id, event_id)) as queries, count(distinct created_by) as users\n\
from system.access.column_lineage\n\
where event_date >= date_sub(current_date(), {days})\n  \
and source_table_full_name is not null and source_column_name is not null{exclude}\n\
group by 1, 2",
        days = window.days,
        exclude = exclusion("created_by", window.exclude_users, false),
    )
}

/// Distinct query texts with user and runs from BigQuery's `INFORMATION_SCHEMA.JOBS`.
pub fn bigquery_sql(project: &str, region: &str, window: Window) -> String {
    format!(
        "select query, user_email, count(*) as runs\n\
from `{project}`.`region-{region}`.INFORMATION_SCHEMA.JOBS\n\
where creation_time >= timestamp_sub(current_timestamp(), interval {days} day)\n  \
and job_type = 'QUERY' and statement_type <> 'SCRIPT' and state = 'DONE' \
and error_result is null{exclude}\n\
group by query, user_email\n\
order by runs desc\n\
limit {limit}",
        region = region.to_lowercase(),
        days = window.days,
        exclude = exclusion("user_email", window.exclude_users, false),
        limit = window.max_queries,
    )
}

/// Distinct query texts with user and runs from `SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY`.
pub fn snowflake_history_sql(window: Window) -> String {
    format!(
        "select query_text, user_name, count(*) as runs\n\
from snowflake.account_usage.query_history\n\
where start_time >= dateadd(day, -{days}, current_timestamp())\n  \
and query_type = 'SELECT' and upper(execution_status) = 'SUCCESS'{exclude}\n\
group by query_text, user_name\n\
order by runs desc\n\
limit {limit}",
        days = window.days,
        exclude = exclusion("user_name", window.exclude_users, true),
        limit = window.max_queries,
    )
}

/// Distinct statement texts with user and runs from `system.query.history`.
pub fn databricks_history_sql(window: Window) -> String {
    format!(
        "select statement_text, executed_by, count(*) as runs\n\
from system.query.history\n\
where start_time >= date_sub(current_date(), {days})\n  \
and statement_type = 'SELECT' and execution_status = 'FINISHED'{exclude}\n\
group by statement_text, executed_by\n\
order by runs desc\n\
limit {limit}",
        days = window.days,
        exclude = exclusion("executed_by", window.exclude_users, false),
        limit = window.max_queries,
    )
}

/// One column and the queries and users that read it.
#[derive(Debug, PartialEq, Eq)]
pub struct Counted {
    pub relation: String,
    pub column: String,
    pub queries: i64,
    pub users: usize,
}

/// The runs and distinct users of each column, counted as rows arrive. It keeps the distinct query
/// texts and users, and the columns, and no row, so that a history of long texts costs what its
/// distinct texts do.
///
/// Texts, users and columns are numbered, so that a row costs one lookup of each and a few integer
/// operations per column it reads.
#[derive(Default)]
pub struct Tally {
    parsed: FnvHashMap<String, Vec<usize>>,
    user_ids: FnvHashMap<String, usize>,
    ids: FnvHashMap<(String, String), usize>,
    keys: Vec<(String, String)>,
    runs: Vec<i64>,
    users: Vec<FnvHashSet<usize>>,
}

impl Tally {
    /// Counts one row: `count` runs of `query` by `user`. `columns` gives the columns the text
    /// reads, or nothing when it cannot, and is asked once for each distinct text, as parsing is
    /// the expensive part. A row with no text is skipped.
    ///
    /// # Errors
    ///
    /// The error `columns` returns.
    pub fn add<E>(
        &mut self,
        query: &str,
        user: Option<&str>,
        count: i64,
        columns: impl FnOnce() -> Result<Vec<(String, String)>, E>,
    ) -> Result<(), E> {
        if query.is_empty() {
            return Ok(());
        }
        if !self.parsed.contains_key(query) {
            let mut found = BTreeSet::new();
            for key in columns()? {
                let next = self.keys.len();
                let id = *self.ids.entry(key.clone()).or_insert(next);
                if id == next {
                    self.keys.push(key);
                    self.runs.push(0);
                    self.users.push(FnvHashSet::default());
                }
                found.insert(id);
            }
            self.parsed
                .insert(query.to_owned(), found.into_iter().collect());
        }
        let user = user.filter(|u| !u.is_empty()).map(|u| {
            if let Some(&id) = self.user_ids.get(u) {
                id
            } else {
                let id = self.user_ids.len();
                self.user_ids.insert(u.to_owned(), id);
                id
            }
        });
        for &id in &self.parsed[query] {
            self.runs[id] = self.runs[id].saturating_add(count);
            if let Some(user) = user {
                self.users[id].insert(user);
            }
        }
        Ok(())
    }

    /// The columns counted, in the order of relation then column.
    pub fn finish(self) -> Vec<Counted> {
        let Self {
            keys, runs, users, ..
        } = self;
        let mut order: Vec<usize> = (0..keys.len()).collect();
        order.sort_unstable_by(|&a, &b| keys[a].cmp(&keys[b]));
        order
            .into_iter()
            .map(|id| Counted {
                relation: keys[id].0.clone(),
                column: keys[id].1.clone(),
                queries: runs[id],
                users: users[id].len(),
            })
            .collect()
    }
}

/// Python's `str.strip` removes these too, which Unicode's White_Space does not list.
fn blank(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// What a row of a warehouse's history is, by its text.
#[derive(Debug, PartialEq, Eq)]
pub enum Text {
    /// Nothing to check.
    Blank,
    /// The warehouse withheld it, as `redacted` says it does.
    Withheld,
    Shown,
}

/// Sets apart the empty and the withheld: a text that is `redacted` once stripped is withheld.
pub fn classify(text: &str, redacted: Option<&str>) -> Text {
    let stripped = text.trim_matches(blank);
    if stripped.is_empty() {
        Text::Blank
    } else if redacted == Some(stripped) {
        Text::Withheld
    } else {
        Text::Shown
    }
}

/// The note for `runs` withheld, none when there are none.
pub fn withheld_note(runs: i64) -> Option<String> {
    (runs != 0)
        .then(|| format!("{DATABRICKS_TEXT_ACCESS}; {runs} runs were redacted and not checked."))
}

#[cfg(test)]
mod tests {
    use super::*;

    const NONE: &[String] = &[];

    fn window<'a>(days: &'a str, users: &'a [String]) -> Window<'a> {
        Window {
            days,
            max_queries: "100",
            exclude_users: users,
        }
    }

    #[test]
    fn snowflake_reads_access_history_and_escapes_users() {
        let users = ["dbt_svc".to_string(), "O'Brien".to_string()];
        let sql = snowflake_sql(window("30", &users), false);
        assert!(sql.contains("lateral flatten(input => ah.direct_objects_accessed) f"));
        assert!(sql.contains("dateadd(day, -30, current_timestamp())"));
        assert!(sql.contains("upper(ah.user_name) not in ('DBT_SVC', 'O''BRIEN')"));
        assert!(snowflake_sql(window("1", NONE), true).contains("base_objects_accessed"));
        assert!(!snowflake_sql(window("1", NONE), true).contains("not in ('"));
    }

    #[test]
    fn bigquery_lowercases_the_region() {
        let users = ["bot@acme.iam".to_string()];
        let sql = bigquery_sql("acme", "EU", window("180", &users));
        assert!(sql.contains("from `acme`.`region-eu`.INFORMATION_SCHEMA.JOBS"));
        assert!(sql.contains("interval 180 day"));
        assert!(sql.contains("user_email not in ('bot@acme.iam')"));
        assert!(sql.ends_with("limit 100"));
    }

    #[test]
    fn a_tally_parses_each_text_once_and_skips_what_it_cannot_read() {
        let mut asked = Vec::new();
        let mut tally = Tally::default();
        for (text, user, count) in [
            ("q1", Some("ann"), 3),
            ("q1", Some("bob"), 2),
            ("q2 broken", Some("ann"), 9),
            ("", Some("ann"), 1),
        ] {
            tally
                .add::<()>(text, user, count, || {
                    asked.push(text);
                    Ok(if text.contains("broken") {
                        Vec::new()
                    } else {
                        ["status", "amount", "amount"]
                            .iter()
                            .map(|c| ("shop.orders".to_string(), (*c).to_string()))
                            .collect()
                    })
                })
                .unwrap();
        }
        assert_eq!(asked, ["q1", "q2 broken"]);
        let found = tally.finish();
        let names: Vec<_> = found
            .iter()
            .map(|c| (c.column.as_str(), c.queries, c.users))
            .collect();
        assert_eq!(names, [("amount", 5, 2), ("status", 5, 2)]);
    }

    #[test]
    fn days_past_the_range_of_an_integer_are_written_as_they_are() {
        let days = "1000000000000000000000000000000";
        assert!(databricks_sql(window(days, NONE)).contains(&format!("current_date(), {days})")));
    }

    #[test]
    fn history_sets_apart_the_empty_and_the_withheld() {
        let withheld = Some(DATABRICKS_REDACTED);
        assert_eq!(classify("select 1", withheld), Text::Shown);
        assert_eq!(classify(" <REDACTED>\u{1c}", withheld), Text::Withheld);
        assert_eq!(classify("<REDACTED>", None), Text::Shown);
        assert_eq!(classify(" \u{1f}\n", withheld), Text::Blank);
        assert!(
            withheld_note(6)
                .unwrap()
                .ends_with("; 6 runs were redacted and not checked.")
        );
        assert_eq!(withheld_note(0), None);
    }
}
