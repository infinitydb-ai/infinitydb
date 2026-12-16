//! SQLite schema, pragmas and helpers for the unified engine store.
//!
//! The database file is the single memory space: records, BM25 postings,
//! document lengths and key-value state live in the same file and the same
//! write-ahead log. One transaction updates all of them.

use rusqlite::{Connection, OpenFlags};

pub const SCHEMA_VERSION: &str = "1";

pub fn open(path: &str, max_ram_mb: u32) -> rusqlite::Result<Connection> {
    let conn = Connection::open(path)?;
    configure(&conn, max_ram_mb)?;
    init_schema(&conn)?;
    Ok(conn)
}

pub fn open_read_only(path: &str) -> rusqlite::Result<Connection> {
    Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)
}

/// Apply WAL and a page cache cap derived from the caller's memory budget.
/// About 75% of `max_ram_mb` goes to the SQLite page cache (in KiB, negative
/// `cache_size`), leaving headroom for SQ8 scan buffers and BM25 state. The
/// engine keeps no other unbounded in-process cache, and mmap is off so the
/// OS does not inflate RSS with mapped file pages.
pub fn configure(conn: &Connection, max_ram_mb: u32) -> rusqlite::Result<()> {
    let budget_kb = -((max_ram_mb.max(8) as i64) * 1024 * 3 / 4);
    conn.execute_batch(&format!(
        "PRAGMA journal_mode=WAL;
         PRAGMA synchronous=NORMAL;
         PRAGMA busy_timeout=5000;
         PRAGMA foreign_keys=ON;
         PRAGMA cache_size={budget_kb};
         PRAGMA mmap_size=0;"
    ))
}

pub fn init_schema(conn: &Connection) -> rusqlite::Result<()> {
    conn.execute_batch(
        r#"
        CREATE TABLE IF NOT EXISTS engine_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        -- One monotonic internal id per record. External ids are optional and
        -- unique; a record without one gets `m-<hex of internal id>`.
        CREATE TABLE IF NOT EXISTS records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            external_id TEXT UNIQUE,
            tenant TEXT NOT NULL DEFAULT 'default',
            session TEXT,
            kind TEXT NOT NULL DEFAULT 'memory',
            content TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL,
            vector BLOB,
            vector_scale REAL,
            vector_dim INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_records_scope ON records(tenant, session, kind);
        CREATE INDEX IF NOT EXISTS idx_records_created ON records(created_at);
        -- Expiry is checked on the write and search paths; without these two
        -- indexes every prune is a full scan, which makes ingest quadratic.
        CREATE INDEX IF NOT EXISTS idx_records_expires ON records(expires_at);

        -- BM25 inverted index. Written in the same transaction as the record.
        CREATE TABLE IF NOT EXISTS postings (
            term TEXT NOT NULL,
            record_id INTEGER NOT NULL,
            tf INTEGER NOT NULL,
            PRIMARY KEY (term, record_id)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_postings_record ON postings(record_id);

        CREATE TABLE IF NOT EXISTS doc_stats (
            record_id INTEGER PRIMARY KEY,
            doc_len INTEGER NOT NULL
        );

        -- Key-value agent state, with optional expiry.
        CREATE TABLE IF NOT EXISTS kv (
            tenant TEXT NOT NULL,
            session TEXT NOT NULL DEFAULT 'default',
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            updated_at REAL NOT NULL,
            expires_at REAL,
            PRIMARY KEY (tenant, session, key)
        );
        CREATE INDEX IF NOT EXISTS idx_kv_expires ON kv(expires_at);
        "#,
    )?;
    conn.execute(
        "INSERT OR IGNORE INTO engine_meta (key, value) VALUES ('schema_version', ?1)",
        [SCHEMA_VERSION],
    )?;
    Ok(())
}

pub fn table_exists(conn: &Connection, name: &str) -> rusqlite::Result<bool> {
    let count: i64 = conn.query_row(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?1",
        [name],
        |row| row.get(0),
    )?;
    Ok(count > 0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn configure_caps_page_cache_and_disables_mmap() {
        // A file-backed database: PRAGMA mmap_size returns no row for :memory:.
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "infinity-store-pragma-{}-{nanos}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let db = dir.join("pragma.sqlite");
        let conn = Connection::open(&db).unwrap();
        configure(&conn, 64).unwrap();
        let cache_size: i64 = conn
            .query_row("PRAGMA cache_size", [], |row| row.get(0))
            .unwrap();
        let mmap_size: i64 = conn
            .query_row("PRAGMA mmap_size", [], |row| row.get(0))
            .unwrap();
        // 75% of 64 MiB = 48 MiB = 49152 KiB, expressed as negative KiB.
        assert_eq!(cache_size, -49_152);
        assert_eq!(mmap_size, 0);
        drop(conn);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
