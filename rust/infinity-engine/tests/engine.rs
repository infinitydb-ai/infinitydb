use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use infinity_engine::{AddMemory, Engine, SearchRequest};
use rusqlite::{params, Connection};
use serde_json::json;

fn temp_dir(tag: &str) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "infinity-engine-{tag}-{}-{nanos}",
        std::process::id()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn add(engine: &mut Engine, tenant: &str, session: Option<&str>, content: &str) -> i64 {
    let record = engine
        .add_memory(AddMemory {
            tenant: Some(tenant.to_string()),
            session: session.map(str::to_string),
            content: content.to_string(),
            ..Default::default()
        })
        .unwrap();
    record.id
}

fn search(engine: &mut Engine, req: SearchRequest) -> infinity_engine::SearchResponse {
    engine.search(req).unwrap()
}

#[test]
fn memory_budget_caps_page_cache_and_disables_mmap() {
    let dir = temp_dir("cache");
    let path = dir.join("cache.sqlite");
    let conn = infinity_engine::store::open(path.to_str().unwrap(), 64).unwrap();
    let cache_kib: i64 = conn
        .query_row("PRAGMA cache_size", [], |row| row.get(0))
        .unwrap();
    let mmap_size: i64 = conn
        .query_row("PRAGMA mmap_size", [], |row| row.get(0))
        .unwrap();
    // 75% of 64 MiB = 48 MiB = 49152 KiB, expressed as a negative KiB value.
    assert_eq!(cache_kib, -49152);
    assert_eq!(mmap_size, 0);
    drop(conn);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn write_updates_record_postings_and_stats_together() {
    let mut engine = Engine::in_memory().unwrap();
    add(
        &mut engine,
        "alice",
        None,
        "The customer asked for a credit decision review",
    );
    add(&mut engine, "alice", None, "Invoice paid late in March");
    add(&mut engine, "alice", None, "Prefers email contact");

    let stats = engine.stats().unwrap();
    assert_eq!(stats["records"], 3);
    assert!(stats["postings"].as_i64().unwrap() > 0);

    let response = search(
        &mut engine,
        SearchRequest {
            query: Some("credit decision".into()),
            tenant: Some("alice".into()),
            ..Default::default()
        },
    );
    assert_eq!(response.mode, "lexical");
    assert_eq!(response.results.len(), 1);
    assert!(response.results[0].content.contains("credit decision"));
    assert!(response.results[0].bm25_score.unwrap() > 0.0);
}

#[test]
fn prefilter_isolates_tenants_and_sessions_before_scoring() {
    let mut engine = Engine::in_memory().unwrap();
    add(
        &mut engine,
        "alice",
        Some("s1"),
        "reset password for the portal",
    );
    add(
        &mut engine,
        "bob",
        Some("s1"),
        "reset password for the portal",
    );
    add(
        &mut engine,
        "alice",
        Some("s2"),
        "reset password for the portal",
    );

    let alice_s1 = search(
        &mut engine,
        SearchRequest {
            query: Some("reset password".into()),
            tenant: Some("alice".into()),
            session: Some("s1".into()),
            ..Default::default()
        },
    );
    assert_eq!(alice_s1.results.len(), 1);
    assert_eq!(alice_s1.results[0].tenant, "alice");
    assert_eq!(alice_s1.results[0].session.as_deref(), Some("s1"));
    assert_eq!(alice_s1.lexical_candidates, 1);

    let alice_all = search(
        &mut engine,
        SearchRequest {
            query: Some("reset password".into()),
            tenant: Some("alice".into()),
            ..Default::default()
        },
    );
    assert_eq!(alice_all.results.len(), 2);

    let bob = search(
        &mut engine,
        SearchRequest {
            query: Some("reset password".into()),
            tenant: Some("bob".into()),
            ..Default::default()
        },
    );
    assert_eq!(bob.results.len(), 1);
    assert_eq!(bob.results[0].tenant, "bob");
}

#[test]
fn hybrid_search_fuses_bm25_and_vector_ranks() {
    let mut engine = Engine::in_memory().unwrap();
    engine
        .add_memory(AddMemory {
            memory_id: Some("alpha".into()),
            tenant: Some("t".into()),
            content: "quarterly revenue report".into(),
            vector: Some(vec![1.0, 0.0, 0.0]),
            ..Default::default()
        })
        .unwrap();
    engine
        .add_memory(AddMemory {
            memory_id: Some("beta".into()),
            tenant: Some("t".into()),
            content: "the cat sat on the mat".into(),
            vector: Some(vec![0.0, 1.0, 0.0]),
            ..Default::default()
        })
        .unwrap();

    let response = search(
        &mut engine,
        SearchRequest {
            query: Some("cat".into()),
            vector: Some(vec![0.0, 1.0, 0.0]),
            tenant: Some("t".into()),
            ..Default::default()
        },
    );
    assert_eq!(response.mode, "hybrid");
    assert_eq!(response.results[0].external_id, "beta");
    assert_eq!(response.results[0].bm25_rank, Some(1));
    assert_eq!(response.results[0].vector_rank, Some(1));
    assert!(response.results[0].vector_score.unwrap() > 0.99);

    let stats = engine.stats().unwrap();
    assert_eq!(stats["vectors"], 2);
}

#[test]
fn vector_only_search_returns_nearest_first() {
    let mut engine = Engine::in_memory().unwrap();
    for (id, vec) in [
        ("x", vec![1.0f32, 0.0, 0.0]),
        ("y", vec![0.0, 1.0, 0.0]),
        ("z", vec![0.0, 0.0, 1.0]),
    ] {
        engine
            .add_memory(AddMemory {
                memory_id: Some(id.into()),
                content: format!("record {id}"),
                vector: Some(vec),
                ..Default::default()
            })
            .unwrap();
    }
    let response = search(
        &mut engine,
        SearchRequest {
            vector: Some(vec![0.9, 0.1, 0.0]),
            ..Default::default()
        },
    );
    assert_eq!(response.mode, "vector");
    let ids: Vec<&str> = response
        .results
        .iter()
        .map(|r| r.external_id.as_str())
        .collect();
    assert_eq!(ids, vec!["x", "y", "z"]);
    // A vector of another dimension is ignored rather than scored wrongly.
    let other_dim = search(
        &mut engine,
        SearchRequest {
            vector: Some(vec![0.9, 0.1]),
            ..Default::default()
        },
    );
    assert!(other_dim.results.is_empty());
}

#[test]
fn upsert_with_same_id_replaces_index_entries() {
    let mut engine = Engine::in_memory().unwrap();
    engine
        .add_memory(AddMemory {
            memory_id: Some("same".into()),
            content: "oldword alpha".into(),
            ..Default::default()
        })
        .unwrap();
    engine
        .add_memory(AddMemory {
            memory_id: Some("same".into()),
            content: "newword omega".into(),
            ..Default::default()
        })
        .unwrap();
    assert_eq!(engine.stats().unwrap()["records"], 1);
    let old = search(
        &mut engine,
        SearchRequest {
            query: Some("oldword".into()),
            ..Default::default()
        },
    );
    assert!(old.results.is_empty());
    let new = search(
        &mut engine,
        SearchRequest {
            query: Some("newword".into()),
            ..Default::default()
        },
    );
    assert_eq!(new.results.len(), 1);
    assert_eq!(new.results[0].content, "newword omega");
}

#[test]
fn delete_memory_removes_record_and_postings() {
    let mut engine = Engine::in_memory().unwrap();
    engine
        .add_memory(AddMemory {
            memory_id: Some("gone".into()),
            content: "temporary secret token".into(),
            ..Default::default()
        })
        .unwrap();
    assert!(engine.delete_memory("gone", None).unwrap());
    assert!(!engine.delete_memory("gone", None).unwrap());
    let stats = engine.stats().unwrap();
    assert_eq!(stats["records"], 0);
    assert_eq!(stats["postings"], 0);
    let response = search(
        &mut engine,
        SearchRequest {
            query: Some("secret".into()),
            ..Default::default()
        },
    );
    assert!(response.results.is_empty());
}

#[test]
fn expired_records_are_pruned_and_never_returned() {
    let mut engine = Engine::in_memory().unwrap();
    engine
        .add_memory(AddMemory {
            content: "short lived note about credit".into(),
            ttl_seconds: Some(-1),
            ..Default::default()
        })
        .unwrap();
    let response = search(
        &mut engine,
        SearchRequest {
            query: Some("credit".into()),
            ..Default::default()
        },
    );
    assert!(response.results.is_empty());
    assert_eq!(engine.stats().unwrap()["records"], 0);
}

#[test]
fn token_budget_limits_result_packing() {
    let mut engine = Engine::in_memory().unwrap();
    for i in 0..4 {
        let text = format!("credit policy paragraph number {i} ").repeat(4);
        add(&mut engine, "t", None, text.trim());
    }
    let response = search(
        &mut engine,
        SearchRequest {
            query: Some("credit policy".into()),
            tenant: Some("t".into()),
            budget_tokens: Some(10),
            ..Default::default()
        },
    );
    assert_eq!(response.results.len(), 1);
}

#[test]
fn state_roundtrips_and_expires() {
    let mut engine = Engine::in_memory().unwrap();
    let entry = engine
        .set_state("t", "s", "cursor", &json!({"page": 4}), None)
        .unwrap();
    assert_eq!(entry.value, json!({"page": 4}));
    let got = engine.get_state("t", "s", "cursor").unwrap().unwrap();
    assert_eq!(got.value["page"], 4);
    assert!(engine.get_state("t", "other", "cursor").unwrap().is_none());

    engine
        .set_state("t", "s", "ephemeral", &json!("bye"), Some(-1))
        .unwrap();
    assert!(engine.get_state("t", "s", "ephemeral").unwrap().is_none());

    assert!(engine.delete_state("t", "s", "cursor").unwrap());
    assert!(engine.get_state("t", "s", "cursor").unwrap().is_none());
}

#[test]
fn list_state_filters_by_session_and_key_prefix_and_hides_expired() {
    let mut engine = Engine::in_memory().unwrap();
    engine
        .set_state("lg", "/acme/alice", "diet", &json!({"v": 1}), None)
        .unwrap();
    engine
        .set_state("lg", "/acme/alice", "editor", &json!({"v": 2}), None)
        .unwrap();
    engine
        .set_state("lg", "/acme/bob", "diet", &json!({"v": 3}), None)
        .unwrap();
    engine
        .set_state("lg", "/acme/username", "diet", &json!({"v": 4}), None)
        .unwrap();
    engine
        .set_state("lg", "/acme/alice", "gone", &json!({"v": 5}), Some(-1))
        .unwrap();

    let alice = engine.list_state("lg", Some("/acme/alice"), None).unwrap();
    let keys: Vec<&str> = alice["entries"]
        .as_array()
        .unwrap()
        .iter()
        .map(|e| e["key"].as_str().unwrap())
        .collect();
    assert_eq!(keys, vec!["diet", "editor"]);

    let by_key = engine
        .list_state("lg", Some("/acme/alice"), Some("ed"))
        .unwrap();
    assert_eq!(by_key["entries"].as_array().unwrap().len(), 1);

    let acme = engine.list_state("lg", Some("/acme"), None).unwrap();
    assert_eq!(acme["entries"].as_array().unwrap().len(), 4);

    let root = engine.list_state("lg", Some("/"), None).unwrap();
    assert_eq!(root["entries"].as_array().unwrap().len(), 4);

    let other = engine.list_state("other", None, None).unwrap();
    assert_eq!(other["entries"].as_array().unwrap().len(), 0);
}

#[test]
fn namespaces_and_tenant_delete() {
    let mut engine = Engine::in_memory().unwrap();
    add(&mut engine, "alice", Some("s1"), "one");
    add(&mut engine, "alice", Some("s2"), "two");
    add(&mut engine, "bob", None, "three");
    engine.set_state("bob", "s", "k", &json!(1), None).unwrap();

    let namespaces = engine.namespaces().unwrap();
    let tenants = namespaces["tenants"].as_array().unwrap();
    assert_eq!(tenants.len(), 2);
    assert_eq!(tenants[0]["tenant"], "alice");
    assert_eq!(tenants[0]["records"], 2);
    assert_eq!(namespaces["state_entries"], 1);

    let report = engine.delete_tenant("bob").unwrap();
    assert_eq!(report["records_deleted"], 1);
    assert_eq!(report["state_deleted"], 1);
    assert_eq!(engine.stats().unwrap()["records"], 2);
}

#[test]
fn recent_mode_lists_newest_first() {
    let mut engine = Engine::in_memory().unwrap();
    engine
        .add_memory(AddMemory {
            content: "first".into(),
            created_at: Some(100.0),
            ..Default::default()
        })
        .unwrap();
    engine
        .add_memory(AddMemory {
            content: "second".into(),
            created_at: Some(200.0),
            ..Default::default()
        })
        .unwrap();
    let response = search(&mut engine, SearchRequest::default());
    assert_eq!(response.mode, "recent");
    let contents: Vec<&str> = response
        .results
        .iter()
        .map(|r| r.content.as_str())
        .collect();
    assert_eq!(contents, vec!["second", "first"]);
}

#[test]
fn data_survives_reopen_in_wal_mode() {
    let dir = temp_dir("reopen");
    let db = dir.join("memory.sqlite");
    {
        let mut engine = Engine::open(db.to_str().unwrap(), 64).unwrap();
        engine
            .add_memory(AddMemory {
                memory_id: Some("persisted".into()),
                content: "the office is in Berlin".into(),
                vector: Some(vec![0.5, 0.5, 0.0, 0.0]),
                ..Default::default()
            })
            .unwrap();
        engine
            .set_state("t", "s", "k", &json!({"ok": true}), None)
            .unwrap();
    }
    let mut engine = Engine::open(db.to_str().unwrap(), 64).unwrap();
    let response = search(
        &mut engine,
        SearchRequest {
            query: Some("Berlin".into()),
            vector: Some(vec![0.5, 0.5, 0.0, 0.0]),
            ..Default::default()
        },
    );
    assert_eq!(response.results.len(), 1);
    assert_eq!(response.results[0].external_id, "persisted");
    assert_eq!(
        engine.get_state("t", "s", "k").unwrap().unwrap().value,
        json!({"ok": true})
    );
}

fn build_legacy_store(path: &PathBuf) {
    let conn = Connection::open(path).unwrap();
    conn.execute_batch(
        r#"
        CREATE TABLE l1_atoms (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, fact TEXT NOT NULL,
            category TEXT NOT NULL, source_id TEXT NOT NULL,
            importance REAL NOT NULL, ts REAL NOT NULL
        );
        CREATE TABLE l1_turn_windows (
            atom_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT,
            seq INTEGER NOT NULL, turn_text TEXT NOT NULL,
            window_text TEXT NOT NULL, ts REAL NOT NULL
        );
        CREATE TABLE l2_vectors (
            model TEXT NOT NULL, window_rowid INTEGER NOT NULL,
            dim INTEGER NOT NULL, vec BLOB NOT NULL,
            PRIMARY KEY (model, window_rowid)
        );
        CREATE TABLE legacy_memories (
            memory_key TEXT PRIMARY KEY, content TEXT NOT NULL, created_at TEXT NOT NULL
        );
        "#,
    )
    .unwrap();
    conn.execute(
        "INSERT INTO l1_atoms (id, user_id, fact, category, source_id, importance, ts)
         VALUES (?1, 'u1', 'Patient is allergic to penicillin', 'health', 'src1', 0.9, 100.0)",
        params!["atom-1"],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO l1_turn_windows (atom_id, user_id, session_id, seq, turn_text, window_text, ts)
         VALUES ('turn-1', 'u1', 'session-1', 1, 'I am allergic to penicillin', 'I am allergic to penicillin', 50.0)",
        [],
    )
    .unwrap();
    let blob: Vec<u8> = [1.0f32, 0.0, 0.0]
        .iter()
        .flat_map(|f| f.to_le_bytes())
        .collect();
    conn.execute(
        "INSERT INTO l2_vectors (model, window_rowid, dim, vec) VALUES ('mini', 1, 3, ?1)",
        params![blob],
    )
    .unwrap();
    conn.execute(
        "INSERT INTO legacy_memories (memory_key, content, created_at)
         VALUES ('pref', 'likes tea', '2026-01-01T00:00:00')",
        [],
    )
    .unwrap();
}

#[test]
fn legacy_import_carries_atoms_turns_vectors_and_state() {
    let dir = temp_dir("import");
    let legacy = dir.join("legacy.sqlite");
    build_legacy_store(&legacy);
    let target = dir.join("unified.sqlite");
    let mut engine = Engine::open(target.to_str().unwrap(), 64).unwrap();

    let report = engine
        .import_legacy(legacy.to_str().unwrap(), false)
        .unwrap();
    assert_eq!(report.atoms_total, 1);
    assert_eq!(report.atoms_imported, 1);
    assert_eq!(report.turns_imported, 1);
    assert_eq!(report.vectors_imported, 1);
    assert_eq!(report.kv_imported, 1);
    assert!(report.verified);
    assert!(report.archived_to.is_none());
    assert!(legacy.exists());

    // The imported turn keeps its L2 vector and its tenant.
    let response = search(
        &mut engine,
        SearchRequest {
            query: Some("penicillin".into()),
            vector: Some(vec![1.0, 0.0, 0.0]),
            tenant: Some("u1".into()),
            ..Default::default()
        },
    );
    assert_eq!(response.results.len(), 2);
    assert!(response
        .results
        .iter()
        .any(|r| r.kind == "turn" && r.vector_score.unwrap() > 0.99));

    // Legacy key-value records become state entries.
    let pref = engine
        .get_state("default", "legacy", "pref")
        .unwrap()
        .unwrap();
    assert_eq!(pref.value["content"], "likes tea");

    // A second import skips everything instead of duplicating it.
    let again = engine
        .import_legacy(legacy.to_str().unwrap(), true)
        .unwrap();
    assert_eq!(again.atoms_skipped, 1);
    assert_eq!(again.turns_skipped, 1);
    assert_eq!(again.kv_skipped, 1);
    assert_eq!(again.atoms_imported, 0);
    assert!(again.verified);
    let archived = again.archived_to.clone().unwrap();
    assert!(archived.ends_with(".imported.bak"));
    assert!(std::path::Path::new(&archived).exists());
    assert!(!legacy.exists());
    assert_eq!(engine.stats().unwrap()["records"], 2);
}

#[test]
fn import_of_a_non_memory_file_imports_nothing() {
    let dir = temp_dir("import-empty");
    let other = dir.join("other.sqlite");
    Connection::open(&other)
        .unwrap()
        .execute_batch("CREATE TABLE unrelated (x INTEGER);")
        .unwrap();
    let mut engine = Engine::in_memory().unwrap();
    let report = engine.import_legacy(other.to_str().unwrap(), true).unwrap();
    assert_eq!(report.atoms_total, 0);
    assert_eq!(report.turns_total, 0);
    assert!(report.verified);
    assert!(report.archived_to.is_none());
    assert!(other.exists());
}
