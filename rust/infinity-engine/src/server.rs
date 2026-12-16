//! HTTP + MCP server over one shared engine.
//!
//! The same binary that runs `serve` also runs embedded: the server holds an
//! `Arc<Mutex<Engine>>` and every handler is a thin call into the engine that
//! the embedded binding uses.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use axum::extract::{Path, Query, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post, put};
use axum::{Json, Router};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::{AddMemory, Engine, EngineError, SearchRequest, ENGINE_VERSION};

#[derive(Clone)]
pub struct AppState {
    pub engine: Arc<Mutex<Engine>>,
    pub api_key: Option<String>,
}

pub fn router(engine: Arc<Mutex<Engine>>, api_key: Option<String>) -> Router {
    let state = AppState { engine, api_key };
    Router::new()
        .route("/healthz", get(healthz))
        .route("/v1/memories", post(add_memory))
        .route("/v1/memories/{id}", axum::routing::delete(delete_memory))
        .route("/v1/search", get(search_get).post(search_post))
        .route("/v1/state", put(put_state).get(list_state))
        .route(
            "/v1/state/{tenant}/{session}/{key}",
            get(get_state).delete(delete_state),
        )
        .route("/v1/namespaces", get(namespaces))
        .route("/v1/stats", get(stats))
        .route("/mcp", get(mcp_get).post(mcp_post))
        .layer(axum::extract::DefaultBodyLimit::max(8 * 1024 * 1024))
        .with_state(state)
}

fn error_response(status: StatusCode, message: &str) -> Response {
    (status, Json(json!({"error": message}))).into_response()
}

fn authorized(state: &AppState, headers: &HeaderMap) -> bool {
    match &state.api_key {
        None => true,
        Some(expected) => {
            let bearer = headers
                .get(header::AUTHORIZATION)
                .and_then(|v| v.to_str().ok())
                .and_then(|v| v.strip_prefix("Bearer "))
                .map(str::trim);
            let key = headers
                .get("x-api-key")
                .and_then(|v| v.to_str().ok())
                .map(str::trim);
            bearer == Some(expected.as_str()) || key == Some(expected.as_str())
        }
    }
}

fn guard(state: &AppState, headers: &HeaderMap) -> Option<Response> {
    if authorized(state, headers) {
        None
    } else {
        Some(error_response(
            StatusCode::UNAUTHORIZED,
            "missing or wrong api key",
        ))
    }
}

fn with_engine<T>(
    state: &AppState,
    f: impl FnOnce(&mut Engine) -> Result<T, EngineError>,
) -> Result<T, Response> {
    let mut engine = match state.engine.lock() {
        Ok(guard) => guard,
        Err(_) => {
            return Err(error_response(
                StatusCode::INTERNAL_SERVER_ERROR,
                "engine lock poisoned",
            ))
        }
    };
    f(&mut engine).map_err(|e| error_response(StatusCode::BAD_REQUEST, &e.to_string()))
}

async fn healthz(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    match with_engine(&state, |engine| engine.stats()) {
        Ok(stats) => Json(json!({"ok": true, "engine_version": ENGINE_VERSION, "stats": stats}))
            .into_response(),
        Err(resp) => resp,
    }
}

async fn add_memory(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<AddMemory>,
) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    match with_engine(&state, |engine| engine.add_memory(body)) {
        Ok(record) => Json(json!({"record": record})).into_response(),
        Err(resp) => resp,
    }
}

async fn delete_memory(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Query(query): Query<HashMap<String, String>>,
) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    let tenant = query.get("tenant").cloned();
    match with_engine(&state, |engine| {
        engine.delete_memory(&id, tenant.as_deref())
    }) {
        Ok(removed) => Json(json!({"deleted": removed})).into_response(),
        Err(resp) => resp,
    }
}

fn search_request_from_query(query: &HashMap<String, String>) -> SearchRequest {
    let parse_usize = |k: &str| query.get(k).and_then(|v| v.parse::<usize>().ok());
    SearchRequest {
        query: query.get("q").cloned(),
        vector: None,
        tenant: query.get("tenant").cloned(),
        session: query.get("session").cloned(),
        kind: query.get("kind").cloned(),
        limit: parse_usize("limit"),
        budget_tokens: parse_usize("budget_tokens"),
        mode: query.get("mode").cloned(),
    }
}

