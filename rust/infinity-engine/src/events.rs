//! Append-only event log with temporal facts, provenance and deterministic replay.
//!
//! Events are immutable rows in event-time order. Each row stores the SHA-256
//! of its canonical body and the hash of the row before it, so a change to any
//! row breaks the chain at that row.
//!
//! Facts are not stored as mutable state. Replay derives them from `assert`
//! events in event-time order. A later `assert` for the same `(user, predicate)`
//! supersedes the earlier value for "now"; the earlier value stays reachable
//! through `as_of`. Nothing is deleted.

use std::collections::BTreeMap;

use rusqlite::{params, Connection, OptionalExtension, Transaction, TransactionBehavior};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::engine::{EngineError, Result};

/// Hash of the row before the first event.
pub const GENESIS_HASH: &str = "0000000000000000000000000000000000000000000000000000000000000000";

const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    user TEXT NOT NULL,
    session TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('remember', 'assert')),
    text TEXT NOT NULL,
    predicate TEXT,
    value TEXT,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_user_ts ON events(user, ts, seq);
"#;

/// An event to append. `kind` is `remember` (the event log stores a SHA-256
/// hash of its text) or `assert` (a typed fact `user.predicate = value`).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct NewEvent {
    pub ts: f64,
    pub user: String,
    #[serde(default)]
    pub session: Option<String>,
    pub kind: String,
    #[serde(default)]
    pub text: String,
    #[serde(default)]
    pub predicate: Option<String>,
    #[serde(default)]
    pub value: Option<String>,
}

