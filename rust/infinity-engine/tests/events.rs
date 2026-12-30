use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use infinity_engine::events::{EventStore, NewEvent};
use infinity_engine::{AddMemory, Engine};
use rusqlite::Connection;
use sha2::{Digest, Sha256};
use std::process::Command;

fn temp_dir(tag: &str) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "infinity-events-{tag}-{}-{nanos}",
        std::process::id()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn remember(user: &str, session: &str, ts: f64, text: &str) -> NewEvent {
    NewEvent {
        ts,
        user: user.into(),
        session: Some(session.into()),
        kind: "remember".into(),
        text: text.into(),
        predicate: None,
        value: None,
    }
}

fn assert_fact(user: &str, session: &str, ts: f64, predicate: &str, value: &str) -> NewEvent {
    NewEvent {
        ts,
        user: user.into(),
        session: Some(session.into()),
        kind: "assert".into(),
        text: format!("{predicate} = {value}"),
        predicate: Some(predicate.into()),
        value: Some(value.into()),
    }
}

fn value_of(store: &EventStore, user: &str, predicate: &str) -> Option<String> {
    store
        .replay()
        .unwrap()
        .state
        .into_iter()
        .find(|s| s.user == user && s.predicate == predicate)
        .map(|s| s.value)
}

#[test]
fn replay_reconstructs_current_state_and_past_state() {
    let mut store = EventStore::in_memory().unwrap();
    let s1 = 1705276800.0; // 2024-01-15
    let s2 = 1709251200.0; // 2024-03-01
    store
        .append(remember(
            "u1",
            "s1",
            s1,
            "I live in Berlin and I work at Acme.",
        ))
        .unwrap();
    store
        .append(assert_fact("u1", "s1", s1, "lives_in", "Berlin"))
        .unwrap();
    store
        .append(assert_fact("u1", "s1", s1, "works_at", "Acme"))
        .unwrap();
    store
        .append(remember(
            "u1",
            "s2",
            s2,
            "I live in Lisbon and I work at a ceramics studio.",
        ))
        .unwrap();
    store
        .append(assert_fact("u1", "s2", s2, "lives_in", "Lisbon"))
        .unwrap();
    store
        .append(assert_fact("u1", "s2", s2, "works_at", "a ceramics studio"))
        .unwrap();

    let replay = store.replay().unwrap();
    assert!(replay.ok);
    assert_eq!(replay.chain.events, 6);
    assert_eq!(replay.facts.len(), 4);
    assert_eq!(replay.changes.len(), 2);
    assert_eq!(value_of(&store, "u1", "lives_in").unwrap(), "Lisbon");
    assert_eq!(
        value_of(&store, "u1", "works_at").unwrap(),
        "a ceramics studio"
    );

    // A past query between the two sessions still sees the old values.
    let past = store.as_of(1706745600.0).unwrap();
    let past_lives = past
        .iter()
        .find(|s| s.predicate == "lives_in")
        .unwrap()
        .value
        .clone();
    let past_work = past
        .iter()
        .find(|s| s.predicate == "works_at")
        .unwrap()
        .value
        .clone();
    assert_eq!(past_lives, "Berlin");
    assert_eq!(past_work, "Acme");

    // Nothing is deleted: both the old and the new fact stay in the log.
    let all = store.events().unwrap();
    assert_eq!(all.len(), 6);
    assert_eq!(all.iter().filter(|e| e.kind == "assert").count(), 4);
}