async fn search_get(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    let request = search_request_from_query(&query);
    match with_engine(&state, |engine| engine.search(request)) {
        Ok(response) => Json(response).into_response(),
        Err(resp) => resp,
    }
}

async fn search_post(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(request): Json<SearchRequest>,
) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    match with_engine(&state, |engine| engine.search(request)) {
        Ok(response) => Json(response).into_response(),
        Err(resp) => resp,
    }
}

#[derive(Debug, Deserialize)]
struct StateBody {
    #[serde(default)]
    tenant: Option<String>,
    #[serde(default)]
    session: Option<String>,
    key: String,
    value: Value,
    #[serde(default)]
    ttl_seconds: Option<i64>,
}

async fn put_state(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<StateBody>,
) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    let tenant = body.tenant.unwrap_or_default();
    let session = body.session.unwrap_or_default();
    match with_engine(&state, |engine| {
        engine.set_state(&tenant, &session, &body.key, &body.value, body.ttl_seconds)
    }) {
        Ok(entry) => Json(json!({"entry": entry})).into_response(),
        Err(resp) => resp,
    }
}

async fn list_state(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    let tenant = query.get("tenant").map(String::as_str).unwrap_or("");
    let session_prefix = query.get("session_prefix").map(String::as_str);
    let key_prefix = query.get("key_prefix").map(String::as_str);
    match with_engine(&state, |engine| {
        engine.list_state(tenant, session_prefix, key_prefix)
    }) {
        Ok(entries) => Json(entries).into_response(),
        Err(resp) => resp,
    }
}

async fn get_state(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path((tenant, session, key)): Path<(String, String, String)>,
) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    match with_engine(&state, |engine| engine.get_state(&tenant, &session, &key)) {
        Ok(entry) => Json(json!({"entry": entry})).into_response(),
        Err(resp) => resp,
    }
}

async fn delete_state(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path((tenant, session, key)): Path<(String, String, String)>,
) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    match with_engine(&state, |engine| {
        engine.delete_state(&tenant, &session, &key)
    }) {
        Ok(removed) => Json(json!({"deleted": removed})).into_response(),
        Err(resp) => resp,
    }
}

async fn namespaces(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    match with_engine(&state, |engine| engine.namespaces()) {
        Ok(value) => Json(value).into_response(),
        Err(resp) => resp,
    }
}

async fn stats(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    match with_engine(&state, |engine| engine.stats()) {
        Ok(value) => Json(value).into_response(),
        Err(resp) => resp,
    }
}

/// MCP streamable HTTP: GET opens the server-to-client SSE stream. This
/// implementation returns the endpoint event and closes; clients then POST
/// JSON-RPC requests to `/mcp`.
async fn mcp_get() -> Response {
    let body = "event: endpoint\ndata: /mcp\n\n".to_string();
    (
        [
            (header::CONTENT_TYPE, "text/event-stream"),
            (header::CACHE_CONTROL, "no-cache"),
        ],
        body,
    )
        .into_response()
}

fn mcp_tools() -> Value {
    json!([
        {
            "name": "add_memory",
            "description": "Store a memory in the unified engine. Optionally scoped to a tenant and session.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "memory_id": {"type": "string"},
                    "tenant": {"type": "string"},
                    "session": {"type": "string"},
                    "kind": {"type": "string"},
                    "ttl_seconds": {"type": "integer"}
                },
                "required": ["content"]
            }
        },
        {
            "name": "search",
            "description": "Hybrid BM25 + SQ8 vector search with tenant/session filter and optional token budget.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "vector": {"type": "array", "items": {"type": "number"}},
                    "tenant": {"type": "string"},
                    "session": {"type": "string"},
                    "limit": {"type": "integer"},
                    "budget_tokens": {"type": "integer"},
                    "mode": {"type": "string"}
                }
            }
        },
        {
            "name": "get_state",
            "description": "Read a key-value agent state entry, scoped to tenant and session.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tenant": {"type": "string"},
                    "session": {"type": "string"},
                    "key": {"type": "string"}
                },
                "required": ["key"]
            }
        },
        {
            "name": "set_state",
            "description": "Write a JSON key-value agent state entry, with an optional TTL in seconds.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tenant": {"type": "string"},
                    "session": {"type": "string"},
                    "key": {"type": "string"},
                    "value": {},
                    "ttl_seconds": {"type": "integer"}
                },
                "required": ["key", "value"]
            }
        },
        {
            "name": "delete_memory",
            "description": "Delete one memory by external id or numeric id.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "tenant": {"type": "string"}
                },
                "required": ["id"]
            }
        }
    ])
}