/// A stored event row with its hash chain links.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Event {
    pub seq: i64,
    pub ts: f64,
    pub user: String,
    pub session: Option<String>,
    pub kind: String,
    pub text: String,
    pub predicate: Option<String>,
    pub value: Option<String>,
    pub prev_hash: String,
    pub hash: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ChainReport {
    pub events: usize,
    pub valid: bool,
    pub first_bad_seq: Option<i64>,
    pub head_hash: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct FactRecord {
    pub seq: i64,
    pub ts: f64,
    pub user: String,
    pub session: Option<String>,
    pub predicate: String,
    pub value: String,
    pub text: String,
    pub event_hash: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct StateFact {
    pub user: String,
    pub predicate: String,
    pub value: String,
    pub ts: f64,
    pub seq: i64,
    pub event_hash: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Change {
    pub user: String,
    pub predicate: String,
    pub old_value: String,
    pub new_value: String,
    pub old_ts: f64,
    pub new_ts: f64,
    pub old_seq: i64,
    pub new_seq: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Replay {
    pub ok: bool,
    pub chain: ChainReport,
    /// Every `assert` event, in event-time `(ts, seq)` order.
    pub facts: Vec<FactRecord>,
    /// Supersessions, in event-time order of the new fact.
    pub changes: Vec<Change>,
    /// Current value per `(user, predicate)`.
    pub state: Vec<StateFact>,
    pub state_digest: String,
}

/// The exact body a row's hash covers. Field order is fixed, so the JSON
/// bytes are the same on every machine.
#[derive(Serialize)]
struct HashBody<'a> {
    prev_hash: &'a str,
    ts: f64,
    user: &'a str,
    session: &'a Option<String>,
    kind: &'a str,
    text: &'a str,
    predicate: &'a Option<String>,
    value: &'a Option<String>,
}

fn hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push_str(&format!("{byte:02x}"));
    }
    out
}

fn sha256_hex(data: &[u8]) -> String {
    hex(&Sha256::digest(data))
}

fn hash_event(prev_hash: &str, event: &NewEvent) -> Result<String> {
    let body = HashBody {
        prev_hash,
        ts: event.ts,
        user: &event.user,
        session: &event.session,
        kind: &event.kind,
        text: &event.text,
        predicate: &event.predicate,
        value: &event.value,
    };
    let bytes = serde_json::to_vec(&body)?;
    Ok(sha256_hex(&bytes))
}

fn validate(event: &NewEvent) -> Result<()> {
    if !event.ts.is_finite() {
        return Err(EngineError::Message("event ts must be finite".into()));
    }
    if event.user.trim().is_empty() {
        return Err(EngineError::Message("event user must not be empty".into()));
    }
    match event.kind.as_str() {
        "remember" => Ok(()),
        "assert" => {
            let predicate = event.predicate.as_deref().unwrap_or("").trim();
            let value = event.value.as_deref().unwrap_or("").trim();
            if predicate.is_empty() || value.is_empty() {
                return Err(EngineError::Message(
                    "assert needs a non-empty predicate and value".into(),
                ));
            }
            Ok(())
        }
        other => Err(EngineError::Message(format!("unknown event kind: {other}"))),
    }
}

/// Create the event table on an existing connection (idempotent).
pub(crate) fn ensure_schema(conn: &Connection) -> Result<()> {
    conn.execute_batch(SCHEMA)?;
    Ok(())
}

/// Append one event inside an open transaction. The caller owns the commit,
/// so the event and its surrounding write become visible together or not at all.
pub(crate) fn append_tx(tx: &Transaction<'_>, input: &NewEvent) -> Result<Event> {
    validate(input)?;
    // The event log must stay usable after an erasure. For `remember` events it
    // stores a content hash, not the plaintext. The plaintext lives only in the
    // memory table, which `delete_memory` removes.
    let mut stored = input.clone();
    if stored.kind == "remember" {
        stored.text = format!("sha256:{}", sha256_hex(stored.text.as_bytes()));
    }
    let prev_hash: String = tx
        .query_row(
            "SELECT hash FROM events ORDER BY seq DESC LIMIT 1",
            [],
            |row| row.get(0),
        )
        .optional()?
        .unwrap_or_else(|| GENESIS_HASH.to_string());
    let hash = hash_event(&prev_hash, &stored)?;
    tx.execute(
        "INSERT INTO events (ts, user, session, kind, text, predicate, value, prev_hash, hash)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
        params![
            stored.ts,
            stored.user,
            stored.session,
            stored.kind,
            stored.text,
            stored.predicate,
            stored.value,
            prev_hash,
            hash
        ],
    )?;
    let seq = tx.last_insert_rowid();
    Ok(Event {
        seq,
        ts: stored.ts,
        user: stored.user.clone(),
        session: stored.session.clone(),
        kind: stored.kind.clone(),
        text: stored.text.clone(),
        predicate: stored.predicate.clone(),
        value: stored.value.clone(),
        prev_hash,
        hash,
    })
}

/// Append-only event log stored in SQLite. There is no update or delete API.
pub struct EventStore {
    conn: Connection,
}

impl EventStore {
    pub fn open(path: &str) -> Result<Self> {
        let conn = Connection::open(path)?;
        conn.execute_batch(
            "PRAGMA busy_timeout=5000;
             PRAGMA journal_mode=WAL;",
        )?;
        ensure_schema(&conn)?;
        Ok(Self { conn })
    }

    pub fn in_memory() -> Result<Self> {
        let conn = Connection::open_in_memory()?;
        ensure_schema(&conn)?;
        Ok(Self { conn })
    }

    /// Append one event. The new row links to the hash of the last row.
    /// The write takes the immediate lock first, so two writers cannot read
    /// the same head and fork the chain.
    pub fn append(&mut self, input: NewEvent) -> Result<Event> {
        let tx = self
            .conn
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let event = append_tx(&tx, &input)?;
        tx.commit()?;
        Ok(event)
    }

    /// All events in insertion order.
    pub fn events(&self) -> Result<Vec<Event>> {
        let mut stmt = self.conn.prepare(
            "SELECT seq, ts, user, session, kind, text, predicate, value, prev_hash, hash
             FROM events ORDER BY seq ASC",
        )?;
        let rows = stmt.query_map([], |row| {
            Ok(Event {
                seq: row.get(0)?,
                ts: row.get(1)?,
                user: row.get(2)?,
                session: row.get(3)?,
                kind: row.get(4)?,
                text: row.get(5)?,
                predicate: row.get(6)?,
                value: row.get(7)?,
                prev_hash: row.get(8)?,
                hash: row.get(9)?,
            })
        })?;
        let mut events = Vec::new();
        for row in rows {
            events.push(row?);
        }
        Ok(events)
    }

    /// Recompute every hash from the stored bodies and check the links.
    pub fn verify(&self) -> Result<ChainReport> {
        let events = self.events()?;
        let mut expected_prev = GENESIS_HASH.to_string();
        let mut first_bad_seq = None;
        let mut head_hash = GENESIS_HASH.to_string();
        for event in &events {
            let body = NewEvent {
                ts: event.ts,
                user: event.user.clone(),
                session: event.session.clone(),
                kind: event.kind.clone(),
                text: event.text.clone(),
                predicate: event.predicate.clone(),
                value: event.value.clone(),
            };
            let recomputed = hash_event(&event.prev_hash, &body)?;
            let linked = event.prev_hash == expected_prev;
            if first_bad_seq.is_none() && (!linked || recomputed != event.hash) {
                first_bad_seq = Some(event.seq);
            }
            expected_prev = event.hash.clone();
            head_hash = event.hash.clone();
        }
        Ok(ChainReport {
            events: events.len(),
            valid: first_bad_seq.is_none(),
            first_bad_seq,
            head_hash,
        })
    }

    fn facts(&self) -> Result<Vec<FactRecord>> {
        let mut stmt = self.conn.prepare(
            "SELECT seq, ts, user, session, predicate, value, text, hash
             FROM events WHERE kind = 'assert' ORDER BY ts ASC, seq ASC",
        )?;
        let rows = stmt.query_map([], |row| {
            Ok(FactRecord {
                seq: row.get(0)?,
                ts: row.get(1)?,
                user: row.get(2)?,
                session: row.get(3)?,
                predicate: row.get(4)?,
                value: row.get(5)?,
                text: row.get(6)?,
                event_hash: row.get(7)?,
            })
        })?;
        let mut facts = Vec::new();
        for row in rows {
            facts.push(row?);
        }
        Ok(facts)
    }

    /// Derive current facts, supersessions and a state digest from the log.
    /// `ok` is false when the hash chain is broken.
    pub fn replay(&self) -> Result<Replay> {
        let chain = self.verify()?;
        let facts = self.facts()?;
        let mut current: BTreeMap<(String, String), StateFact> = BTreeMap::new();
        let mut changes: Vec<Change> = Vec::new();
        for fact in &facts {
            let key = (fact.user.clone(), fact.predicate.clone());
            if let Some(prev) = current.get(&key) {
                if prev.value != fact.value {
                    changes.push(Change {
                        user: fact.user.clone(),
                        predicate: fact.predicate.clone(),
                        old_value: prev.value.clone(),
                        new_value: fact.value.clone(),
                        old_ts: prev.ts,
                        new_ts: fact.ts,
                        old_seq: prev.seq,
                        new_seq: fact.seq,
                    });
                }
            }
            current.insert(
                key,
                StateFact {
                    user: fact.user.clone(),
                    predicate: fact.predicate.clone(),
                    value: fact.value.clone(),
                    ts: fact.ts,
                    seq: fact.seq,
                    event_hash: fact.event_hash.clone(),
                },
            );
        }
        let state: Vec<StateFact> = current.into_values().collect();
        let payload = serde_json::json!({
            "state": state
                .iter()
                .map(|s| (&s.user, &s.predicate, &s.value, s.ts, s.seq, &s.event_hash))
                .collect::<Vec<_>>(),
            "changes": changes
                .iter()
                .map(|c| (
                    &c.user,
                    &c.predicate,
                    &c.old_value,
                    &c.new_value,
                    c.old_ts,
                    c.new_ts,
                    c.old_seq,
                    c.new_seq,
                ))
                .collect::<Vec<_>>(),
        });
        let state_digest = sha256_hex(&serde_json::to_vec(&payload)?);
        Ok(Replay {
            ok: chain.valid,
            chain,
            facts,
            changes,
            state,
            state_digest,
        })
    }

    /// Check the chain and compare its head with a head hash retained
    /// elsewhere. This is the only way to detect events cut off the tail:
    /// a shortened chain is internally valid.
    pub fn verify_head(&self, expected_head: &str) -> Result<ChainReport> {
        let mut report = self.verify()?;
        if report.valid && report.head_hash != expected_head {
            report.valid = false;
        }
        Ok(report)
    }

    /// State as it stood at `ts`: only facts asserted at or before `ts`.
    /// Fails closed when the hash chain is broken.
    pub fn as_of(&self, ts: f64) -> Result<Vec<StateFact>> {
        let chain = self.verify()?;
        if !chain.valid {
            return Err(EngineError::Message(format!(
                "event hash chain is broken at seq {:?}",
                chain.first_bad_seq
            )));
        }
        let mut current: BTreeMap<(String, String), StateFact> = BTreeMap::new();
        for fact in self.facts()? {
            if fact.ts > ts {
                break;
            }
            current.insert(
                (fact.user.clone(), fact.predicate.clone()),
                StateFact {
                    user: fact.user.clone(),
                    predicate: fact.predicate.clone(),
                    value: fact.value.clone(),
                    ts: fact.ts,
                    seq: fact.seq,
                    event_hash: fact.event_hash.clone(),
                },
            );
        }
        Ok(current.into_values().collect())
    }
}