#[test]
fn replay_digest_is_stable_across_runs_and_files() {
    let dir = temp_dir("digest");
    let path = dir.join("events.sqlite");
    let s1 = 1705276800.0;
    let s2 = 1709251200.0;

    let mut memory = EventStore::in_memory().unwrap();
    for event in [
        remember("u1", "s1", s1, "I live in Berlin."),
        assert_fact("u1", "s1", s1, "lives_in", "Berlin"),
        assert_fact("u1", "s2", s2, "lives_in", "Lisbon"),
    ] {
        memory.append(event).unwrap();
    }
    let first = memory.replay().unwrap();

    let mut file = EventStore::open(path.to_str().unwrap()).unwrap();
    for event in [
        remember("u1", "s1", s1, "I live in Berlin."),
        assert_fact("u1", "s1", s1, "lives_in", "Berlin"),
        assert_fact("u1", "s2", s2, "lives_in", "Lisbon"),
    ] {
        file.append(event).unwrap();
    }
    let second = file.replay().unwrap();
    assert_eq!(first.state_digest, second.state_digest);
    assert_eq!(first, second);

    // Reopening the file replays to the same state.
    drop(file);
    let reopened = EventStore::open(path.to_str().unwrap()).unwrap();
    assert_eq!(reopened.replay().unwrap().state_digest, first.state_digest);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn tampering_with_a_row_breaks_the_chain_at_that_row() {
    let dir = temp_dir("tamper");
    let path = dir.join("events.sqlite");
    let mut store = EventStore::open(path.to_str().unwrap()).unwrap();
    store
        .append(assert_fact("u1", "s1", 100.0, "lives_in", "Berlin"))
        .unwrap();
    store
        .append(assert_fact("u1", "s2", 200.0, "lives_in", "Lisbon"))
        .unwrap();
    assert!(store.verify().unwrap().valid);
    drop(store);

    // Change the stored value directly, as an attacker with file access would.
    let conn = Connection::open(&path).unwrap();
    conn.execute("UPDATE events SET value = 'Paris' WHERE seq = 1", [])
        .unwrap();
    drop(conn);

    let store = EventStore::open(path.to_str().unwrap()).unwrap();
    let report = store.verify().unwrap();
    assert!(!report.valid);
    assert_eq!(report.first_bad_seq, Some(1));
    let replay = store.replay().unwrap();
    assert!(!replay.ok);
    assert_eq!(replay.chain.first_bad_seq, Some(1));
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn hashes_form_a_linked_chain_and_append_rejects_bad_events() {
    let mut store = EventStore::in_memory().unwrap();
    let first = store
        .append(assert_fact("u1", "s1", 1.0, "lives_in", "Berlin"))
        .unwrap();
    let second = store
        .append(assert_fact("u1", "s2", 2.0, "lives_in", "Lisbon"))
        .unwrap();
    assert_eq!(first.prev_hash, infinity_engine::events::GENESIS_HASH);
    assert_eq!(second.prev_hash, first.hash);
    assert_eq!(first.hash.len(), 64);
    assert_ne!(first.hash, second.hash);

    let unknown_kind = NewEvent {
        ts: 3.0,
        user: "u1".into(),
        session: None,
        kind: "delete".into(),
        text: "".into(),
        predicate: None,
        value: None,
    };
    assert!(store.append(unknown_kind).is_err());

    let incomplete = NewEvent {
        ts: 3.0,
        user: "u1".into(),
        session: None,
        kind: "assert".into(),
        text: "".into(),
        predicate: Some("lives_in".into()),
        value: None,
    };
    assert!(store.append(incomplete).is_err());

    let nan_time = NewEvent {
        ts: f64::NAN,
        ..assert_fact("u1", "s1", 1.0, "lives_in", "Rome")
    };
    assert!(store.append(nan_time).is_err());

    // Rejected appends leave the log unchanged.
    assert_eq!(store.events().unwrap().len(), 2);
    assert!(store.verify().unwrap().valid);
}

#[test]
fn a_repeated_fact_is_not_a_change_and_as_of_before_any_event_is_empty() {
    let mut store = EventStore::in_memory().unwrap();
    assert!(store.as_of(1.0).unwrap().is_empty());
    store
        .append(assert_fact("u1", "s1", 10.0, "lives_in", "Berlin"))
        .unwrap();
    store
        .append(assert_fact("u1", "s2", 20.0, "lives_in", "Berlin"))
        .unwrap();
    let replay = store.replay().unwrap();
    assert!(replay.changes.is_empty());
    assert_eq!(replay.facts.len(), 2);
    assert_eq!(replay.state.len(), 1);
    assert_eq!(replay.state[0].value, "Berlin");
    // Before the first assertion, there is no state.
    assert!(store.as_of(5.0).unwrap().is_empty());
    // Between the two, the value is already Berlin.
    assert_eq!(store.as_of(15.0).unwrap()[0].value, "Berlin");
}

#[test]
fn engine_writes_append_events_in_the_same_transaction() {
    let dir = temp_dir("engine");
    let path = dir.join("engine.sqlite");
    let path_s = path.to_str().unwrap();
    let mut engine = Engine::open(path_s, 64).unwrap();
    engine
        .add_memory(AddMemory {
            tenant: Some("tenant-a".into()),
            session: Some("s1".into()),
            content: "I live in Berlin.".into(),
            created_at: Some(1000.0),
            ..Default::default()
        })
        .unwrap();
    engine
        .add_memory(AddMemory {
            tenant: Some("tenant-a".into()),
            session: Some("s2".into()),
            content: "I live in Lisbon.".into(),
            created_at: Some(2000.0),
            ..Default::default()
        })
        .unwrap();
    // A rejected write must not leave an event behind.
    assert!(engine
        .add_memory(AddMemory {
            tenant: Some("tenant-a".into()),
            content: "   ".into(),
            ..Default::default()
        })
        .is_err());
    drop(engine);

    let store = EventStore::open(path_s).unwrap();
    let replay = store.replay().unwrap();
    assert!(replay.ok);
    assert_eq!(replay.chain.events, 2);
    let events = store.events().unwrap();
    assert_eq!(events[0].user, "tenant-a");
    assert_eq!(events[0].kind, "remember");
    assert!(events[0].text.starts_with("sha256:"));
    assert!(!events[0].text.contains("Berlin"));
    let digest = Sha256::digest(b"I live in Berlin.")
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>();
    assert_eq!(events[0].text, format!("sha256:{digest}"));
    assert_eq!(events[0].ts, 1000.0);
    assert_eq!(events[1].session.as_deref(), Some("s2"));
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn cli_add_then_replay_shows_the_event() {
    let dir = temp_dir("cli");
    let path = dir.join("cli.sqlite");
    let path_s = path.to_str().unwrap();
    let bin = env!("CARGO_BIN_EXE_infinitydb-engine");
    let add = Command::new(bin)
        .args([
            "add",
            "--path",
            path_s,
            "--tenant",
            "t1",
            "--content",
            "hello",
        ])
        .output()
        .unwrap();
    assert!(
        add.status.success(),
        "add failed: {}",
        String::from_utf8_lossy(&add.stderr)
    );
    let replay = Command::new(bin)
        .args(["replay", "--path", path_s])
        .output()
        .unwrap();
    assert!(
        replay.status.success(),
        "replay failed: {}",
        String::from_utf8_lossy(&replay.stderr)
    );
    let report: serde_json::Value = serde_json::from_slice(&replay.stdout).unwrap();
    assert_eq!(report["ok"], true);
    assert_eq!(report["chain"]["events"], 1);
    assert_eq!(report["facts"].as_array().unwrap().len(), 0);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn out_of_order_and_equal_timestamps_resolve_by_event_time_then_seq() {
    let mut store = EventStore::in_memory().unwrap();
    // Arrive in this order: ts=200, then ts=100, then ts=100 again for another user.
    store
        .append(assert_fact("u1", "s1", 200.0, "lives_in", "Lisbon"))
        .unwrap();
    store
        .append(assert_fact("u1", "s1", 100.0, "lives_in", "Berlin"))
        .unwrap();
    store
        .append(assert_fact("u2", "s1", 100.0, "lives_in", "Rome"))
        .unwrap();
    // Equal timestamp for u1: the later seq wins.
    store
        .append(assert_fact("u1", "s1", 200.0, "lives_in", "Paris"))
        .unwrap();

    let replay = store.replay().unwrap();
    assert!(replay.ok);
    let facts_ts: Vec<f64> = replay.facts.iter().map(|f| f.ts).collect();
    assert_eq!(facts_ts, vec![100.0, 100.0, 200.0, 200.0]);
    let u1: Vec<_> = replay.state.iter().filter(|s| s.user == "u1").collect();
    assert_eq!(u1.len(), 1);
    assert_eq!(u1[0].value, "Paris");
    let u2: Vec<_> = replay.state.iter().filter(|s| s.user == "u2").collect();
    assert_eq!(u2[0].value, "Rome");
    // Changes are in event-time order, not arrival order.
    let changes: Vec<(&str, &str)> = replay
        .changes
        .iter()
        .map(|c| (c.old_value.as_str(), c.new_value.as_str()))
        .collect();
    assert_eq!(changes, vec![("Berlin", "Lisbon"), ("Lisbon", "Paris")]);
    // as_of at 150 sees the first fact even though it arrived second.
    let past = store.as_of(150.0).unwrap();
    assert_eq!(
        past.iter().find(|s| s.user == "u1").unwrap().value,
        "Berlin"
    );
}

#[test]
fn concurrent_writers_do_not_fork_the_chain() {
    let dir = temp_dir("concurrent");
    let path = dir.join("events.sqlite");
    let path_s = path.to_str().unwrap().to_string();
    // Create the database before the threads race to open it.
    drop(EventStore::open(&path_s).unwrap());
    let mut handles = Vec::new();
    for t in 0..4 {
        let path = path_s.clone();
        handles.push(std::thread::spawn(move || {
            let mut store = EventStore::open(&path).unwrap();
            for i in 0..10 {
                store
                    .append(assert_fact(
                        &format!("u{t}"),
                        "s1",
                        100.0 + i as f64,
                        "lives_in",
                        &format!("city-{t}-{i}"),
                    ))
                    .unwrap();
            }
        }));
    }
    for handle in handles {
        handle.join().unwrap();
    }
    let store = EventStore::open(&path_s).unwrap();
    let report = store.verify().unwrap();
    assert!(
        report.valid,
        "chain broke under concurrent writers: {report:?}"
    );
    assert_eq!(report.events, 40);
    assert_eq!(store.replay().unwrap().state.len(), 4);
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn as_of_fails_closed_on_a_broken_chain_and_head_check_catches_truncation() {
    let dir = temp_dir("asof");
    let path = dir.join("events.sqlite");
    let mut store = EventStore::open(path.to_str().unwrap()).unwrap();
    store
        .append(assert_fact("u1", "s1", 100.0, "lives_in", "Berlin"))
        .unwrap();
    store
        .append(assert_fact("u1", "s2", 200.0, "lives_in", "Lisbon"))
        .unwrap();
    let head = store.verify().unwrap().head_hash;
    assert!(store.verify_head(&head).unwrap().valid);
    assert!(!store.verify_head(&"0".repeat(64)).unwrap().valid);
    drop(store);

    // Tail truncation: the shortened chain is internally valid, so only the
    // retained head hash detects it.
    let conn = Connection::open(&path).unwrap();
    conn.execute("DELETE FROM events WHERE seq = 2", [])
        .unwrap();
    drop(conn);
    let store = EventStore::open(path.to_str().unwrap()).unwrap();
    assert!(store.verify().unwrap().valid);
    assert!(!store.verify_head(&head).unwrap().valid);

    // A rewritten row makes as_of refuse instead of returning tampered state.
    let conn = Connection::open(&path).unwrap();
    conn.execute("UPDATE events SET value = 'Paris' WHERE seq = 1", [])
        .unwrap();
    drop(conn);
    let store = EventStore::open(path.to_str().unwrap()).unwrap();
    assert!(!store.verify().unwrap().valid);
    assert!(store.as_of(300.0).is_err());
    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn deleting_memory_leaves_no_plaintext_in_the_event_log() {
    let dir = temp_dir("delete");
    let path = dir.join("delete.sqlite");
    let path_s = path.to_str().unwrap();
    let secret = "ZEBRA4471QUARTZ";
    let mut engine = Engine::open(path_s, 64).unwrap();
    let record = engine
        .add_memory(AddMemory {
            tenant: Some("tenant-a".into()),
            session: Some("s1".into()),
            content: format!("My card ends in {secret}."),
            created_at: Some(1000.0),
            ..Default::default()
        })
        .unwrap();
    assert!(engine
        .delete_memory(&record.id.to_string(), Some("tenant-a"))
        .unwrap());
    drop(engine);

    // The row is gone from the memory table, but the remember event keeps the
    // full text, so anyone with the database file can still read the fact.
    let store = EventStore::open(path_s).unwrap();
    let events = store.events().unwrap();
    assert!(
        !events.iter().any(|event| event.text.contains(secret)),
        "deleted fact is still readable in the event log: {:?}",
        events.iter().map(|e| e.text.clone()).collect::<Vec<_>>()
    );
    let _ = std::fs::remove_dir_all(&dir);
}
