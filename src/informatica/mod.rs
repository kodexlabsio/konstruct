//! Informatica PowerCenter repository exports (`POWERMART` XML), read and never run, as the SQL
//! that computes what each mapping writes.
//!
//! A mapping is a graph of transformation instances joined by connectors. Each instance becomes a
//! common table expression over the ones that feed it, and each target becomes one
//! `CREATE TABLE ... AS WITH ...` statement, which Konstruct's SQL analysis reads as it reads a dbt
//! model: the written table has its columns, column lineage and formulas from that one
//! implementation. Mapplets are expanded in place. Sessions and workflows are the tasks that run
//! mappings, and a workflow's links are the dependencies between them.

pub mod expr;
mod mapping;
#[cfg(feature = "python")]
pub mod python;

use std::collections::HashMap;

use roxmltree::Node;
use serde::Serialize;

pub use mapping::Statement;
use mapping::{Folder, Mapping, Port, Trans};

use crate::xmlin::{self, LIMITS, attr, children};

/// A mapping's SQL.
#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct MappingOut {
    pub name: String,
    pub description: String,
    pub dialect: Option<String>,
    pub statements: Vec<Statement>,
    pub warnings: Vec<String>,
}

#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct SessionOut {
    pub name: String,
    pub mapping: String,
}

#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct TaskOut {
    pub name: String,
    /// `Start`, `Session`, `Command`, `Email`, `Decision` and the like.
    pub task_type: String,
    /// The session it runs, for a session task.
    pub session: String,
}

#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct LinkOut {
    pub from: String,
    pub to: String,
    pub condition: String,
}

#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct WorkflowOut {
    pub name: String,
    pub description: String,
    pub tasks: Vec<TaskOut>,
    pub links: Vec<LinkOut>,
}

#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct FolderOut {
    pub name: String,
    pub mappings: Vec<MappingOut>,
    pub sessions: Vec<SessionOut>,
    pub workflows: Vec<WorkflowOut>,
}

/// What an export holds.
#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct Export {
    pub name: String,
    pub folders: Vec<FolderOut>,
    pub warnings: Vec<String>,
}

/// The most mappings and transformation instances in one export.
pub const MAX_INSTANCES: usize = 200_000;

fn port(node: Node) -> Port {
    let kinds = attr(node, "PORTTYPE")
        .split('/')
        .map(|k| k.trim().to_ascii_uppercase())
        .filter(|k| !k.is_empty())
        .collect();
    let mut extra = HashMap::new();
    for a in node.attributes() {
        extra.insert(a.name().to_ascii_lowercase(), a.value().to_string());
    }
    Port {
        name: attr(node, "NAME").to_string(),
        kinds,
        expr: attr(node, "EXPRESSION").trim().to_string(),
        expr_type: attr(node, "EXPRESSIONTYPE").to_ascii_uppercase(),
        group: attr(node, "GROUP").to_string(),
        extra,
    }
}

fn transformation(node: Node) -> Trans {
    let mut attrs = HashMap::new();
    for a in children(node, "TABLEATTRIBUTE") {
        attrs.insert(
            attr(a, "NAME").to_ascii_lowercase(),
            attr(a, "VALUE").to_string(),
        );
    }
    // A Union is saved as a Custom Transformation made from the Union template.
    attrs.insert(
        "@template".to_string(),
        attr(node, "TEMPLATENAME").to_ascii_lowercase(),
    );
    Trans::new(
        attr(node, "NAME").to_string(),
        attr(node, "TYPE").to_ascii_lowercase(),
        children(node, "TRANSFORMFIELD").map(port).collect(),
        attrs,
        children(node, "GROUP")
            .map(|g| {
                (
                    attr(g, "NAME").to_string(),
                    attr(g, "TYPE").to_ascii_uppercase(),
                    attr(g, "EXPRESSION").trim().to_string(),
                )
            })
            .collect(),
    )
}

