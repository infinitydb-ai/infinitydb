//! The v1 fixture, read by the second implementation.
//!
//! These tests point at the same committed file the Python suite must read, so
//! "the format is language-independent" is a build step rather than a claim.

use std::path::PathBuf;
use std::process::Command;

fn fixture() -> PathBuf {
    // rust/infinitydb-read/tests -> repository root
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/format/v1.sqlite")
}

fn binary() -> PathBuf {
    // cargo sets this for integration tests.
    PathBuf::from(env!("CARGO_BIN_EXE_infinitydb-read"))
}

#[test]
fn the_committed_fixture_reads_and_verifies() {
    let output = Command::new(binary())
        .arg(fixture())
        .arg("--facts")
        .output()
        .expect("run the reader");
    assert!(output.status.success(), "exit status {:?}", output.status.code());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("format v1 (rust reader v1)"), "{stdout}");
    assert!(stdout.contains("6 atoms"), "{stdout}");
    assert!(stdout.contains("6 checked, 0 failed"), "{stdout}");
    assert!(stdout.contains("I live in Bengaluru"), "{stdout}");
    assert!(stdout.contains("I moved to Lisbon"), "{stdout}");
}

#[test]
fn a_newer_format_is_refused() {
    let dir = std::env::temp_dir().join(format!("infinitydb-rust-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let copy = dir.join("future.sqlite");
    std::fs::copy(fixture(), &copy).unwrap();
    {
        let conn = rusqlite::Connection::open(&copy).unwrap();
        conn.execute(
            "UPDATE infinitydb_schema_meta SET value = '99' WHERE key = 'format_version'",
            [],
        )
        .unwrap();
    }
    let output = Command::new(binary()).arg(&copy).output().unwrap();
    assert_eq!(output.status.code(), Some(3));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(stderr.contains("newer than this reader"), "{stderr}");
    std::fs::remove_dir_all(&dir).ok();
}

#[test]
fn a_file_that_is_not_a_memory_is_refused() {
    let dir = std::env::temp_dir().join(format!("infinitydb-rust-junk-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let junk = dir.join("junk.sqlite");
    std::fs::write(&junk, b"not a database").unwrap();
    let output = Command::new(binary()).arg(&junk).output().unwrap();
    assert_eq!(output.status.code(), Some(1));
    std::fs::remove_dir_all(&dir).ok();
}
