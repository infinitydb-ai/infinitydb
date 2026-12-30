//! InfinityEngine: state, BM25 and SQ8 vectors in one SQLite WAL.
//!
//! One process, one file, one commit. A record write updates the record row,
//! its BM25 postings and its vector in the same SQLite transaction, so a
//! vector cannot exist without its record or the other way round. Filtering
//! by tenant, session or kind happens before scoring through a shared roaring
//! bitmap of internal record ids.

pub mod bm25;
pub mod engine;
pub mod events;
pub mod ffi;
pub mod fusion;
pub mod server;
pub mod store;
pub mod vector;

pub use engine::{
    AddMemory, Engine, EngineError, ImportReport, Record, SearchRequest, SearchResponse,
    SearchResult, StateEntry,
};

pub use events::{
    ChainReport, Change, Event, EventStore, FactRecord, NewEvent, Replay, StateFact, GENESIS_HASH,
};

pub const ENGINE_VERSION: &str = env!("CARGO_PKG_VERSION");