fn mapping(node: Node) -> Mapping {
    let transformations: HashMap<String, Trans> = children(node, "TRANSFORMATION")
        .map(|t| (attr(t, "NAME").to_string(), transformation(t)))
        .collect();
    Mapping {
        name: attr(node, "NAME").to_string(),
        description: attr(node, "DESCRIPTION").to_string(),
        transformations,
        instances: children(node, "INSTANCE")
            .map(|i| mapping::Instance {
                name: attr(i, "NAME").to_string(),
                transformation: attr(i, "TRANSFORMATION_NAME").to_string(),
                ttype: attr(i, "TRANSFORMATION_TYPE").to_ascii_lowercase(),
                itype: attr(i, "TYPE").to_ascii_uppercase(),
                sources: children(i, "ASSOCIATED_SOURCE_INSTANCE")
                    .map(|s| attr(s, "NAME").to_string())
                    .collect(),
            })
            .collect(),
        connectors: children(node, "CONNECTOR")
            .map(|c| mapping::Connector {
                from: attr(c, "FROMINSTANCE").to_string(),
                from_field: attr(c, "FROMFIELD").to_string(),
                to: attr(c, "TOINSTANCE").to_string(),
                to_field: attr(c, "TOFIELD").to_string(),
            })
            .collect(),
    }
}

/// Each shortcut of a folder made a name of the object it refers to, where the export holds it:
/// in the folder it names, or in the folder itself when that is not in the export.
fn shortcuts(folders: &mut [(Node, Folder)]) {
    let mut found: Vec<(usize, String, Found)> = Vec::new();
    for (at, (node, _)) in folders.iter().enumerate() {
        for s in children(*node, "SHORTCUT") {
            let (name, target) = (attr(s, "NAME"), attr(s, "REFOBJECTNAME"));
            let wanted = attr(s, "FOLDERNAME");
            let order = folders
                .iter()
                .enumerate()
                .filter(|(_, (_, f))| f.name == wanted)
                .map(|(i, _)| i)
                .chain([at]);
            for i in order {
                let f = &folders[i].1;
                let named = |d: &mapping::Definition| mapping::Definition {
                    table: target.to_string(),
                    ..d.clone()
                };
                let hit = f
                    .sources
                    .get(target)
                    .map(|d| Found::Source(named(d)))
                    .or_else(|| f.targets.get(target).map(|d| Found::Target(named(d))))
                    .or_else(|| {
                        f.transformations
                            .get(target)
                            .map(|t| Found::Transformation(t.clone()))
                    });
                if let Some(hit) = hit {
                    found.push((at, name.to_string(), hit));
                    break;
                }
            }
        }
    }
    for (at, name, hit) in found {
        let folder = &mut folders[at].1;
        match hit {
            Found::Source(d) => {
                folder.sources.entry(name).or_insert(d);
            }
            Found::Target(d) => {
                folder.targets.entry(name).or_insert(d);
            }
            Found::Transformation(t) => {
                folder.transformations.entry(name).or_insert(t);
            }
        }
    }
}

enum Found {
    Source(mapping::Definition),
    Target(mapping::Definition),
    Transformation(mapping::Trans),
}

fn definitions(folder: Node, tag: &str, fields: &str) -> HashMap<String, mapping::Definition> {
    children(folder, tag)
        .map(|s| {
            (
                attr(s, "NAME").to_string(),
                mapping::Definition {
                    table: String::new(),
                    owner: attr(s, "OWNERNAME").to_string(),
                    database_type: attr(s, "DATABASETYPE").to_string(),
                    fields: children(s, fields)
                        .map(|f| attr(f, "NAME").to_string())
                        .collect(),
                },
            )
        })
        .collect()
}

/// What a session may set on a transformation that changes the rows a mapping reads or the table
/// it writes.
const OVERRIDES: [&str; 6] = [
    "sql query",
    "source filter",
    "user defined join",
    "target table name",
    "table name prefix",
    "owner name",
];