fn mcp_call_tool(engine: &mut Engine, name: &str, args: &Value) -> Result<Value, String> {
    let to_err = |e: EngineError| e.to_string();
    match name {
        "add_memory" => {
            let req: AddMemory = serde_json::from_value(args.clone()).map_err(|e| e.to_string())?;
            let record = engine.add_memory(req).map_err(to_err)?;
            Ok(json!(record))
        }
        "search" => {
            let req: SearchRequest =
                serde_json::from_value(args.clone()).map_err(|e| e.to_string())?;
            let response = engine.search(req).map_err(to_err)?;
            Ok(json!(response))
        }
        "get_state" => {
            let tenant = args.get("tenant").and_then(|v| v.as_str()).unwrap_or("");
            let session = args.get("session").and_then(|v| v.as_str()).unwrap_or("");
            let key = args
                .get("key")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "missing key".to_string())?;
            let entry = engine.get_state(tenant, session, key).map_err(to_err)?;
            Ok(json!({"entry": entry}))
        }
        "set_state" => {
            let tenant = args.get("tenant").and_then(|v| v.as_str()).unwrap_or("");
            let session = args.get("session").and_then(|v| v.as_str()).unwrap_or("");
            let key = args
                .get("key")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "missing key".to_string())?;
            let value = args.get("value").cloned().unwrap_or(Value::Null);
            let ttl = args.get("ttl_seconds").and_then(|v| v.as_i64());
            let entry = engine
                .set_state(tenant, session, key, &value, ttl)
                .map_err(to_err)?;
            Ok(json!({"entry": entry}))
        }
        "delete_memory" => {
            let id = args
                .get("id")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "missing id".to_string())?;
            let tenant = args.get("tenant").and_then(|v| v.as_str());
            let deleted = engine.delete_memory(id, tenant).map_err(to_err)?;
            Ok(json!({"deleted": deleted}))
        }
        other => Err(format!("unknown tool: {other}")),
    }
}

async fn mcp_post(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Response {
    if let Some(resp) = guard(&state, &headers) {
        return resp;
    }
    let id = body.get("id").cloned().unwrap_or(Value::Null);
    let method = body.get("method").and_then(|m| m.as_str()).unwrap_or("");
    let params = body.get("params").cloned().unwrap_or_else(|| json!({}));
    if id.is_null() && method.starts_with("notifications/") {
        return StatusCode::ACCEPTED.into_response();
    }
    let result: Result<Value, String> = match method {
        "initialize" => Ok(json!({
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "infinity-engine", "version": ENGINE_VERSION}
        })),
        "ping" => Ok(json!({})),
        "tools/list" => Ok(json!({"tools": mcp_tools()})),
        "tools/call" => {
            let name = params
                .get("name")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let arguments = params
                .get("arguments")
                .cloned()
                .unwrap_or_else(|| json!({}));
            let mut engine = match state.engine.lock() {
                Ok(guard) => guard,
                Err(_) => {
                    return error_response(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        "engine lock poisoned",
                    )
                }
            };
            mcp_call_tool(&mut engine, &name, &arguments)
        }
        other => Err(format!("unknown method: {other}")),
    };
    match result {
        Ok(value) => Json(json!({"jsonrpc": "2.0", "id": id, "result": value})).into_response(),
        Err(message) => Json(json!({
            "jsonrpc": "2.0",
            "id": id,
            "error": {"code": -32000, "message": message}
        }))
        .into_response(),
    }
}
