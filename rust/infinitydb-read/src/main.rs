//! A second implementation of the InfinityDB v1 memory format.
//!
//! The Python package is the reference implementation, which makes any promise
//! about it self-referential: "your memory is readable in ten years" is only a
//! structural claim if something that is not that code can read it. This binary
//! reads the format from the file alone — no Python, no package, no network —
//! and reproduces the two checks the Python side performs:
//!
//! 1. the format stamp (`infinitydb_schema_meta.format_version`), refusing a
//!    file newer than the version this reader knows;
//! 2. every L6 proof, recomputing `sha256(fact + source_log_id)` and checking
//!    that the recorded character range of the raw log still holds the fact.
//!
//! Exit codes: 0 ok, 1 not a readable memory, 3 newer format than this reader,
//! 4 a proof did not verify.

use rusqlite::{Connection, OpenFlags};
use sha2::{Digest, Sha256};
use std::env;
use std::process::ExitCode;

/// The newest format this reader understands. A file stamped higher is refused
/// rather than guessed at, which is the rule the Python reader follows too.
const READER_VERSION: i64 = 1;

struct Meta {
    version: Option<i64>,
    created_at: Option<f64>,
    tenant: Option<String>,
    writer: Option<String>,
}

fn hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push_str(&format!("{byte:02x}"));
    }
    out
}

fn table_exists(conn: &Connection, name: &str) -> rusqlite::Result<bool> {
    let count: i64 = conn.query_row(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?1",
        [name],
        |row| row.get(0),
    )?;
    Ok(count > 0)
}

fn read_meta(conn: &Connection) -> rusqlite::Result<Meta> {
    let mut meta = Meta {
        version: None,
        created_at: None,
        tenant: None,
        writer: None,
    };
    if !table_exists(conn, "infinitydb_schema_meta")? {
        return Ok(meta);
    }
    let mut stmt = conn.prepare("SELECT key, value FROM infinitydb_schema_meta")?;
    let rows = stmt.query_map([], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
    })?;
    for row in rows {
        let (key, value) = row?;
        match key.as_str() {
            "format_version" => meta.version = value.parse().ok(),
            "format_created_at" => meta.created_at = value.parse().ok(),
            "tenant_id" => meta.tenant = Some(value),
            "format_writer" => meta.writer = Some(value),
            _ => {}
        }
    }
    Ok(meta)
}

fn count_atoms(conn: &Connection) -> rusqlite::Result<i64> {
    if !table_exists(conn, "l1_atoms")? {
        return Ok(0);
    }
    conn.query_row("SELECT COUNT(*) FROM l1_atoms", [], |row| row.get(0))
}

struct ProofRow {
    atom_id: String,
    hash: String,
    source_log_id: String,
    char_start: i64,
    char_end: i64,
    fact: String,
    raw: Option<String>,
}

fn proofs(conn: &Connection) -> rusqlite::Result<Vec<ProofRow>> {
    if !table_exists(conn, "l6_proof")? || !table_exists(conn, "l1_atoms")? {
        return Ok(Vec::new());
    }
    let mut stmt = conn.prepare(
        "SELECT p.atom_id, p.hash, p.source_log_id, p.char_start, p.char_end, a.fact, l.raw
         FROM l6_proof p
         JOIN l1_atoms a ON a.id = p.atom_id
         LEFT JOIN l0_logs l ON l.id = p.source_log_id
         ORDER BY p.atom_id",
    )?;
    let rows = stmt.query_map([], |row| {
        Ok(ProofRow {
            atom_id: row.get(0)?,
            hash: row.get(1)?,
            source_log_id: row.get(2)?,
            char_start: row.get(3)?,
            char_end: row.get(4)?,
            fact: row.get(5)?,
            raw: row.get(6)?,
        })
    })?;
    rows.collect()
}

/// Same rule as `infinitydb.core.proof.verify_proof`: the digest is over
/// `fact + source_log_id`, and the recorded range of the raw log must still
/// hold exactly that fact.
fn verify(proof: &ProofRow) -> bool {
    let raw = match &proof.raw {
        Some(raw) => raw,
        None => return false,
    };
    let raw_chars: Vec<char> = raw.chars().collect();
    if proof.char_start < 0 || proof.char_end < proof.char_start {
        return false;
    }
    let start = proof.char_start as usize;
    let end = proof.char_end as usize;
    if end > raw_chars.len() {
        return false;
    }
    let slice: String = raw_chars[start..end].iter().collect();
    if slice != proof.fact {
        return false;
    }
    let mut hasher = Sha256::new();
    hasher.update(proof.fact.as_bytes());
    hasher.update(proof.source_log_id.as_bytes());
    hex(&hasher.finalize()) == proof.hash
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    let path = match args.first() {
        Some(path) => path.clone(),
        None => {
            eprintln!("usage: infinitydb-read <memory.sqlite> [--facts]");
            return ExitCode::from(1);
        }
    };
    let show_facts = args.iter().any(|a| a == "--facts");

    let conn = match Connection::open_with_flags(&path, OpenFlags::SQLITE_OPEN_READ_ONLY) {
        Ok(conn) => conn,
        Err(err) => {
            eprintln!("{path}: cannot open read-only ({err})");
            return ExitCode::from(1);
        }
    };

    let meta = match read_meta(&conn) {
        Ok(meta) => meta,
        Err(err) => {
            eprintln!("{path}: not a memory file ({err})");
            return ExitCode::from(1);
        }
    };

    if let Some(version) = meta.version {
        if version > READER_VERSION {
            eprintln!(
                "{path}: format v{version} is newer than this reader (v{READER_VERSION}); \
                 refusing to guess"
            );
            return ExitCode::from(3);
        }
    }

    let atoms = match count_atoms(&conn) {
        Ok(n) => n,
        Err(err) => {
            eprintln!("{path}: cannot count atoms ({err})");
            return ExitCode::from(1);
        }
    };

    let rows = match proofs(&conn) {
        Ok(rows) => rows,
        Err(err) => {
            eprintln!("{path}: cannot read proofs ({err})");
            return ExitCode::from(1);
        }
    };
    let mut failed = Vec::new();
    for proof in &rows {
        if !verify(proof) {
            failed.push(proof.atom_id.clone());
        }
    }

    let label = match meta.version {
        Some(version) => format!("v{version}"),
        None => "legacy (pre-stamp)".to_string(),
    };
    println!(
        "{path}: format {label} (rust reader v{READER_VERSION}), tenant {}, writer {}, {atoms} atoms",
        meta.tenant.as_deref().unwrap_or("-"),
        meta.writer.as_deref().unwrap_or("-"),
    );
    if let Some(created) = meta.created_at {
        println!("created         {created:.0}");
    }
    println!("proofs          {} checked, {} failed", rows.len(), failed.len());

    if show_facts {
        let mut stmt = match conn.prepare("SELECT fact FROM l1_atoms ORDER BY ts, id") {
            Ok(stmt) => stmt,
            Err(err) => {
                eprintln!("{path}: cannot read facts ({err})");
                return ExitCode::from(1);
            }
        };
        let facts = stmt.query_map([], |row| row.get::<_, String>(0));
        match facts {
            Ok(facts) => {
                for fact in facts.flatten() {
                    println!("{fact}");
                }
            }
            Err(err) => {
                eprintln!("{path}: cannot read facts ({err})");
                return ExitCode::from(1);
            }
        }
    }

    if !failed.is_empty() {
        for atom in failed {
            eprintln!("proof failed: {atom}");
        }
        return ExitCode::from(4);
    }
    ExitCode::SUCCESS
}