/// Reads the export in `text`.
///
/// # Errors
///
/// The text is not XML within the limits of [`LIMITS`], or is not a PowerCenter export.
pub fn read(name: &str, text: &str) -> Result<Export, String> {
    let cleaned = xmlin::clean(text, &LIMITS)?;
    let document = xmlin::parse(&cleaned, &LIMITS)?;
    let root = document.root_element();
    if root.tag_name().name() != "POWERMART" {
        return Err(format!(
            "not a PowerCenter export: it starts with <{}>",
            root.tag_name().name()
        ));
    }
    let mut export = Export {
        name: name.to_string(),
        ..Export::default()
    };
    let instances = document
        .descendants()
        .filter(|n| n.has_tag_name("INSTANCE"))
        .count();
    if instances > MAX_INSTANCES {
        return Err(format!(
            "the export has more than {MAX_INSTANCES} instances"
        ));
    }
    let mut written = 0usize;
    let mut folders: Vec<(Node, Folder)> = document
        .descendants()
        .filter(|n| n.has_tag_name("FOLDER"))
        .map(|folder_node| {
            let folder = Folder {
                name: attr(folder_node, "NAME").to_string(),
                sources: definitions(folder_node, "SOURCE", "SOURCEFIELD"),
                targets: definitions(folder_node, "TARGET", "TARGETFIELD"),
                mapplets: children(folder_node, "MAPPLET")
                    .map(|m| (attr(m, "NAME").to_string(), mapping(m)))
                    .collect(),
                transformations: children(folder_node, "TRANSFORMATION")
                    .map(|t| (attr(t, "NAME").to_string(), transformation(t)))
                    .collect(),
            };
            (folder_node, folder)
        })
        .collect();
    shortcuts(&mut folders);
    for (folder_node, folder) in folders {
        let mut out = FolderOut {
            name: folder.name.clone(),
            ..FolderOut::default()
        };
        for m in children(folder_node, "MAPPING") {
            if written > mapping::MAX_SQL {
                out.mappings.push(MappingOut {
                    name: attr(m, "NAME").to_string(),
                    description: String::new(),
                    dialect: None,
                    statements: Vec::new(),
                    warnings: vec![format!(
                        "the export has made more than {} MiB of SQL; this mapping is not read",
                        mapping::MAX_SQL >> 20
                    )],
                });
                continue;
            }
            let compiled = mapping::compile(&folder, &mapping(m));
            written += compiled
                .statements
                .iter()
                .map(|s| s.sql.len())
                .sum::<usize>();
            out.mappings.push(compiled);
        }
        let mut session_of: HashMap<String, String> = HashMap::new();
        for s in folder_node
            .descendants()
            .filter(|n| n.has_tag_name("SESSION"))
        {
            let session = SessionOut {
                name: attr(s, "NAME").to_string(),
                mapping: attr(s, "MAPPINGNAME").to_string(),
            };
            session_of.insert(session.name.clone(), session.mapping.clone());
            // What a session sets on a transformation takes the place of what the mapping holds,
            // and Konstruct reads the mapping's, so each is said.
            for inst in s
                .descendants()
                .filter(|n| n.has_tag_name("SESSTRANSFORMATIONINST"))
            {
                for a in inst
                    .descendants()
                    .filter(|n| n.has_tag_name("ATTRIBUTE") || n.has_tag_name("TABLEATTRIBUTE"))
                {
                    let key = attr(a, "NAME").to_ascii_lowercase();
                    if OVERRIDES.contains(&key.as_str()) && !attr(a, "VALUE").trim().is_empty() {
                        let message = format!(
                            "the session `{}` sets `{}` on `{}`, which takes the place of what the mapping holds; Konstruct reads the mapping's",
                            session.name,
                            attr(a, "NAME"),
                            attr(inst, "SINSTANCENAME")
                        );
                        if let Some(m) = out.mappings.iter_mut().find(|m| m.name == session.mapping)
                        {
                            m.warnings.push(message);
                        }
                    }
                }
            }
            out.sessions.push(session);
        }
        for w in children(folder_node, "WORKFLOW") {
            let mut workflow = WorkflowOut {
                name: attr(w, "NAME").to_string(),
                description: attr(w, "DESCRIPTION").to_string(),
                ..WorkflowOut::default()
            };
            for t in w.descendants().filter(|n| n.has_tag_name("TASKINSTANCE")) {
                let task_type = attr(t, "TASKTYPE").to_string();
                let task = attr(t, "TASKNAME");
                workflow.tasks.push(TaskOut {
                    name: attr(t, "NAME").to_string(),
                    session: if task_type.eq_ignore_ascii_case("session") {
                        task.to_string()
                    } else {
                        String::new()
                    },
                    task_type,
                });
            }
            for l in w.descendants().filter(|n| n.has_tag_name("WORKFLOWLINK")) {
                workflow.links.push(LinkOut {
                    from: attr(l, "FROMTASK").to_string(),
                    to: attr(l, "TOTASK").to_string(),
                    condition: attr(l, "CONDITION").trim().to_string(),
                });
            }
            out.workflows.push(workflow);
        }
        export.folders.push(out);
    }
    Ok(export)
}

#[cfg(test)]
mod expr_tests;
#[cfg(test)]
mod tests;
