//! C ABI for the in-process embedding.
//!
//! A host (for example Python through `ctypes`) opens an engine handle and
//! sends one JSON request at a time:
//!
//!   `infinitydb_engine_call(handle, "{\"method\":\"search\",\"params\":{...}}")`
//!
//! and gets back a JSON string `{"ok": true, "result": ...}` or
//! `{"ok": false, "error": "..."}`. Free the returned string with
//! `infinitydb_engine_free_string`.

use std::ffi::{c_char, CStr, CString};
use std::panic::{catch_unwind, AssertUnwindSafe};

use serde_json::{json, Value};

use crate::{AddMemory, Engine, SearchRequest};

pub struct EngineHandle {
    engine: Engine,
}

fn c_string(value: String) -> *mut c_char {
    let cleaned: String = value.chars().filter(|c| *c != '\0').collect();
    match CString::new(cleaned) {
        Ok(s) => s.into_raw(),
        Err(_) => std::ptr::null_mut(),
    }
}

fn dispatch(engine: &mut Engine, request: &Value) -> Result<Value, String> {
    let method = request
        .get("method")
        .and_then(|m| m.as_str())
        .ok_or_else(|| "missing method".to_string())?;
    let params = request.get("params").cloned().unwrap_or_else(|| json!({}));
    let to_err = |e: crate::EngineError| e.to_string();
    match method {
        "add_memory" => {
            let req: AddMemory = serde_json::from_value(params).map_err(|e| e.to_string())?;
            Ok(serde_json::to_value(engine.add_memory(req).map_err(to_err)?).unwrap())
        }
        "search" => {
            let req: SearchRequest = serde_json::from_value(params).map_err(|e| e.to_string())?;
            Ok(serde_json::to_value(engine.search(req).map_err(to_err)?).unwrap())
        }
        "get_state" => {
            let tenant = params.get("tenant").and_then(|v| v.as_str()).unwrap_or("");
            let session = params.get("session").and_then(|v| v.as_str()).unwrap_or("");
            let key = params
                .get("key")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "missing key".to_string())?;
            Ok(json!({"entry": engine.get_state(tenant, session, key).map_err(to_err)?}))
        }
        "set_state" => {
            let tenant = params.get("tenant").and_then(|v| v.as_str()).unwrap_or("");
            let session = params.get("session").and_then(|v| v.as_str()).unwrap_or("");
            let key = params
                .get("key")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "missing key".to_string())?;
            let value = params.get("value").cloned().unwrap_or(Value::Null);
            let ttl = params.get("ttl_seconds").and_then(|v| v.as_i64());
            Ok(
                json!({"entry": engine.set_state(tenant, session, key, &value, ttl).map_err(to_err)?}),
            )
        }
        "delete_state" => {
            let tenant = params.get("tenant").and_then(|v| v.as_str()).unwrap_or("");
            let session = params.get("session").and_then(|v| v.as_str()).unwrap_or("");
            let key = params
                .get("key")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "missing key".to_string())?;
            Ok(json!({"deleted": engine.delete_state(tenant, session, key).map_err(to_err)?}))
        }
        "delete_memory" => {
            let id = params
                .get("id")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "missing id".to_string())?;
            let tenant = params.get("tenant").and_then(|v| v.as_str());
            Ok(json!({"deleted": engine.delete_memory(id, tenant).map_err(to_err)?}))
        }
        "list_state" => {
            let tenant = params.get("tenant").and_then(|v| v.as_str()).unwrap_or("");
            let session_prefix = params.get("session_prefix").and_then(|v| v.as_str());
            let key_prefix = params.get("key_prefix").and_then(|v| v.as_str());
            Ok(engine
                .list_state(tenant, session_prefix, key_prefix)
                .map_err(to_err)?)
        }
        "delete_tenant" => {
            let tenant = params
                .get("tenant")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "missing tenant".to_string())?;
            Ok(engine.delete_tenant(tenant).map_err(to_err)?)
        }
        "namespaces" => Ok(engine.namespaces().map_err(to_err)?),
        "stats" => Ok(engine.stats().map_err(to_err)?),
        "prune_expired" => Ok(json!({"pruned": engine.prune_expired().map_err(to_err)?})),
        "import_legacy" => {
            let legacy = params
                .get("legacy_path")
                .and_then(|v| v.as_str())
                .ok_or_else(|| "missing legacy_path".to_string())?;
            let archive = params
                .get("archive")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            Ok(
                serde_json::to_value(engine.import_legacy(legacy, archive).map_err(to_err)?)
                    .unwrap(),
            )
        }
        other => Err(format!("unknown method: {other}")),
    }
}

/// Open an engine at `path` (UTF-8, NUL-terminated). Returns null on failure.
///
/// # Safety
/// `path` must be a valid NUL-terminated C string.
#[no_mangle]
pub unsafe extern "C" fn infinitydb_engine_open(
    path: *const c_char,
    max_ram_mb: u32,
) -> *mut EngineHandle {
    if path.is_null() {
        return std::ptr::null_mut();
    }
    let path_str = match unsafe { CStr::from_ptr(path) }.to_str() {
        Ok(s) => s,
        Err(_) => return std::ptr::null_mut(),
    };
    match Engine::open(path_str, max_ram_mb) {
        Ok(engine) => Box::into_raw(Box::new(EngineHandle { engine })),
        Err(_) => std::ptr::null_mut(),
    }
}

/// Execute one JSON request. Returns an allocated JSON string; free it with
/// `infinitydb_engine_free_string`.
///
/// # Safety
/// `handle` must come from `infinitydb_engine_open`; `request` must be a valid
/// NUL-terminated C string.
#[no_mangle]
pub unsafe extern "C" fn infinitydb_engine_call(
    handle: *mut EngineHandle,
    request: *const c_char,
) -> *mut c_char {
    if handle.is_null() || request.is_null() {
        return c_string(json!({"ok": false, "error": "null handle or request"}).to_string());
    }
    let raw = match unsafe { CStr::from_ptr(request) }.to_str() {
        Ok(s) => s,
        Err(_) => {
            return c_string(json!({"ok": false, "error": "request is not UTF-8"}).to_string())
        }
    };
    let response = catch_unwind(AssertUnwindSafe(|| {
        let engine = unsafe { &mut (*handle).engine };
        let parsed: Value = match serde_json::from_str(raw) {
            Ok(v) => v,
            Err(e) => return json!({"ok": false, "error": format!("bad json: {e}")}),
        };
        match dispatch(engine, &parsed) {
            Ok(result) => json!({"ok": true, "result": result}),
            Err(error) => json!({"ok": false, "error": error}),
        }
    }));
    let value = match response {
        Ok(v) => v,
        Err(_) => json!({"ok": false, "error": "engine panicked"}),
    };
    c_string(value.to_string())
}

/// Free a string returned by `infinitydb_engine_call`.
///
/// # Safety
/// `ptr` must be a pointer returned by `infinitydb_engine_call`, or null.
#[no_mangle]
pub unsafe extern "C" fn infinitydb_engine_free_string(ptr: *mut c_char) {
    if !ptr.is_null() {
        drop(unsafe { CString::from_raw(ptr) });
    }
}

/// Close an engine handle.
///
/// # Safety
/// `handle` must come from `infinitydb_engine_open`, or be null.
#[no_mangle]
pub unsafe extern "C" fn infinitydb_engine_close(handle: *mut EngineHandle) {
    if !handle.is_null() {
        drop(unsafe { Box::from_raw(handle) });
    }
}
