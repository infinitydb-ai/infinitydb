//! Command line for the unified engine: serve, add, search, import, stats.

use std::process::ExitCode;
use std::sync::{Arc, Mutex};

use infinity_engine::{AddMemory, Engine, EventStore, SearchRequest, ENGINE_VERSION};
use serde_json::json;

fn usage() -> ! {
    eprintln!(
        "infinitydb-engine {ENGINE_VERSION}
usage:
  infinitydb-engine serve  --path <db> [--host 127.0.0.1] [--port 8080] [--api-key KEY] [--max-ram-mb 256]
  infinitydb-engine add    --path <db> --content <text> [--tenant t] [--session s] [--id id] [--ttl seconds]
  infinitydb-engine search --path <db> --query <text> [--tenant t] [--session s] [--limit n] [--budget-tokens n] [--mode hybrid|lexical|vector|recent]
  infinitydb-engine stats  --path <db>
  infinitydb-engine import --path <db> --legacy <old.sqlite> [--archive]
  infinitydb-engine replay --path <db> [--head <hash>]"
    );
    std::process::exit(2)
}

fn value_of(args: &[String], name: &str) -> Option<String> {
    let flag = format!("--{name}");
    args.iter()
        .position(|a| a == &flag)
        .and_then(|i| args.get(i + 1))
        .cloned()
}

fn has_flag(args: &[String], name: &str) -> bool {
    let flag = format!("--{name}");
    args.iter().any(|a| a == &flag)
}

fn require(args: &[String], name: &str) -> String {
    match value_of(args, name) {
        Some(v) => v,
        None => {
            eprintln!("missing --{name}");
            usage()
        }
    }
}

fn open(args: &[String]) -> Result<Engine, String> {
    let path = require(args, "path");
    let budget: u32 = value_of(args, "max-ram-mb")
        .and_then(|v| v.parse().ok())
        .unwrap_or(256);
    Engine::open(&path, budget).map_err(|e| e.to_string())
}

#[tokio::main]
async fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match run(args).await {
        Ok(()) => ExitCode::SUCCESS,
        Err(message) => {
            eprintln!("error: {message}");
            ExitCode::FAILURE
        }
    }
}

async fn run(args: Vec<String>) -> Result<(), String> {
    let command = match args.first() {
        Some(c) => c.clone(),
        None => usage(),
    };
    let rest = &args[1..];
    match command.as_str() {
        "serve" => serve(rest).await,
        "add" => {
            let mut engine = open(rest)?;
            let req = AddMemory {
                memory_id: value_of(rest, "id"),
                tenant: value_of(rest, "tenant"),
                session: value_of(rest, "session"),
                kind: value_of(rest, "kind"),
                content: require(rest, "content"),
                ttl_seconds: value_of(rest, "ttl").and_then(|v| v.parse().ok()),
                created_at: None,
                vector: None,
            };
            let record = engine.add_memory(req).map_err(|e| e.to_string())?;
            println!("{}", json!(record));
            Ok(())
        }
        "search" => {
            let mut engine = open(rest)?;
            let req = SearchRequest {
                query: value_of(rest, "query"),
                vector: None,
                tenant: value_of(rest, "tenant"),
                session: value_of(rest, "session"),
                kind: value_of(rest, "kind"),
                limit: value_of(rest, "limit").and_then(|v| v.parse().ok()),
                budget_tokens: value_of(rest, "budget-tokens").and_then(|v| v.parse().ok()),
                mode: value_of(rest, "mode"),
            };
            let response = engine.search(req).map_err(|e| e.to_string())?;
            println!("{}", serde_json::to_string_pretty(&response).unwrap());
            Ok(())
        }
        "stats" => {
            let engine = open(rest)?;
            let stats = engine.stats().map_err(|e| e.to_string())?;
            println!("{}", serde_json::to_string_pretty(&stats).unwrap());
            Ok(())
        }
        "import" => {
            let mut engine = open(rest)?;
            let legacy = require(rest, "legacy");
            let report = engine
                .import_legacy(&legacy, has_flag(rest, "archive"))
                .map_err(|e| e.to_string())?;
            println!("{}", serde_json::to_string_pretty(&report).unwrap());
            if report.verified {
                Ok(())
            } else {
                Err("import counts did not verify; legacy file was not archived".into())
            }
        }
        "replay" => {
            let path = require(rest, "path");
            let store = EventStore::open(&path).map_err(|e| e.to_string())?;
            if let Some(expected) = value_of(rest, "head") {
                let report = store.verify_head(&expected).map_err(|e| e.to_string())?;
                if report.valid {
                    Ok(())
                } else if report.first_bad_seq.is_some() {
                    Err("event hash chain is broken".into())
                } else {
                    Err("event chain head does not match the expected hash".into())
                }
            } else {
                let replay = store.replay().map_err(|e| e.to_string())?;
                println!("{}", serde_json::to_string_pretty(&replay).unwrap());
                if replay.ok {
                    Ok(())
                } else {
                    Err("event hash chain is broken".into())
                }
            }
        }
        other => Err(format!("unknown command: {other}")),
    }
}

async fn serve(args: &[String]) -> Result<(), String> {
    let path = require(args, "path");
    let host = value_of(args, "host").unwrap_or_else(|| "127.0.0.1".to_string());
    let port = value_of(args, "port").unwrap_or_else(|| "8080".to_string());
    let api_key = value_of(args, "api-key");
    let budget: u32 = value_of(args, "max-ram-mb")
        .and_then(|v| v.parse().ok())
        .unwrap_or(256);
    let engine = Engine::open(&path, budget).map_err(|e| e.to_string())?;
    let shared = Arc::new(Mutex::new(engine));
    let app = infinity_engine::server::router(shared, api_key);
    let address = format!("{host}:{port}");
    let listener = tokio::net::TcpListener::bind(&address)
        .await
        .map_err(|e| format!("bind {address}: {e}"))?;
    eprintln!("infinitydb-engine {ENGINE_VERSION} listening on http://{address} (db={path})");
    axum::serve(listener, app).await.map_err(|e| e.to_string())
}
